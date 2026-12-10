# Ridgeline Quote Approvals

## Repository

[RaghuramReddy9/ridgeline-quote-approvals](https://github.com/RaghuramReddy9/ridgeline-quote-approvals)

## How to Run

Run these commands from the repository root in Windows PowerShell.
Python **3.10 or higher** is required. Virtual-environment activation is
not required when calling its Python executable directly.

Create the environment and install dependencies if needed:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Run the tests:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

In terminal 1, start the mock stock API on port **18080**:

```powershell
$env:PORT = "18080"
$env:MOCK_FAILURE_RATE = "0"
.\.venv\Scripts\python.exe .\mock_stock_api.py
```

In terminal 2, check the mock and process the sample drafts:

```powershell
Invoke-RestMethod "http://localhost:18080/v1/health"
$env:STOCK_API_URL = "http://localhost:18080"
$env:RIDGELINE_NOW = "2026-10-12T09:30:00-05:00"
$env:DB_PATH = Join-Path $PWD.Path "outputs\ridgeline.db"
.\.venv\Scripts\python.exe .\scripts\process_drafts.py
```

Processing writes `outputs/routing_results.json` and the SQLite database
at `DB_PATH`. The reference time matches the supplied approval policy.
Port 18080 is an explicit override; the code defaults to 8080.
`MOCK_FAILURE_RATE=0` disables simulated failures for this sample run.

In terminal 2, start the approval API on port **8000**:

```powershell
.\.venv\Scripts\python.exe -m uvicorn src.api:app --host 127.0.0.1 --port 8000
```

In terminal 3, read the quotes:

```powershell
Invoke-RestMethod "http://127.0.0.1:8000/quotes" -Headers @{ "X-User-Id" = "S01" }
```

API documentation is available at <http://127.0.0.1:8000/docs>.
Stop each server with Ctrl+C in its terminal.

The server startup, health check, draft processing, and API read commands
were verified in Windows PowerShell using the existing virtual environment
and a temporary project copy: 10 drafts processed, 10 quotes returned,
and `/docs` returned HTTP 200. The test suite passed all 68 tests; it emitted
one Starlette/httpx deprecation warning. Fresh dependency installation was
not part of that verification.

## Approach

**Pricing.** `src/pricing.py` uses a valid customer contract price when
available, otherwise the product's list price. An expired contract adds a
specialist flag. The proposed discount applies to the resolved price.
Line totals are rounded to two decimals before summing; effective discount
is `100 * (1 - net_total / list_total)`, rounded to two decimals, or zero
when list total is zero.

**Stock checks.** `src/stock_client.py` reads the mock API's batch endpoint.
`src/rules.py` keeps these conditions distinct:

| Condition | Specialist flag |
|---|---|
| Successful response with total inventory at or below zero | `out of stock in all warehouses` |
| API unavailable after retries, or no result returned for the part | `stock unavailable after retries` |
| Part reported missing by the API | `part not found in stock API` |
| Reading older than the configured maximum age | `stock reading stale (as_of ...)` |

Zero inventory and a stale reading can both produce flags for the same
line. Exactly 24 hours old is not stale under the default threshold.

**Routing / tiers.** `src/rules.py` determines the tier from effective
discount and net total. `src/routing.py` resolves the regional manager or
VP and substitutes an out-of-office approver's backup. Pricing and routing
logic were not changed by the stock-flag correction.

**Approval workflow.** The API's stored status tracks human approval
progress separately from the engine's routing status:

| Quote | Required sequence |
|---|---|
| Flagged, manager/VP required | Specialist review -> routed manager/VP approval -> final specialist sign-off |
| Unflagged, manager/VP required | Routed manager/VP approval -> final specialist sign-off |
| Specialist-only, flagged or unflagged | Specialist approval |

Use `POST /quotes/{draft_id}/approve` for each step. Flagged manager/VP
quotes start at `pending_specialist_review`, then move to
`approver_required`, `pending_specialist_signoff`, and finally `approved`.
Use `POST /quotes/{draft_id}/reject?reason=...` to reject at the current
step. Rejection is terminal.

The routing export retains its seven fields: `draft_id`, `status`,
`net_total`, `effective_discount_pct`, `approver_id`,
`specialist_review_flags`, and `duplicate_of`. Its statuses describe
routing, not live approval progress. The regression test accepts either the
legacy or corrected zero-inventory wording for DQ-24108 in the sample output,
normalizes that one expected flag in memory, and compares all exported fields.
Tests can run before or after regenerating the sample output.

**Configuration.** `src/config.py` loads default thresholds and merges
optional overrides from `thresholds.json` in the repository root at startup.
Restart the API or rerun processing after changing that file. Environment
variables configure `RIDGELINE_NOW`, `REPORTING_DB_PATH`, `STOCK_API_URL`,
and `DB_PATH`; the application does not automatically load `.env` files.

**Data and persistence.** The implementation reads CSV reporting exports
and the provided `mock_stock_api.py` / `stock_fixture.json`. It stores
quotes, approval records, and audit entries in its own SQLite database.
It does not write to SAP or send quotes to customers. Every approved quote
requires a final specialist decision.

## Reliability

- **Retries:** the stock client retries HTTP transport errors and responses
  other than 200/404, including 503, with exponential backoff. Defaults are
  four retries and a 0.2-second base delay. Exhausted attempts become an
  unavailable-stock result. Malformed successful responses are not covered
  by that retry handling.
- **Specialist flags:** low extraction confidence, expired contracts,
  stock conditions above, and reporting exports older than 36 hours are
  flagged under the default thresholds.
- **Duplicates:** within the supplied batch and configured time window,
  matching RFQ IDs and line signatures (part, quantity, unit) mark later
  drafts as duplicates. Detection does not query historical SQLite quotes.
- **Authorization:** read and decision endpoints require `X-User-Id`.
  It is a caller-supplied identity placeholder, not production authentication.
  Unknown users receive 401; missing required headers receive 422. Only a
  specialist can act at specialist steps, and only the resolved approver
  can act at the manager/VP step. Wrong users receive 403. Decisions on
  approved, rejected, or duplicate quotes receive 409.
- **Audit and stale approvals:** each human transition records a material
  snapshot. Reprocessing identical material inputs retains partial progress
  and final decisions. Changes to raw draft content, customer/RFQ, totals,
  discount, approver, duplicate status, or flags invalidate the snapshot and
  reset approval. Flag order alone does not invalidate it. Startup resets
  decisions lacking the current workflow-version snapshot and moves legacy
  flagged manager/VP requests to specialist review. Prior decision and audit
  records remain intact; transitions and resets record actor, time, and
  before/after values.
- **Tests:** coverage includes approval order for managers, VPs and backups;
  unauthorized actions; rejection at every flagged stage; stale decisions;
  material changes; distinct stock flags; and routing/pricing regression checks.

**Known limitations confirmed in review.** The sample results pass, but
these cases remain unresolved in the current application:

- If a required regional manager cannot be resolved, storage treats the
  missing approver as specialist-only, allowing the manager step to be bypassed.
- Approval records, quote status, snapshots, and audit entries are committed
  separately. An audit-write failure can leave an approved quote without its
  decision audit entry; the workflow has no atomic concurrency guard.
- Duplicate detection is limited to one batch. The same RFQ and lines in
  separate batches can create two actionable requests within 24 hours.
- Approval tiers use the rounded effective discount. For example, 15.0043%
  rounds to 15%, incorrectly selecting specialist-only approval below $25,000.
- A product missing from the reporting export defaults to a zero list price
  instead of blocking or explicitly flagging missing pricing.

The passing suite does not establish correctness for these failure cases.

## Production

The diagram shows the reporting-data boundary and human approval gate.
SAP export scheduling and customer delivery are outside this implementation;
`approved` records eligibility for manual release, not a delivery action.

```mermaid
flowchart LR
    RDB[("Reporting DB<br/>read-only export")] --> SVC["Quote Approval Service<br/>price / stock / flag / route"]
    STOCK["Stock API<br/>retry + backoff"] --> SVC
    SVC --> AUDIT[("Audit log<br/>who / what / when")]
    SVC --> HUMAN{{"Human approval gate<br/>specialist / manager / VP"}}
    HUMAN -->|approved| CUSTOMER["Eligible for manual release"]
    HUMAN -->|rejected| END["Rejected quote"]
    SAP[("SAP - system of record")] -. "export (outside this service)" .-> RDB
    SVC -. "never writes" .-> SAP
```

The current implementation uses a mock stock service, CSV reporting data,
a caller-supplied identity header, and SQLite. It does not include a live
SAP integration, a customer-delivery endpoint, an approver-facing UI,
or an API endpoint for querying the audit log.

**Recommended before production (not implemented):**

- Block approval when required approver or pricing data is missing. Preserve
  the required tier independently of the resolved approver; compare precise
  discount values to policy thresholds and round only for display.
- Commit each decision, state change, snapshot, and audit entry together;
  guard transitions against concurrent requests. Check persisted recent
  quotes for duplicates across batches. Add regression tests for these cases.
- Replace caller-supplied identity with verified authentication and validate
  stock-response fields before use. Add tests for malformed responses and
  interrupted writes. Pin dependencies and verify installation on supported
  Python versions before deployment.

The ten supplied samples are verified for the demo. The limitations above
remain production blockers; documenting them does not change application behavior.
