"""Approval-tier logic and specialist-flag logic. All thresholds come from
config.thresholds (overridable via thresholds.json) -- never hardcoded here."""
from dataclasses import dataclass
from datetime import datetime, timedelta

from src.config import Config
from src.pricing import QuotePricing
from src.reporting import ReportingDB
from src.stock_client import StockResult, OK, NOT_FOUND, UNAVAILABLE

SPECIALIST_ONLY = "specialist_only"
APPROVER_REQUIRED = "approver_required"

TIER_SPECIALIST_ONLY = "specialist_only_tier"
TIER_REGIONAL_MANAGER = "regional_manager_tier"
TIER_VP = "vp_tier"


@dataclass
class SpecialistFlag:
    line: int | None
    reason: str

    def to_dict(self):
        return {"line": self.line, "reason": self.reason}


def determine_tier(pricing: QuotePricing, thresholds: dict) -> str:
    """Returns which approval tier applies: specialist_only, regional_manager, or vp."""
    discount = pricing.effective_discount_pct
    net_total = pricing.net_total

    if discount <= thresholds["specialist_only_max_effective_discount_pct"] and (
        net_total < thresholds["specialist_only_max_net_total"]
    ):
        return TIER_SPECIALIST_ONLY

    if discount > thresholds["manager_max_effective_discount_pct"]:
        return TIER_VP

    return TIER_REGIONAL_MANAGER


def status_for_tier(tier: str) -> str:
    return SPECIALIST_ONLY if tier == TIER_SPECIALIST_ONLY else APPROVER_REQUIRED


def confidence_flags(lines: list[dict], thresholds: dict) -> list[SpecialistFlag]:
    flags = []
    min_conf = thresholds["min_extraction_confidence"]
    for line in lines:
        confidence = line.get("extraction_confidence")
        if confidence is not None and confidence < min_conf:
            flags.append(
                SpecialistFlag(
                    line=line["line"],
                    reason=f"extraction confidence {confidence}",
                )
            )
    return flags


def stock_flags(
    lines: list[dict],
    stock_results: dict[str, StockResult],
    config: Config,
) -> list[SpecialistFlag]:
    flags = []
    max_age = timedelta(hours=config.thresholds["max_stock_age_hours"])
    for line in lines:
        part_number = line["part_number"]
        result = stock_results.get(part_number)
        if result is None or result.status == UNAVAILABLE:
            flags.append(
                SpecialistFlag(line=line["line"], reason="stock unavailable after retries")
            )
            continue
        if result.status == NOT_FOUND:
            flags.append(
                SpecialistFlag(line=line["line"], reason="part not found in stock API")
            )
            continue
        if result.status == OK:
            total_stock = sum(result.warehouses.values())
            if total_stock <= 0:
                flags.append(
                    SpecialistFlag(
                        line=line["line"], reason="stock unavailable after retries"
                    )
                )
                continue
            if config.is_stale(result.as_of, max_age):
                flags.append(
                    SpecialistFlag(
                        line=line["line"],
                        reason=f"stock reading stale (as_of {result.as_of.isoformat()})",
                    )
                )
    return flags


def expired_contract_flags(lines_pricing) -> list[SpecialistFlag]:
    return [
        SpecialistFlag(line=lp.line, reason="contract price expired, using list price")
        for lp in lines_pricing
        if lp.contract_expired
    ]


def export_staleness_flag(db: ReportingDB, config: Config) -> list[SpecialistFlag]:
    max_age = timedelta(hours=config.thresholds["max_export_age_hours"])
    exported_at = db.export_exported_at()
    if config.is_stale(exported_at, max_age):
        return [SpecialistFlag(line=None, reason="reporting data stale")]
    return []
