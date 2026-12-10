"""Loads environment config: reference time, paths, and configurable thresholds."""
import json
import os
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_NOW = "2026-10-12T09:30:00-05:00"


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


class Config:
    def __init__(self):
        self.now_str = os.environ.get("RIDGELINE_NOW", DEFAULT_NOW)
        self.now = _parse_iso(self.now_str)

        self.reporting_db_path = Path(
            os.environ.get("REPORTING_DB_PATH", str(ROOT / "reporting_db"))
        )
        self.stock_api_url = os.environ.get("STOCK_API_URL", "http://localhost:8080")
        self.db_path = Path(os.environ.get("DB_PATH", str(ROOT / "outputs" / "ridgeline.db")))

        self.thresholds = _load_thresholds()

    def is_stale(self, as_of: datetime, max_age: timedelta) -> bool:
        return (self.now - as_of) > max_age


def _load_thresholds() -> dict:
    """All approval/flag thresholds, overridable via thresholds.json next to this file."""
    defaults = {
        "specialist_only_max_effective_discount_pct": 15.0,
        "specialist_only_max_net_total": 25000.0,
        "manager_max_effective_discount_pct": 25.0,
        "min_extraction_confidence": 0.85,
        "max_stock_age_hours": 24,
        "max_export_age_hours": 36,
        "duplicate_window_hours": 24,
        "vp_approver_id": "U05",
    }
    override_path = ROOT / "thresholds.json"
    if override_path.exists():
        with open(override_path) as f:
            defaults.update(json.load(f))
    return defaults


config = Config()
