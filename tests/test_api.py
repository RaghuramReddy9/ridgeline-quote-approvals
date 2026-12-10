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

    def seed(draft_id, status, approver_id=None, net_total=100.0):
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
                "specialist_review_flags": [],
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
