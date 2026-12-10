"""Read-only access to the reporting_db CSV export (products, customers,
contract_prices, approvers, export_metadata). Never writes to this data."""
import csv
import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Optional


@dataclass
class Product:
    part_number: str
    description: str
    category: str
    unit: str
    list_price: float
    status: str
    replaced_by: Optional[str]
    primary_warehouse: str


@dataclass
class Customer:
    customer_id: str
    name: str
    region: str
    pricing_tier: str


@dataclass
class ContractPrice:
    customer_id: str
    part_number: str
    contract_price: float
    valid_from: date
    valid_to: date


@dataclass
class Approver:
    approver_id: str
    name: str
    role: str
    region: str
    backup_approver_id: Optional[str]
    out_of_office_from: Optional[date]
    out_of_office_to: Optional[date]


def _parse_date(s: str) -> Optional[date]:
    return date.fromisoformat(s) if s else None


class ReportingDB:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.products: dict[str, Product] = {}
        self.customers: dict[str, Customer] = {}
        self.contract_prices: dict[tuple, ContractPrice] = {}
        self.approvers: dict[str, Approver] = {}
        self.export_metadata: dict = {}
        self._load()

    def _load(self):
        with open(self.path / "products.csv", newline="") as f:
            for row in csv.DictReader(f):
                self.products[row["part_number"]] = Product(
                    part_number=row["part_number"],
                    description=row["description"],
                    category=row["category"],
                    unit=row["unit"],
                    list_price=float(row["list_price"]),
                    status=row["status"],
                    replaced_by=row["replaced_by"] or None,
                    primary_warehouse=row["primary_warehouse"],
                )

        with open(self.path / "customers.csv", newline="") as f:
            for row in csv.DictReader(f):
                self.customers[row["customer_id"]] = Customer(
                    customer_id=row["customer_id"],
                    name=row["name"],
                    region=row["region"],
                    pricing_tier=row["pricing_tier"],
                )

        with open(self.path / "contract_prices.csv", newline="") as f:
            for row in csv.DictReader(f):
                key = (row["customer_id"], row["part_number"])
                self.contract_prices[key] = ContractPrice(
                    customer_id=row["customer_id"],
                    part_number=row["part_number"],
                    contract_price=float(row["contract_price"]),
                    valid_from=_parse_date(row["valid_from"]),
                    valid_to=_parse_date(row["valid_to"]),
                )

        with open(self.path / "approvers.csv", newline="") as f:
            for row in csv.DictReader(f):
                self.approvers[row["approver_id"]] = Approver(
                    approver_id=row["approver_id"],
                    name=row["name"],
                    role=row["role"],
                    region=row["region"],
                    backup_approver_id=row["backup_approver_id"] or None,
                    out_of_office_from=_parse_date(row["out_of_office_from"]),
                    out_of_office_to=_parse_date(row["out_of_office_to"]),
                )

        with open(self.path / "export_metadata.json") as f:
            self.export_metadata = json.load(f)

    def export_exported_at(self) -> datetime:
        return datetime.fromisoformat(self.export_metadata["exported_at"])

    def get_contract_price(self, customer_id: str, part_number: str) -> Optional[ContractPrice]:
        return self.contract_prices.get((customer_id, part_number))

    def regional_manager(self, region: str) -> Optional[Approver]:
        for approver in self.approvers.values():
            if approver.role == "regional_manager" and approver.region == region:
                return approver
        return None

    def resolve_backup(self, approver_id: str) -> Optional[str]:
        approver = self.approvers.get(approver_id)
        if approver is None:
            return None
        return approver.backup_approver_id

    def is_out_of_office(self, approver_id: str, on_date: date) -> bool:
        approver = self.approvers.get(approver_id)
        if approver is None or approver.out_of_office_from is None:
            return False
        return approver.out_of_office_from <= on_date <= approver.out_of_office_to
