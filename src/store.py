"""SQLite storage: quotes, approvals, audit tables. This is the service's
own database -- distinct from, and never written back to, the read-only
reporting_db export."""
import sqlite3
from pathlib import Path


SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes (
    draft_id TEXT PRIMARY KEY,
    rfq_id TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    status TEXT NOT NULL,
    net_total REAL,
    list_total REAL,
    effective_discount_pct REAL,
    approver_id TEXT,
    duplicate_of TEXT,
    specialist_review_flags_json TEXT,
    raw_draft_json TEXT NOT NULL,
    decided_snapshot_json TEXT
);

CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id TEXT NOT NULL,
    approver_user_id TEXT NOT NULL,
    decision TEXT NOT NULL,  -- approved / rejected
    reason TEXT,
    timestamp TEXT NOT NULL,
    FOREIGN KEY (draft_id) REFERENCES quotes(draft_id)
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    draft_id TEXT NOT NULL,
    before_json TEXT,
    after_json TEXT,
    timestamp TEXT NOT NULL
);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False: FastAPI runs sync endpoints in a threadpool,
    # so this single shared connection is accessed from multiple threads.
    # Access is effectively serialized by SQLite itself and our simple
    # per-request usage here, so this is safe for this service's scale.
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.executescript(SCHEMA)
    conn.commit()
    upgrade_workflows(conn)
    return conn


# Snapshots cover partial progress as well as terminal decisions.
WORKFLOW_VERSION = 2
DECIDED_STATUSES = {"approved", "rejected", "pending_specialist_signoff"}
MATERIAL_FIELDS = (
    "net_total", "list_total", "effective_discount_pct", "approver_id", "status",
    "rfq_id", "customer_id", "duplicate_of", "raw_draft",
)


def routing_status(row: dict) -> str:
    if row["status"] == "duplicate":
        return "duplicate"
    return "approver_required" if row.get("approver_id") else "specialist_only"


def initial_status(row: dict) -> str:
    status = routing_status(row)
    if status == "approver_required" and row.get("specialist_review_flags"):
        return "pending_specialist_review"
    return status


def _material_snapshot(row: dict) -> dict:
    snapshot = {field: row.get(field) for field in MATERIAL_FIELDS}
    snapshot["status"] = routing_status(row)
    snapshot["specialist_review_flags"] = row.get("specialist_review_flags", [])
    snapshot["workflow_version"] = WORKFLOW_VERSION
    return snapshot


def _material_change(old_snapshot: dict, new_row: dict) -> bool:
    new_snapshot = _material_snapshot(new_row)
    if any(old_snapshot.get(field) != new_snapshot.get(field) for field in MATERIAL_FIELDS):
        return True
    old_flags = {(f.get("line"), f.get("reason")) for f in old_snapshot.get("specialist_review_flags", [])}
    new_flags = {(f.get("line"), f.get("reason")) for f in new_snapshot["specialist_review_flags"]}
    return old_flags != new_flags


def record_decision_snapshot(conn: sqlite3.Connection, draft_id: str, quote_row: dict):
    """Freeze the material inputs after every human workflow transition."""
    import json

    conn.execute(
        "UPDATE quotes SET decided_snapshot_json=? WHERE draft_id=?",
        (json.dumps(_material_snapshot(quote_row)), draft_id),
    )
    conn.commit()


def upsert_quote(conn: sqlite3.Connection, row: dict, raw_draft: dict, audit_log=None):
    """Persist engine routing separately from live approval progress.

    Preserve current decisions only while their policy version and material
    inputs match. Never mutate the engine result or erase decision history.
    """
    import json
    from src.audit import AuditEntry, AuditLog

    audit_log = audit_log or AuditLog(conn)
    incoming = dict(row, raw_draft=raw_draft)
    existing = get_quote(conn, row["draft_id"])
    status = initial_status(incoming)
    snapshot = None
    action = "workflow_initialized"
    if existing is not None:
        prior = existing.get("decided_snapshot")
        has_progress = prior is not None or existing["status"] in DECIDED_STATUSES
        outdated = has_progress and (not prior or prior.get("workflow_version") != WORKFLOW_VERSION)
        if has_progress and not outdated and not _material_change(prior, incoming):
            status = existing["status"]
            snapshot = prior
            action = "reprocessed_no_material_change_decision_retained"
        elif has_progress:
            action = ("outdated_workflow_prior_decision_invalidated" if outdated else
                      "material_change_on_reprocess_prior_decision_invalidated")
        else:
            action = "workflow_reset_on_reprocess"

    conn.execute(
        """INSERT INTO quotes (
            draft_id, rfq_id, customer_id, status, net_total, list_total,
            effective_discount_pct, approver_id, duplicate_of,
            specialist_review_flags_json, raw_draft_json, decided_snapshot_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(draft_id) DO UPDATE SET
            rfq_id=excluded.rfq_id,
            customer_id=excluded.customer_id,
            status=excluded.status,
            net_total=excluded.net_total,
            list_total=excluded.list_total,
            effective_discount_pct=excluded.effective_discount_pct,
            approver_id=excluded.approver_id,
            duplicate_of=excluded.duplicate_of,
            specialist_review_flags_json=excluded.specialist_review_flags_json,
            raw_draft_json=excluded.raw_draft_json,
            decided_snapshot_json=excluded.decided_snapshot_json
        """,
        (
            row["draft_id"], row["rfq_id"], row["customer_id"], status,
            row.get("net_total"), row.get("list_total"),
            row.get("effective_discount_pct"), row.get("approver_id"),
            row.get("duplicate_of"), json.dumps(row.get("specialist_review_flags", [])),
            json.dumps(raw_draft), json.dumps(snapshot) if snapshot else None,
        ),
    )
    audit_log.record(AuditEntry(
        actor="system:quote-engine", action=action, draft_id=row["draft_id"],
        before=existing,
        after=dict(_material_snapshot(incoming), status=status),
    ))
    conn.commit()


def upgrade_workflows(conn: sqlite3.Connection):
    """Reset legacy decisions on startup, retaining approvals and audit rows."""
    for quote in list_quotes(conn):
        snapshot = quote.get("decided_snapshot")
        old_decision = (snapshot is not None or quote["status"] in DECIDED_STATUSES) and (
            not snapshot or snapshot.get("workflow_version") != WORKFLOW_VERSION
        )
        missing_review = (
            quote["status"] == "approver_required"
            and quote["specialist_review_flags"] and not snapshot
        )
        if old_decision or missing_review:
            upsert_quote(conn, quote, quote["raw_draft"])


def get_quote(conn: sqlite3.Connection, draft_id: str) -> dict | None:
    import json

    row = conn.execute(
        "SELECT draft_id, rfq_id, customer_id, status, net_total, list_total, "
        "effective_discount_pct, approver_id, duplicate_of, specialist_review_flags_json, "
        "raw_draft_json, decided_snapshot_json "
        "FROM quotes WHERE draft_id = ?",
        (draft_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "draft_id": row[0],
        "rfq_id": row[1],
        "customer_id": row[2],
        "status": row[3],
        "net_total": row[4],
        "list_total": row[5],
        "effective_discount_pct": row[6],
        "approver_id": row[7],
        "duplicate_of": row[8],
        "specialist_review_flags": json.loads(row[9]) if row[9] else [],
        "raw_draft": json.loads(row[10]),
        "decided_snapshot": json.loads(row[11]) if row[11] else None,
    }


def list_quotes(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT draft_id FROM quotes ORDER BY draft_id ASC").fetchall()
    return [get_quote(conn, r[0]) for r in rows]


def record_approval(conn: sqlite3.Connection, draft_id: str, approver_user_id: str, decision: str, reason: str, timestamp: str):
    conn.execute(
        """INSERT INTO approvals (draft_id, approver_user_id, decision, reason, timestamp)
           VALUES (?, ?, ?, ?, ?)""",
        (draft_id, approver_user_id, decision, reason, timestamp),
    )
    conn.commit()
