"""Tests for the API's authorization, state-machine, and read-auth rules.
Uses FastAPI's TestClient against a temporary SQLite DB per test."""
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("RIDGELINE_NOW", "2026-10-12T09:30:00-05:00")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("REPORTING_DB_PATH", str(ROOT / "reporting_db"))

    # Reload modules that cache config/db/conn at import time.
    for mod_name in list(sys.modules):
        if mod_name.startswith("src."):
            del sys.modules[mod_name]

    from src.api import app, conn
    from src import store

    def seed(draft_id, status, approver_id=None, net_total=100.0, flags=None):
        store.upsert_quote(
            conn,
            {
                "draft_id": draft_id,
                "rfq_id": "RFQ-TEST",
                "customer_id": "C1001",
                "status": status,
                "net_total": net_total,
                "list_total": net_total,
                "effective_discount_pct": 0,
                "approver_id": approver_id,
                "duplicate_of": None,
                "specialist_review_flags": flags or [],
            },
            raw_draft={"draft_id": draft_id},
        )

    with TestClient(app) as c:
        c.seed = seed
        yield c


def test_specialist_blocked_from_approver_required(client):
    client.seed("DQ-X1", status="approver_required", approver_id="U01")
    resp = client.post("/quotes/DQ-X1/approve", headers={"X-User-Id": "S01"})
    assert resp.status_code == 403


def test_routed_approver_can_approve_then_specialist_signs_off(client):
    client.seed("DQ-X2", status="approver_required", approver_id="U01")

    resp = client.post("/quotes/DQ-X2/approve", headers={"X-User-Id": "U01"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending_specialist_signoff"

    # A non-specialist, non-routed user still can't finish it.
    resp2 = client.post("/quotes/DQ-X2/approve", headers={"X-User-Id": "U03"})
    assert resp2.status_code == 403

    resp3 = client.post("/quotes/DQ-X2/approve", headers={"X-User-Id": "S01"})
    assert resp3.status_code == 200
    assert resp3.json()["status"] == "approved"


def test_approving_already_approved_quote_is_409(client):
    client.seed("DQ-X3", status="specialist_only")
    resp1 = client.post("/quotes/DQ-X3/approve", headers={"X-User-Id": "S01"})
    assert resp1.status_code == 200

    resp2 = client.post("/quotes/DQ-X3/approve", headers={"X-User-Id": "S01"})
    assert resp2.status_code == 409


def test_reprocess_no_material_change_retains_decision(client):
    from src.api import conn
    from src import store
    from src.audit import AuditLog

    client.seed("DQ-X4", status="specialist_only", net_total=100.0)
    client.post("/quotes/DQ-X4/approve", headers={"X-User-Id": "S02"})

    quote = store.get_quote(conn, "DQ-X4")
    assert quote["status"] == "approved"
    assert quote["decided_snapshot"]["net_total"] == 100.0

    audit_log = AuditLog(conn)

    # Reprocess with identical material values (status/net_total/discount/
    # approver_id/flags unchanged) -- decision must be retained.
    store.upsert_quote(
        conn,
        {
            "draft_id": "DQ-X4",
            "rfq_id": "RFQ-TEST",
            "customer_id": "C1001",
            "status": "specialist_only",
            "net_total": 100.0,
            "list_total": 100.0,
            "effective_discount_pct": 0,
            "approver_id": None,
            "duplicate_of": None,
            "specialist_review_flags": [],
        },
        raw_draft={"draft_id": "DQ-X4"},
        audit_log=audit_log,
    )

    refreshed = store.get_quote(conn, "DQ-X4")
    assert refreshed["status"] == "approved"  # decision retained

    audit_rows = audit_log.for_draft("DQ-X4")
    assert any(
        row["action"] == "reprocessed_no_material_change_decision_retained"
        for row in audit_rows
    )
    # The original approval audit row is still present, untouched.
    assert any(row["action"] == "approved" for row in audit_rows)


def test_reprocess_material_change_invalidates_decision(client):
    from src.api import conn
    from src import store
    from src.audit import AuditLog

    client.seed("DQ-X5", status="specialist_only", net_total=100.0)
    client.post("/quotes/DQ-X5/approve", headers={"X-User-Id": "S02"})

    quote = store.get_quote(conn, "DQ-X5")
    assert quote["status"] == "approved"

    audit_log = AuditLog(conn)

    # Reprocess with a changed net_total -- this must invalidate the decision.
    store.upsert_quote(
        conn,
        {
            "draft_id": "DQ-X5",
            "rfq_id": "RFQ-TEST",
            "customer_id": "C1001",
            "status": "specialist_only",
            "net_total": 999.0,
            "list_total": 999.0,
            "effective_discount_pct": 0,
            "approver_id": None,
            "duplicate_of": None,
            "specialist_review_flags": [],
        },
        raw_draft={"draft_id": "DQ-X5"},
        audit_log=audit_log,
    )

    refreshed = store.get_quote(conn, "DQ-X5")
    assert refreshed["status"] == "specialist_only"  # reset, must be re-approved
    assert refreshed["net_total"] == 999.0
    assert refreshed["decided_snapshot"] is None

    audit_rows = audit_log.for_draft("DQ-X5")
    # Original decision is still present in audit history.
    assert any(row["action"] == "approved" and row["after"]["status"] == "approved" for row in audit_rows)
    # New invalidation row is present, distinct from the original.
    invalidation_rows = [
        row for row in audit_rows
        if row["action"] == "material_change_on_reprocess_prior_decision_invalidated"
    ]
    assert len(invalidation_rows) == 1
    assert invalidation_rows[0]["before"]["status"] == "approved"
    assert invalidation_rows[0]["after"]["status"] == "specialist_only"
    assert invalidation_rows[0]["after"]["net_total"] == 999.0

    # The quote can be approved again since it's back to an actionable state.
    resp = client.post("/quotes/DQ-X5/approve", headers={"X-User-Id": "S02"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "approved"


def test_missing_x_user_id_on_read_is_401(client):
    resp = client.get("/quotes")
    assert resp.status_code in (401, 422)  # 422 if FastAPI rejects missing required header first


def test_unknown_x_user_id_on_read_is_401(client):
    resp = client.get("/quotes", headers={"X-User-Id": "NOT-A-REAL-USER"})
    assert resp.status_code == 401


FLAG = [{"line": 1, "reason": "stock stale"}]


def act(client, user, decision="approve"):
    return client.post("/quotes/DQ-F/" + decision, headers={"X-User-Id": user})


@pytest.mark.parametrize("approver", ["U01", "U04", "U05"])
def test_flagged_sequence_and_audit(client, approver):
    from src.api import conn, audit_log
    from src import store

    client.seed("DQ-F", "approver_required", approver, flags=FLAG)
    assert store.get_quote(conn, "DQ-F")["status"] == "pending_specialist_review"
    assert act(client, approver).status_code == 403
    assert act(client, "S01").json()["status"] == "approver_required"
    assert act(client, "S01").status_code == 403
    assert act(client, "U03").status_code == 403
    assert act(client, approver).json()["status"] == "pending_specialist_signoff"
    assert act(client, approver).status_code == 403
    assert act(client, "S02").json()["status"] == "approved"
    assert act(client, "S02").status_code == 409
    transitions = [r for r in audit_log.for_draft("DQ-F") if not r["actor"].startswith("system:")]
    assert [(r["actor"], r["before"]["status"], r["after"]["status"]) for r in transitions] == [
        ("S01", "pending_specialist_review", "approver_required"),
        (approver, "approver_required", "pending_specialist_signoff"),
        ("S02", "pending_specialist_signoff", "approved"),
    ]
    assert transitions[0]["action"] == "specialist_reviewed"
    assert all(r["timestamp"] for r in transitions)
    assert conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 3


@pytest.mark.parametrize("stage,actor", [(0, "S01"), (1, "U01"), (2, "S02")])
def test_rejection_at_every_flagged_stage(client, stage, actor):
    from src.api import conn, audit_log
    from src import store

    client.seed("DQ-F", "approver_required", "U01", flags=FLAG)
    for user in ["S01", "U01"][:stage]:
        assert act(client, user).status_code == 200
    before = store.get_quote(conn, "DQ-F")["status"]
    response = client.post("/quotes/DQ-F/reject", headers={"X-User-Id": actor}, params={"reason": "Incorrect part"})
    assert response.json()["status"] == "rejected"
    for decision in ["approve", "reject"]:
        assert act(client, actor, decision).status_code == 409
    audit = audit_log.for_draft("DQ-F")[-1]
    assert audit["before"]["status"] == before
    assert audit["after"] == {"status": "rejected", "reason": "Incorrect part"}
    assert conn.execute("SELECT reason FROM approvals ORDER BY id DESC LIMIT 1").fetchone()[0] == "Incorrect part"
    client.seed("DQ-F", "approver_required", "U01", flags=FLAG)
    assert store.get_quote(conn, "DQ-F")["status"] == "rejected"


@pytest.mark.parametrize("stage,bad_user", [(0, "U01"), (1, "S01"), (1, "U03"), (2, "U01")])
@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_unauthorized_actions_have_no_side_effects(client, stage, bad_user, decision):
    from src.api import conn, audit_log
    from src import store

    client.seed("DQ-F", "approver_required", "U01", flags=FLAG)
    for user in ["S01", "U01"][:stage]:
        act(client, user)
    before = store.get_quote(conn, "DQ-F")
    audit_before = audit_log.for_draft("DQ-F")
    assert act(client, bad_user, decision).status_code == 403
    assert act(client, "unknown", decision).status_code == 401
    assert store.get_quote(conn, "DQ-F") == before
    assert audit_log.for_draft("DQ-F") == audit_before
    assert conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == stage


@pytest.mark.parametrize("stage", [1, 2, 3])
@pytest.mark.parametrize("change", [None, "lines", "flags", "approver", "customer", "list_total", "duplicate"])
def test_reprocess_preserves_progress_or_resets_material_changes(client, stage, change):
    from src.api import conn, audit_log
    from src import store

    client.seed("DQ-F", "approver_required", "U01", flags=FLAG)
    for user in ["S01", "U01", "S02"][:stage]:
        assert act(client, user).status_code == 200
    before = store.get_quote(conn, "DQ-F")
    row = dict(before, status="approver_required")
    raw = dict(before["raw_draft"])
    if change == "lines":
        raw["lines"] = [{"part_number": "REPLACEMENT", "quantity": 1}]
    elif change == "flags":
        row["specialist_review_flags"] = FLAG + [{"line": 2, "reason": "low confidence"}]
    elif change == "approver":
        row["approver_id"] = "U05"
    elif change == "customer":
        row["customer_id"] = "C1002"
    elif change == "list_total":
        row["list_total"] = 101.0
    elif change == "duplicate":
        row["status"] = "duplicate"
        row["duplicate_of"] = "DQ-OTHER"
    store.upsert_quote(conn, row, raw)
    after = store.get_quote(conn, "DQ-F")
    if change is None:
        assert after["status"] == before["status"]
        assert after["decided_snapshot"] == before["decided_snapshot"]
    else:
        assert after["status"] == ("duplicate" if change == "duplicate" else "pending_specialist_review")
        assert after["decided_snapshot"] is None
        assert after["raw_draft"] == raw
        assert after["customer_id"] == row["customer_id"]
        assert audit_log.for_draft("DQ-F")[-1]["action"] == "material_change_on_reprocess_prior_decision_invalidated"
    assert conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == stage


@pytest.mark.parametrize("legacy_status", ["approver_required", "pending_specialist_signoff", "approved", "rejected"])
def test_startup_resets_legacy_flagged_workflows(client, legacy_status):
    from src.api import conn
    from src import store
    from src.audit import AuditLog

    client.seed("DQ-F", "approver_required", "U01", flags=FLAG)
    # Reproduce a persisted pre-upgrade row without a current policy snapshot.
    conn.execute("UPDATE quotes SET status=?, decided_snapshot_json=NULL", (legacy_status,))
    store.record_approval(conn, "DQ-F", "U01", "approved", None, "2026-10-12T09:30:00-05:00")
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    reopened = store.connect(path)
    try:
        assert store.get_quote(reopened, "DQ-F")["status"] == "pending_specialist_review"
        assert reopened.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 1
        audit = AuditLog(reopened).for_draft("DQ-F")
        assert audit[-1]["before"]["status"] == legacy_status
        assert audit[-1]["after"]["status"] == "pending_specialist_review"
        store.upgrade_workflows(reopened)
        assert AuditLog(reopened).for_draft("DQ-F") == audit
    finally:
        reopened.close()


def test_flagged_specialist_only_and_duplicate_workflows(client):
    client.seed("DQ-F", "specialist_only", flags=FLAG)
    assert act(client, "U01").status_code == 403
    assert act(client, "S01").json()["status"] == "approved"
    client.seed("DQ-D", "duplicate", flags=FLAG)
    for decision in ["approve", "reject"]:
        assert client.post("/quotes/DQ-D/" + decision, headers={"X-User-Id": "S01"}).status_code == 409


@pytest.mark.parametrize("version", [None, 1, 2])
def test_startup_checks_snapshot_version(client, version):
    from src.api import conn
    from src import store

    client.seed("DQ-F", "approver_required", "U01", flags=FLAG)
    act(client, "S01")
    snapshot = store.get_quote(conn, "DQ-F")["decided_snapshot"]
    if version is None:
        del snapshot["workflow_version"]
    else:
        snapshot["workflow_version"] = version
    conn.execute("UPDATE quotes SET decided_snapshot_json=?", (json.dumps(snapshot),))
    conn.commit()
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    reopened = store.connect(path)
    try:
        expected = "approver_required" if version == 2 else "pending_specialist_review"
        assert store.get_quote(reopened, "DQ-F")["status"] == expected
    finally:
        reopened.close()


def test_reprocessing_flag_order_preserves_review(client):
    from src.api import conn
    from src import store

    flags = FLAG + [{"line": 2, "reason": "low confidence"}]
    client.seed("DQ-F", "approver_required", "U01", flags=flags)
    act(client, "S01")
    client.seed("DQ-F", "approver_required", "U01", flags=list(reversed(flags)))
    assert store.get_quote(conn, "DQ-F")["status"] == "approver_required"
    client.seed("DQ-F", "approver_required", "U01", flags=[])
    quote = store.get_quote(conn, "DQ-F")
    assert quote["status"] == "approver_required"
    assert quote["decided_snapshot"] is None
    assert act(client, "U01").json()["status"] == "pending_specialist_signoff"
