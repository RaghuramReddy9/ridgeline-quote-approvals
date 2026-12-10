# Ridgeline Quote Approvals

## Repository

<public GitHub repo URL>

## How to Run

```bash
# 1. Install dependencies
python -m venv .venv
source .venv/Scripts/activate      # Windows Git Bash; use .venv/bin/activate on macOS/Linux
pip install -r requirements.txt

# 2. Start the mock stock API (separate terminal)
MOCK_FAILURE_RATE=0 python mock_stock_api.py

# 3. Process the sample drafts into outputs/routing_results.json
STOCK_API_URL=http://localhost:8080 python scripts/process_drafts.py

# 4. Run the API server
uvicorn src.api:app --reload

# 5. Run the tests
pytest -q
```

## Approach

**Pricing.** For each line, `src/pricing.py` resolves the customer's contract
price (`reporting_db/contract_prices.csv`) if a row exists for that
customer+part and `valid_from <= today <= valid_to`; otherwise it falls back
to the product's list price. A contract row that exists but has expired
(`valid_to < today`) also falls back to list price and adds a specialist
flag on that line. The draft's `proposed_discount_pct` is applied on top of
the resolved unit price. `net_total` and `list_total` are summed across
lines (each rounded to 2 decimals), and `effective_discount_pct = (1 -
net_total/list_total) * 100`.

**Stock checks.** `src/stock_client.py` calls the stock API's batch
endpoint with retry + exponential backoff (configurable `max_retries` /
`base_delay`). After retries are exhausted it never raises — it reports the
part as unavailable so the engine can flag it, never crash the run. Stock
status also drives two flags: zero stock across all warehouses, and a
reading older than 24 hours.

**Routing / tiers.** `src/rules.py` decides the approval tier from
`effective_discount_pct` and `net_total`; `src/routing.py` turns a tier into
a concrete `approver_id`, resolving the customer's region to its regional
manager (or the VP for the top tier) and substituting the `backup_approver_id`
whenever that approver is out of office on the reference date.

**Where the rules live.** All thresholds (discount/dollar cutoffs,
confidence minimum, stock/export staleness windows, duplicate window, the VP
approver id) are a single dict loaded in `src/config.py` from
`src/rules.py`'s and `pricing.py`'s callers — never hardcoded in
`if`-statements. To change a threshold without a code release, drop a
`thresholds.json` file in the repo root with just the keys you want to
override (e.g. `{"manager_max_effective_discount_pct": 20}`); it's merged
over the defaults at startup.

**What was stubbed, and why.** The stock API is the provided
`mock_stock_api.py`/`stock_fixture.json`, standing in for the real
Ridgeline stock API, which is owned by a different team and not available
in this challenge. Tests stub `StockResult` objects directly rather than
making real HTTP calls, since the retry/backoff behavior against the mock
server is better exercised as an integration check, not unit tests.

**Most important design decision.** The service never writes to SAP and
never auto-sends a quote: every quote — even one needing no manager
approval — still requires a human (a quote specialist, or the routed
manager/VP) to approve it through the API before it's considered final.
The engine only prices, flags, and routes; a person always signs off.

## Reliability

- **Stock API retries**: exponential backoff (default base 0.2s, up to 4
  retries) on `503`; after exhaustion the part is marked unavailable and
  flagged for specialist review rather than failing the request.
- **Stale/unavailable data**: a stock reading older than 24 hours, or a
  reporting DB export older than 36 hours, is flagged for specialist
  confirmation rather than silently used.
- **Duplicate detection**: a draft sharing both `rfq_id` and the same line
  set as another draft received within the last 24 hours is marked
  `duplicate` and does not generate a second approval request.
- **Role-based access**: `POST /quotes/{id}/approve` and `/reject` require
  an `X-User-Id` header; only a quote specialist, or the quote's already-
  resolved `approver_id` (backup already applied), may act on it. A quote
  specialist may approve a specialist_only quote; an approver_required quote
  can only be approved by its routed approver (backup already applied), and
  a specialist cannot bypass the manager/VP tier. Approving or rejecting a
  quote that is already decided or a duplicate returns 409.
- **Stale approvals**: if a quote is reprocessed after a human decision and
  a material field changed (net total, effective discount, tier, approver,
  or flags), the prior approval is invalidated and the quote is reset for
  re-approval — the original decision stays in the audit history, and the
  invalidation is recorded as a new audit entry. A human decision is never
  silently overwritten.

## Production

```mermaid
flowchart LR
    RDB[("Reporting DB<br/>read-only nightly export")] --> SVC["Quote Approval Service<br/>price · stock · flag · route"]
    STOCK["Stock API<br/>retry + backoff"] --> SVC
    SVC --> AUDIT[("Audit log<br/>who / what / when")]
    SVC --> HUMAN{{"Human approval gate<br/>specialist / manager / VP"}}
    HUMAN -->|approved| CUSTOMER["Quote released to customer"]
    HUMAN -->|rejected| END["Returned to specialist"]
    SAP[("SAP — system of record")] -. "nightly export (read-only)" .-> RDB
    SVC -. "never writes" .-> SAP
```

- **Deploy/connect without writing to SAP**: the service only ever reads
  the nightly reporting_db export and the stock API; it has no SAP
  credentials or write path. It persists its own state (quotes, approvals,
  audit) in its own database, and a person remains the only actor who can
  move a quote toward the customer.
- **What to monitor**: stock API error/retry rate, reporting-export age
  (alert as it approaches the 36h staleness threshold), count of quotes
  stuck in `approver_required` past some SLA, and **time from draft
  creation to approval decision** per tier, to catch approvers falling
  behind.
- **Change approval rules without a code release**: drop or update
  `thresholds.json` in the deployment (or point at it via config) — no
  code change or redeploy needed, since `src/config.py` loads it at
  startup and `src/rules.py` never hardcodes a threshold.
- **With two more weeks**: replace the CSV-reading `ReportingDB` with a
  real read replica connection and a scheduled refresh job; add a small
  approver-facing UI instead of raw endpoints; make the audit log
  queryable/exportable for compliance; add idempotency keys to the
  approve/reject endpoints; and load-test the stock client's retry
  behavior under sustained upstream failure.
