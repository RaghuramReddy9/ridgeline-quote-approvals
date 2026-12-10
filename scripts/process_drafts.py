"""Loads draft_quotes.json, runs the engine, writes outputs/routing_results.json."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.config import config
from src.engine import process_drafts
from src.reporting import ReportingDB
from src.stock_client import StockClient
from src.audit import AuditLog
from src import store


def main():
    drafts_path = ROOT / "draft_quotes.json"
    with open(drafts_path) as f:
        drafts = json.load(f)["drafts"]

    db = ReportingDB(config.reporting_db_path)
    stock_client = StockClient(base_url=config.stock_api_url)
    conn = store.connect(config.db_path)
    audit_log = AuditLog(conn)

    results = process_drafts(drafts, db, config, stock_client, audit_log)

    drafts_by_id = {d["draft_id"]: d for d in drafts}
    for row in results:
        store.upsert_quote(conn, row, drafts_by_id[row["draft_id"]], audit_log=audit_log)

    ordered_keys = [
        "draft_id",
        "status",
        "net_total",
        "effective_discount_pct",
        "approver_id",
        "specialist_review_flags",
        "duplicate_of",
    ]
    output = [{k: row[k] for k in ordered_keys} for row in results]

    out_path = ROOT / "outputs" / "routing_results.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(output, f, indent=2)

    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
