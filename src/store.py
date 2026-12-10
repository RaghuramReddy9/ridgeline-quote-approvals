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
    return conn


# Statuses that represent a recorded human decision. Reprocessing a draft
# (e.g. re-running scripts/process_drafts.py) must never silently clobber
# these -- see upsert_quote for the compare-and-invalidate logic.
DECIDED_STATUSES = {"approved", "rejected"}

# Fields compared between the decided snapshot and a fresh engine result to
# decide whether a recorded decision is still valid.
MATERIAL_FIELDS = ("net_total", "effective_discount_pct", "approver_id", "status")


def _material_snapshot(row: dict) -> dict:
    return {
        "status": row.get("status"),
        "net_total": row.get("net_total"),
        "effective_discount_pct": row.get("effective_discount_pct"),
        "approver_id": row.get("approver_id"),
        "specialist_review_flags": row.get("specialist_review_flags", []),
    }


def _material_change(old_snapshot: dict, new_row: dict) -> bool:
    new_snapshot = _material_snapshot(new_row)
    for field in MATERIAL_FIELDS:
        if old_snapshot.get(field) != new_snapshot.get(field):
            return True
    # Compare flag sets order-independently (by (line, reason) pairs).
    old_flags = {(f.get("line"), f.get("reason")) for f in old_snapshot.get("specialist_review_flags", [])}
    new_flags = {(f.get("line"), f.get("reason")) for f in new_snapshot.get("specialist_review_flags", [])}
    return old_flags != new_flags


def record_decision_snapshot(conn: sqlite3.Connection, draft_id: str, quote_row: dict):
    """Call when a quote becomes approved/rejected: freezes the material
    fields it was decided against, so a later reprocess can detect drift."""
    import json

    conn.execute(
        "UPDATE quotes SET decided_snapshot_json=? WHERE draft_id=?",
        (json.dumps(_material_snapshot(quote_row)), draft_id),
    )
    conn.commit()


def upsert_quote(conn: sqlite3.Connection, row: dict, raw_draft: dict, audit_log=None):
    """Insert or refresh a quote's engine-computed fields (pricing, flags,
    routing).

    If the quote already has a recorded human decision (approved/rejected):
      - If nothing material changed vs. the snapshot taken at decision time,
        the decision is left intact and an audit row notes "no material
        change, decision retained".
      - If something material did change, the decision is invalidated: the
        quote is reset to its freshly computed status/approver_id (back to
        specialist_only / approver_required, clearing the recorded
        decision so it must be re-approved), and an audit row captures the
        before/after and the reason. The original approval/rejection stays
        in the audit table -- invalidation is a new row, never an edit."""
    import json
    from src.audit import AuditEntry

    existing = get_quote(conn, row["draft_id"])

    if existing is not None and existing["status"] in DECIDED_STATUSES:
        snapshot = existing.get("decided_snapshot") or _material_snapshot(existing)

        if not _material_change(snapshot, row):
            if audit_log is not None:
                audit_log.record(
                    AuditEntry(
                        actor="system:quote-engine",
                        action="reprocessed_no_material_change_decision_retained",
                        draft_id=row["draft_id"],
                        before=None,
                        after={"status": existing["status"], "approver_id": existing["approver_id"]},
                    )
                )
            # Refresh non-material fields only (e.g. duplicate_of, raw draft).
            conn.execute(
                """UPDATE quotes SET duplicate_of=?, raw_draft_json=? WHERE draft_id=?""",
                (row.get("duplicate_of"), json.dumps(raw_draft), row["draft_id"]),
            )
            conn.commit()
            return

        # Material change: invalidate the decision and reset to the new
        # computed routing. The prior approval/rejection remains in the
        # `approvals` table and in prior audit rows untouched.
        if audit_log is not None:
            audit_log.record(
                AuditEntry(
                    actor="system:quote-engine",
                    action="material_change_on_reprocess_prior_decision_invalidated",
                    draft_id=row["draft_id"],
                    before={
                        "status": existing["status"],
                        "approver_id": existing["approver_id"],
                        "net_total": existing["net_total"],
                        "effective_discount_pct": existing["effective_discount_pct"],
                    },
                    after={
                        "status": row["status"],
                        "approver_id": row.get("approver_id"),
                        "net_total": row.get("net_total"),
                        "effective_discount_pct": row.get("effective_discount_pct"),
                    },
                )
            )
        conn.execute(
            """UPDATE quotes SET
                status=?, net_total=?, list_total=?, effective_discount_pct=?,
                approver_id=?, duplicate_of=?, specialist_review_flags_json=?,
                raw_draft_json=?, decided_snapshot_json=NULL
               WHERE draft_id=?""",
            (
                row["status"],
                row.get("net_total"),
                row.get("list_total"),
                row.get("effective_discount_pct"),
                row.get("approver_id"),
                row.get("duplicate_of"),
                json.dumps(row.get("specialist_review_flags", [])),
                json.dumps(raw_draft),
                row["draft_id"],
            ),
        )
        conn.commit()
        return

    conn.execute(
        """INSERT INTO quotes (
            draft_id, rfq_id, customer_id, status, net_total, list_total,
            effective_discount_pct, approver_id, duplicate_of,
            specialist_review_flags_json, raw_draft_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(draft_id) DO UPDATE SET
            status=excluded.status,
            net_total=excluded.net_total,
            list_total=excluded.list_total,
            effective_discount_pct=excluded.effective_discount_pct,
            approver_id=excluded.approver_id,
            duplicate_of=excluded.duplicate_of,
            specialist_review_flags_json=excluded.specialist_review_flags_json
        """,
        (
            row["draft_id"],
            row["rfq_id"],
            row["customer_id"],
            row["status"],
            row.get("net_total"),
            row.get("list_total"),
            row.get("effective_discount_pct"),
            row.get("approver_id"),
            row.get("duplicate_of"),
            json.dumps(row.get("specialist_review_flags", [])),
            json.dumps(raw_draft),
        ),
    )
    conn.commit()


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
