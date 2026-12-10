"""Tests for pricing, rules, routing and duplicate detection, using the
real reporting_db fixtures and pinned NOW for determinism. The stock
client is stubbed in these tests -- it stands in for the real HTTP call
to the mock/real stock API, which is covered separately by stock_client's
own retry behavior against the mock server."""
from datetime import datetime, timedelta

import pytest

from src.duplicates import find_duplicates
from src.pricing import price_quote
from src.rules import (
    TIER_REGIONAL_MANAGER,
    TIER_SPECIALIST_ONLY,
    TIER_VP,
    confidence_flags,
    determine_tier,
    expired_contract_flags,
    stock_flags,
    status_for_tier,
)
from src.routing import resolve_approver
from src.stock_client import StockResult, OK, NOT_FOUND, UNAVAILABLE


def make_line(line, part_number, quantity, unit="EA", confidence=0.97):
    return {
        "line": line,
        "part_number": part_number,
        "quantity": quantity,
        "unit": unit,
        "extraction_confidence": confidence,
    }


def test_tier_specialist_only(db, config):
    # C1002 (West, standard tier, no contract rows): discount 8%, net well under $25k
    lines = [make_line(1, "RL104165", 30)]  # list 9.30 * 30 = 279
    pricing = price_quote(db, "C1002", lines, proposed_discount_pct=8, today=config.now.date())

    tier = determine_tier(pricing, config.thresholds)
    status = status_for_tier(tier)
    approver_id = resolve_approver(db, config, tier, "C1002")

    assert tier == TIER_SPECIALIST_ONLY
    assert status == "specialist_only"
    assert approver_id is None
    assert pricing.effective_discount_pct <= 15
    assert pricing.net_total < 25000


def test_tier_regional_manager_discount(db, config):
    # C1008 (West): discount 18% -> over 15%, under 25%, net well under $25k -> regional manager tier
    lines = [make_line(1, "RL142504", 3, unit="BX")]  # list 19.00 * 3 = 57
    pricing = price_quote(db, "C1008", lines, proposed_discount_pct=18, today=config.now.date())

    tier = determine_tier(pricing, config.thresholds)
    approver_id = resolve_approver(db, config, tier, "C1008")

    assert tier == TIER_REGIONAL_MANAGER
    assert status_for_tier(tier) == "approver_required"
    # West manager U01 (Priya Nair), not OOO on 2026-10-12
    assert approver_id == "U01"


def test_tier_regional_manager_dollar(db, config):
    # Mirrors DQ-24106: C1001 (Central), discount only 5% but net >= $25,000
    lines = [
        make_line(1, "RL109071", 40),  # AC motor 10HP, list 1174.00
        make_line(2, "RL115129", 80),  # jaw coupling hub, list 17.50
        make_line(3, "RL185717", 80),  # pillow block bearing, list 22.50
    ]
    pricing = price_quote(db, "C1001", lines, proposed_discount_pct=5, today=config.now.date())
    tier = determine_tier(pricing, config.thresholds)

    assert pricing.net_total >= 25000
    assert pricing.effective_discount_pct <= 15
    assert tier == TIER_REGIONAL_MANAGER
    assert status_for_tier(tier) == "approver_required"


def test_tier_vp(db, config):
    # C1005 (East): discount 30% -> over 25% -> VP tier regardless of region
    lines = [
        make_line(1, "RL107944", 20),
        make_line(2, "RL195448", 10),
    ]
    pricing = price_quote(db, "C1005", lines, proposed_discount_pct=30, today=config.now.date())
    tier = determine_tier(pricing, config.thresholds)
    approver_id = resolve_approver(db, config, tier, "C1005")

    assert pricing.effective_discount_pct > 25
    assert tier == TIER_VP
    assert approver_id == "U05"


def test_backup_approver_when_ooo(db, config):
    # Central regional manager U02 (Tom Becker) is OOO 2026-10-12 to 2026-10-16.
    # Any Central customer routed to manager tier on 2026-10-12 must get backup U04, not U02.
    lines = [make_line(1, "RL171482", 20)]  # discount high enough for manager tier
    pricing = price_quote(db, "C1007", lines, proposed_discount_pct=20, today=config.now.date())
    tier = determine_tier(pricing, config.thresholds)
    approver_id = resolve_approver(db, config, tier, "C1007")

    assert tier == TIER_REGIONAL_MANAGER
    assert approver_id == "U04"
    assert approver_id != "U02"


def test_duplicate_detection(now):
    base_time = now - timedelta(hours=1)
    later_time = now - timedelta(minutes=30)
    lines = [{"part_number": "RL142504", "quantity": 3, "unit": "BX"}]

    drafts = [
        {
            "draft_id": "DQ-A",
            "rfq_id": "RFQ-SAME",
            "created_at": base_time.isoformat(),
            "lines": lines,
        },
        {
            "draft_id": "DQ-B",
            "rfq_id": "RFQ-SAME",
            "created_at": later_time.isoformat(),
            "lines": lines,
        },
    ]

    duplicate_map = find_duplicates(drafts, now, window_hours=24)

    assert duplicate_map == {"DQ-B": "DQ-A"}
    assert "DQ-A" not in duplicate_map


def test_expired_contract_uses_list_and_flags(db, config):
    # C1003 / RL171482 contract expired 2025-12-31 -> must fall back to list price and flag
    lines = [make_line(1, "RL171482", 20)]
    pricing = price_quote(db, "C1003", lines, proposed_discount_pct=12, today=config.now.date())

    assert pricing.lines[0].price_source == "list"
    assert pricing.lines[0].contract_expired is True
    assert pricing.lines[0].unit_price == db.products["RL171482"].list_price

    flags = expired_contract_flags(pricing.lines)
    assert len(flags) == 1
    assert flags[0].line == 1
    assert "expired" in flags[0].reason


def test_low_confidence_flag(config):
    lines = [
        make_line(1, "RL104165", 30, confidence=0.97),
        make_line(2, "RL195561", 1, unit="CS", confidence=0.62),
    ]
    flags = confidence_flags(lines, config.thresholds)

    assert len(flags) == 1
    assert flags[0].line == 2
    assert flags[0].reason == "extraction confidence 0.62"


@pytest.mark.parametrize(
    "status,warehouses,age_hours,expected_reasons",
    [
        (OK, {"DAL": 0, "PHX": 0, "ATL": 0}, 0,
         ["out of stock in all warehouses"]),
        (UNAVAILABLE, None, None, ["stock unavailable after retries"]),
        (NOT_FOUND, None, None, ["part not found in stock API"]),
        (None, None, None, ["stock unavailable after retries"]),
        (OK, {"DAL": 0, "PHX": 1, "ATL": 0}, 25, ["stale"]),
        (OK, {"DAL": 0, "PHX": 0, "ATL": 0}, 25,
         ["out of stock in all warehouses", "stale"]),
        (OK, {"DAL": 0, "PHX": 1, "ATL": 0}, 0, []),
        (OK, {"DAL": 0, "PHX": 1, "ATL": 0}, 24, []),
    ],
    ids=["zero-inventory", "api-failure", "missing-product", "missing-result",
         "stale-reading", "zero-and-stale", "available", "freshness-boundary"],
)
def test_stock_flags(config, status, warehouses, age_hours, expected_reasons):
    as_of = config.now - timedelta(hours=age_hours) if age_hours is not None else None
    results = {} if status is None else {
        "PART": StockResult(status=status, part_number="PART", warehouses=warehouses, as_of=as_of)
    }
    expected = [
        {"line": 7, "reason": f"stock reading stale (as_of {as_of.isoformat()})" if reason == "stale" else reason}
        for reason in expected_reasons
    ]
    flags = stock_flags([make_line(7, "PART", 2)], results, config)
    assert [flag.to_dict() for flag in flags] == expected


def test_routing_results_unchanged_except_zero_inventory_reason(db, config):
    import json
    from pathlib import Path
    from src.engine import process_drafts

    root = Path(__file__).resolve().parent.parent
    fixture = json.loads((root / "stock_fixture.json").read_text())

    class FixtureStockClient:
        def get_stock_batch(self, part_numbers):
            return {
                part: StockResult(
                    status=OK if part in fixture else NOT_FOUND,
                    part_number=part,
                    warehouses=fixture[part]["warehouses"] if part in fixture else None,
                    as_of=datetime.fromisoformat(fixture[part]["as_of"]) if part in fixture else None,
                )
                for part in part_numbers
            }

    drafts = json.loads((root / "draft_quotes.json").read_text())["drafts"]
    expected = json.loads((root / "outputs/routing_results.json").read_text())
    # Accept either sample version; normalize only the known wording correction.
    zero_stock_quote = next(row for row in expected if row["draft_id"] == "DQ-24108")
    assert zero_stock_quote["specialist_review_flags"] in (
        [{"line": 1, "reason": "stock unavailable after retries"}],
        [{"line": 1, "reason": "out of stock in all warehouses"}],
    )
    zero_stock_quote["specialist_review_flags"] = [
        {"line": 1, "reason": "out of stock in all warehouses"}
    ]
    actual = process_drafts(drafts, db, config, FixtureStockClient())
    assert [{key: row[key] for key in expected[0]} for row in actual] == expected
