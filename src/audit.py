"""Append-only audit log: who, what, when, before/after. Per rule #12 of
approval_rules.md -- this is business audit trail for quote decisions, not
a transcript of any chat or development session."""
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Optional


@dataclass
class AuditEntry:
    actor: str
    action: str
    draft_id: str
    before: Optional[dict]
    after: Optional[dict]
    timestamp: datetime = None

    def __post_init__(self):
        if self.timestamp is None:
            self.timestamp = datetime.now().astimezone()


class AuditLog:
    """Backed by the audit table in store.py's SQLite DB. Append-only:
    no update/delete methods are exposed."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def record(self, entry: AuditEntry):
        self.conn.execute(
            """INSERT INTO audit (actor, action, draft_id, before_json, after_json, timestamp)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                entry.actor,
                entry.action,
                entry.draft_id,
                json.dumps(entry.before) if entry.before is not None else None,
                json.dumps(entry.after) if entry.after is not None else None,
                entry.timestamp.isoformat(),
            ),
        )
        self.conn.commit()

    def for_draft(self, draft_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT actor, action, draft_id, before_json, after_json, timestamp "
            "FROM audit WHERE draft_id = ? ORDER BY id ASC",
            (draft_id,),
        ).fetchall()
        return [
            {
                "actor": r[0],
                "action": r[1],
                "draft_id": r[2],
                "before": json.loads(r[3]) if r[3] else None,
                "after": json.loads(r[4]) if r[4] else None,
                "timestamp": r[5],
            }
            for r in rows
        ]
