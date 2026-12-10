"""Per-line price resolution (rules 3-5) and quote totals (rule 6)."""
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

from src.reporting import ReportingDB


@dataclass
class LinePricing:
    line: int
    part_number: str
    quantity: float
    unit_price: float  # resolved price (contract or list), before discount
    price_source: str  # "contract" or "list"
    list_unit_price: float
    contract_expired: bool
    line_list_total: float
    line_net_total: float


@dataclass
class QuotePricing:
    lines: list[LinePricing]
    list_total: float
    net_total: float
    effective_discount_pct: float


def price_line(
    db: ReportingDB,
    customer_id: str,
    line: dict,
    proposed_discount_pct: float,
    today: date,
) -> LinePricing:
    part_number = line["part_number"]
    quantity = line["quantity"]
    product = db.products.get(part_number)
    list_price = product.list_price if product else 0.0

    contract = db.get_contract_price(customer_id, part_number)
    contract_expired = False
    if contract is not None and contract.valid_from <= today <= contract.valid_to:
        unit_price = contract.contract_price
        price_source = "contract"
    else:
        unit_price = list_price
        price_source = "list"
        if contract is not None and contract.valid_to < today:
            contract_expired = True

    discount_factor = 1 - (proposed_discount_pct / 100.0)
    line_list_total = round(list_price * quantity, 2)
    line_net_total = round(unit_price * quantity * discount_factor, 2)

    return LinePricing(
        line=line["line"],
        part_number=part_number,
        quantity=quantity,
        unit_price=unit_price,
        price_source=price_source,
        list_unit_price=list_price,
        contract_expired=contract_expired,
        line_list_total=line_list_total,
        line_net_total=line_net_total,
    )


def price_quote(
    db: ReportingDB,
    customer_id: str,
    lines: list[dict],
    proposed_discount_pct: float,
    today: date,
) -> QuotePricing:
    priced_lines = [
        price_line(db, customer_id, line, proposed_discount_pct, today) for line in lines
    ]
    list_total = round(sum(l.line_list_total for l in priced_lines), 2)
    net_total = round(sum(l.line_net_total for l in priced_lines), 2)
    effective_discount_pct = round((1 - (net_total / list_total)) * 100, 2) if list_total else 0.0
    return QuotePricing(
        lines=priced_lines,
        list_total=list_total,
        net_total=net_total,
        effective_discount_pct=effective_discount_pct,
    )
