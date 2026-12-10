"""Resolve the final approver_id for a quote given its tier, applying the
OOO backup rule. Output approver_id already has any backup substitution
applied -- callers never need to re-check OOO."""
from src.config import Config
from src.reporting import ReportingDB
from src.rules import TIER_SPECIALIST_ONLY, TIER_REGIONAL_MANAGER, TIER_VP


def resolve_approver(
    db: ReportingDB,
    config: Config,
    tier: str,
    customer_id: str,
) -> str | None:
    today = config.now.date()

    if tier == TIER_SPECIALIST_ONLY:
        return None

    if tier == TIER_VP:
        vp_id = config.thresholds["vp_approver_id"]
        return _apply_backup(db, vp_id, today)

    if tier == TIER_REGIONAL_MANAGER:
        customer = db.customers[customer_id]
        manager = db.regional_manager(customer.region)
        if manager is None:
            return None
        return _apply_backup(db, manager.approver_id, today)

    raise ValueError(f"unknown tier: {tier}")


def _apply_backup(db: ReportingDB, approver_id: str, today) -> str:
    if db.is_out_of_office(approver_id, today):
        backup_id = db.resolve_backup(approver_id)
        if backup_id:
            return backup_id
    return approver_id
