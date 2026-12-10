"""FastAPI surface: list/view quotes and approve/reject them.

Identity: X-User-Id is a stand-in for authenticated identity (signed JWT /
mTLS from the IdP) in production; the brief permits a simple header check.

Approval model (per approval_rules.md rule #1, "a quote specialist gives
final approval on every quote, even when no manager approval is needed"),
implemented as two steps:
  - specialist_only quotes: a quote_specialist approves/rejects directly
    -> "approved" / "rejected" (terminal).
  - approver_required quotes: the routed approver (manager/VP, backup
    already applied) must approve first -> "pending_specialist_signoff".
    A quote_specialist then signs off -> "approved" (terminal). If the
    routed approver rejects, that is terminal -> "rejected" (no specialist
    signoff needed on a rejection).
A quote already in a terminal state (approved/rejected) or "duplicate"
cannot be acted on again -> 409 Conflict."""
from datetime import datetime

from fastapi import FastAPI, Header, HTTPException

from src.audit import AuditEntry, AuditLog
from src.config import config
from src.reporting import ReportingDB
from src import store

app = FastAPI(title="Ridgeline Quote Approvals")

db = ReportingDB(config.reporting_db_path)
conn = store.connect(config.db_path)
audit_log = AuditLog(conn)

TERMINAL_STATUSES = {"approved", "rejected", "duplicate"}
ACTIONABLE_STATUSES = {"specialist_only", "approver_required", "pending_specialist_signoff"}


def _known_user(user_id: str) -> bool:
    return user_id in db.approvers


def _require_known_user(x_user_id: str | None):
    if not x_user_id or not _known_user(x_user_id):
        raise HTTPException(status_code=401, detail="unknown or missing X-User-Id")


def _is_specialist(user_id: str) -> bool:
    approver = db.approvers.get(user_id)
    return approver is not None and approver.role == "quote_specialist"


def _is_routed_approver(user_id: str, quote: dict) -> bool:
    return quote["approver_id"] is not None and quote["approver_id"] == user_id


@app.get("/quotes")
def list_quotes(x_user_id: str = Header(...)):
    _require_known_user(x_user_id)
    return store.list_quotes(conn)


@app.get("/quotes/{draft_id}")
def get_quote(draft_id: str, x_user_id: str = Header(...)):
    _require_known_user(x_user_id)
    quote = store.get_quote(conn, draft_id)
    if quote is None:
        raise HTTPException(status_code=404, detail="quote not found")
    return quote


def _load_actionable_quote(draft_id: str) -> dict:
    quote = store.get_quote(conn, draft_id)
    if quote is None:
        raise HTTPException(status_code=404, detail="quote not found")
    if quote["status"] in TERMINAL_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"quote {draft_id} is already {quote['status']} and cannot be acted on again",
        )
    if quote["status"] not in ACTIONABLE_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"quote {draft_id} is in status {quote['status']!r}, which is not actionable",
        )
    return quote


def _save_status(quote: dict, new_status: str, routing_status: str):
    """routing_status is the engine-computed status (specialist_only /
    approver_required) the decision was made against -- distinct from
    new_status (approved/rejected/pending_specialist_signoff), and what a
    later reprocess's routing status is compared against."""
    quote["status"] = new_status
    store.upsert_quote(conn, quote, quote["raw_draft"])
    if new_status in store.DECIDED_STATUSES:
        # Freeze the material fields this decision was made against, so a
        # later reprocess can tell whether the decision is still valid.
        decided_quote = store.get_quote(conn, quote["draft_id"])
        decided_quote["status"] = routing_status
        store.record_decision_snapshot(conn, quote["draft_id"], decided_quote)


@app.post("/quotes/{draft_id}/approve")
def approve_quote(draft_id: str, x_user_id: str = Header(...)):
    _require_known_user(x_user_id)
    quote = _load_actionable_quote(draft_id)
    before_status = quote["status"]
    timestamp = datetime.now().astimezone().isoformat()

    if quote["status"] == "specialist_only":
        if not _is_specialist(x_user_id):
            raise HTTPException(
                status_code=403,
                detail="only a quote specialist may approve a specialist_only quote",
            )
        new_status = "approved"

    elif quote["status"] == "approver_required":
        if not _is_routed_approver(x_user_id, quote):
            raise HTTPException(
                status_code=403,
                detail="only the routed approver (manager/VP) may approve this quote at this step",
            )
        new_status = "pending_specialist_signoff"

    elif quote["status"] == "pending_specialist_signoff":
        if not _is_specialist(x_user_id):
            raise HTTPException(
                status_code=403,
                detail="only a quote specialist may give final sign-off on this quote",
            )
        new_status = "approved"

    else:  # pragma: no cover - guarded by _load_actionable_quote
        raise HTTPException(status_code=409, detail="quote is not actionable")

    store.record_approval(conn, draft_id, x_user_id, "approved", reason=None, timestamp=timestamp)
    routing_status = "approver_required" if quote["approver_id"] else "specialist_only"
    _save_status(quote, new_status, routing_status)

    audit_log.record(
        AuditEntry(
            actor=x_user_id,
            action="approved",
            draft_id=draft_id,
            before={"status": before_status},
            after={"status": new_status},
        )
    )
    return {"draft_id": draft_id, "status": new_status}


@app.post("/quotes/{draft_id}/reject")
def reject_quote(draft_id: str, x_user_id: str = Header(...), reason: str | None = None):
    _require_known_user(x_user_id)
    quote = _load_actionable_quote(draft_id)
    before_status = quote["status"]
    timestamp = datetime.now().astimezone().isoformat()

    if quote["status"] == "specialist_only":
        if not _is_specialist(x_user_id):
            raise HTTPException(
                status_code=403,
                detail="only a quote specialist may reject a specialist_only quote",
            )
    elif quote["status"] == "approver_required":
        if not _is_routed_approver(x_user_id, quote):
            raise HTTPException(
                status_code=403,
                detail="only the routed approver (manager/VP) may reject this quote at this step",
            )
    elif quote["status"] == "pending_specialist_signoff":
        if not _is_specialist(x_user_id):
            raise HTTPException(
                status_code=403,
                detail="only a quote specialist may reject at the final sign-off step",
            )
    else:  # pragma: no cover - guarded by _load_actionable_quote
        raise HTTPException(status_code=409, detail="quote is not actionable")

    new_status = "rejected"
    store.record_approval(conn, draft_id, x_user_id, "rejected", reason=reason, timestamp=timestamp)
    routing_status = "approver_required" if quote["approver_id"] else "specialist_only"
    _save_status(quote, new_status, routing_status)

    audit_log.record(
        AuditEntry(
            actor=x_user_id,
            action="rejected",
            draft_id=draft_id,
            before={"status": before_status},
            after={"status": new_status, "reason": reason},
        )
    )
    return {"draft_id": draft_id, "status": new_status}
