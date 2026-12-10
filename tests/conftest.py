import sys
from datetime import date, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.config import Config
from src.reporting import ReportingDB

PINNED_NOW = "2026-10-12T09:30:00-05:00"


@pytest.fixture
def db():
    return ReportingDB(ROOT / "reporting_db")


@pytest.fixture
def config(monkeypatch):
    monkeypatch.setenv("RIDGELINE_NOW", PINNED_NOW)
    return Config()


@pytest.fixture
def today():
    return date(2026, 10, 12)


@pytest.fixture
def now():
    return datetime.fromisoformat(PINNED_NOW)
