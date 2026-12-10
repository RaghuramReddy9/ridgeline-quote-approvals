"""Orchestrates: price -> stock -> flags -> tier -> approver -> audit -> output row,
for every draft in a batch."""
from datetime import datetime

from src.audit import AuditEntry, AuditLog
from src.config import Config
from src.duplicates import find_duplicates
from src.pricing import price_quote
from src.reporting import ReportingDB
from src.rules import (
    confidence_flags,
    determine_tier,
    expired_contract_flags,
    export_staleness_flag,
    stock_flags,
    status_for_tier,
)
from src.routing import resolve_approver
from src.stock_client import StockClient

SYSTEM_ACTOR = "system:quote-engine"


def process_drafts(
    drafts: list[dict],
    db: ReportingDB,
    config: Config,
    stock_client: StockClient,
    audit_log: AuditLog | None = None,
) -> list[dict]:
    duplicate_map = find_duplicates(
        drafts, config.now, config.thresholds["duplicate_window_hours"]
    )

    all_part_numbers = sorted(
        {line["part_number"] for draft in drafts for line in draft["lines"]}
    )
    stock_results = stock_client.get_stock_batch(all_part_numbers)

    export_flags = export_staleness_flag(db, config)

    results = []
    for draft in drafts:
        results.append(
            _process_one(
                draft, db, config, stock_results, export_flags, duplicate_map, audit_log
            )
        )
    return results


def _process_one(
    draft: dict,
    db: ReportingDB,
    config: Config,
    stock_results: dict,
    export_flags: list,
    duplicate_map: dict,
    audit_log: AuditLog | None,
) -> dict:
    draft_id = draft["draft_id"]

    if draft_id in duplicate_map:
        result = {
            "draft_id": draft_id,
            "rfq_id": draft["rfq_id"],
            "customer_id": draft["customer_id"],
            "status": "duplicate",
            "net_total": None,
            "list_total": None,
            "effective_discount_pct": None,
            "approver_id": None,
            "specialist_review_flags": [],
            "duplicate_of": duplicate_map[draft_id],
        }
        if audit_log:
            audit_log.record(
                AuditEntry(
                    actor=SYSTEM_ACTOR,
                    action="flagged_duplicate",
                    draft_id=draft_id,
                    before=None,
                    after={"duplicate_of": duplicate_map[draft_id]},
                )
            )
        return result

    customer_id = draft["customer_id"]
    today = config.now.date()

    pricing = price_quote(
        db, customer_id, draft["lines"], draft["proposed_discount_pct"], today
    )
    if audit_log:
        audit_log.record(
            AuditEntry(
                actor=SYSTEM_ACTOR,
                action="priced",
                draft_id=draft_id,
                before=None,
                after={
                    "net_total": pricing.net_total,
                    "list_total": pricing.list_total,
                    "effective_discount_pct": pricing.effective_discount_pct,
                },
            )
        )

    tier = determine_tier(pricing, config.thresholds)
    status = status_for_tier(tier)
    approver_id = resolve_approver(db, config, tier, customer_id)

    if audit_log:
        audit_log.record(
            AuditEntry(
                actor=SYSTEM_ACTOR,
                action="routed",
                draft_id=draft_id,
                before=None,
                after={"status": status, "approver_id": approver_id},
            )
        )

    flags = []
    flags.extend(confidence_flags(draft["lines"], config.thresholds))
    flags.extend(stock_flags(draft["lines"], stock_results, config))
    flags.extend(expired_contract_flags(pricing.lines))
    flags.extend(export_flags)

    if flags and audit_log:
        audit_log.record(
            AuditEntry(
                actor=SYSTEM_ACTOR,
                action="flagged_for_specialist",
                draft_id=draft_id,
                before=None,
                after={"flags": [f.to_dict() for f in flags]},
            )
        )

    return {
        "draft_id": draft_id,
        "rfq_id": draft["rfq_id"],
        "customer_id": customer_id,
        "status": status,
        "net_total": pricing.net_total,
        "list_total": pricing.list_total,
        "effective_discount_pct": pricing.effective_discount_pct,
        "approver_id": approver_id,
        "specialist_review_flags": [f.to_dict() for f in flags],
        "duplicate_of": None,
    }
