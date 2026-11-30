# Recommendation-first terminal

For the separately activated one-share paper worker, see [Paper execution pilot](PAPER_EXECUTION.md). The milestone description below retains its original scope.

For the new default idea-to-results research workflow and automatic research stages, see [Automated Research](AUTOMATED_RESEARCH.md).

The subsequent [agent shadow-mode milestone](AGENT_SHADOW_MODE.md) connects deterministic evidence workers and an optional AI CIO summary. Execution remains disconnected.

Development base: `dev/quant-research-enhancements` at `b9cd34f`. Review branch: `dev/recommendation-first-ux`. No production deployment, database changes, broker orders or strategy promotion were performed.

## Working functionality

- Home, Portfolios, Research, Tax and Controls replace the top-level navigation. Existing portfolio settings, registry, backtest workbench, Alpha Center, tax scenarios and audit history remain available through tabs and collapsed panels. Dark/light modes and phone navigation are supported.
- Home presents available portfolio evidence, configured regime, daily-plan review, prioritized recommendations, agent memo freshness and global pause-new-entries. Missing performance, market classification and execution acknowledgements are explicitly unavailable. The displayed regime is configuration, not a connected classifier.
- Authenticated, owner-scoped recommendations persist in SQLite or Supabase. Approve, adjust, dismiss, snooze, derived expiration, evidence, risks, estimated costs, affected strategies and audit history work. Approvals require explicit confirmation, an unchanged configuration version and recommendation revision. Retrying the same request returns its receipt; conflicting reuse fails. Configuration and receipt writes commit atomically.
- Configuration recommendations are narrowly limited to portfolio regime changes and pausing new entries. They cannot resume trading, enable a strategy, promote research or authorize orders. Approval levels describe the kind of review required; this is a single-owner approval system, not multi-person role-based signoff.
- The CIO inbox consolidates authenticated market, research, investment, alpha, tax and risk memos. Memo arrival is reported separately from worker health. No agent connection is implied by a memo.
- The conversational interface uses a deterministic intent parser, not an LLM. It supports reviewed playbook changes, pause requests, research proposals and explanations grounded in workspace state. Requests requiring unavailable market, tax-lot or correlation evidence produce blocked recommendations. Reducing correlated exposure currently proposes a conservative global pause; it does not calculate an optimized allocation.
- Research ideas matching the existing ORB/VWAP templates produce editable configurations using an owned historical dataset and approved defaults. Approve and Go use the existing research run ledger and backtester, including idempotent run creation. Links, papers and arbitrary code are recorded as untrusted input; they are not fetched, compiled or executed. The existing research-only VectorBT adapter remains accessible, with no automatic promotion.
- Lightweight Charts 5.3.0 is bundled locally under the existing CSP. Candlesticks, volume, VWAP, EMA, opening range, prior-day and premarket levels are rendered when inputs support them. Signal labels and additional levels are collapsed by default. Entry/exit events, stops/targets, rejected signals, supplied gamma levels and trendlines use the visualization contract. View Chart is available for recommendations with chart context, broker positions/orders and research reports/trades.
- Historical replay filters completed bars and events by the information availability timestamp. Stops discovered inside a bar become visible only at its close; future indicator/trendline points are excluded. Synthetic research output is labeled simulated. Actual broker fills require supplied broker-adapter records and are not independently reconciled.
- Optional IEX updates use a read-only market-data request and 30-second polling of completed bars. This is not tick streaming or a WebSocket feed. Missing credentials/provider failures show unavailable data, with no synthetic substitution.

## Limitations

No autonomous AI CIO, connected agent workers, paper execution worker, broker order path, verified live performance, automatic strategy promotion, gamma provider, tax-lot harvesting engine, or unrestricted conversational execution is introduced. The user's $35,000 federal carryforward remains unverified. Existing backtest aggregate rejection counts cannot be reconstructed into timestamped rejected events. Hosted Supabase, actual provider polling and real broker fills were not exercised. No companion Pine indicator is shipped; faithful strategy-specific ports require separate verification. TradingView ingestion helpers require an authenticated bridge; a public webhook receiver is not provided.

Owner-supplied database records are observations, not execution authorization. Future workers must independently validate evidence, fresh account data, portfolio separation and risk controls, and preserve protective exits. A saved pause preference does not claim acknowledgement from a disconnected worker.

## Setup and environment

Use Python 3.12 and Node 22. Follow [local dashboard setup](DASHBOARD.md#run-locally-without-any-service-credentials) with a fresh local-only token and SQLite file. Do not source the production relay environment.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dashboard.txt -r requirements-dev.txt
# Optional research extras, including VectorBT:
python -m pip install -r requirements-research.txt
python -m uvicorn quant_engine.dashboard.app:app --host 127.0.0.1 --port 8765
```

Before starting, set `QE_AUTH_MODE=local`, `QE_LOCAL_TOKEN` (at least 32 characters), and `QE_SQLITE_PATH` to a disposable development file. There are no new required environment variables or LLM keys. For hosted development use `QE_AUTH_MODE=supabase`, `QE_SUPABASE_URL`, and `QE_SUPABASE_PUBLISHABLE_KEY` for a separate non-production project. Registered user sessions are required; service-role keys are not used. Optional `ALPACA_PAPER_KEY_ID` and `ALPACA_PAPER_SECRET_KEY` enable the existing read-only paper account and IEX data adapter. Leave broker settings absent during testing. Existing Public read-only integration is unchanged.

## Database migrations

Review these dashboard migrations in order, applying them only to a dedicated development Supabase project:

1. `20261125042357_quant_dashboard_versions.sql`
2. `20261125184016_quant_backtesting_records.sql`
3. `20261126230000_quant_alpha_research.sql`
4. `20261128051647_recommendation_terminal.sql`

The new migration adds owner-scoped immutable `qe_terminal_records` and invoker RPC `qe_terminal_commit`. RLS and registered-user checks protect ownership. A shared per-owner advisory lock serializes configuration version checks and recommendation approvals. SQLite creates its local record table automatically. No migration was applied to a hosted database. Do not run unrelated production relay migrations just to initialize this dashboard.

## API and integration contracts

All `/api/terminal` routes reuse the dashboard authorization dependency and current user's storage scope. See the Pydantic models in `quant_engine/terminal/models.py` for full schemas; public OpenAPI documentation is disabled.

- `GET /overview`: inbox and explicit connection limitations.
- `POST /command`: `{ "text": "Switch to a bearish playbook", "portfolio": "day" }` creates a proposal, never an order.
- Recommendation detail/history and decision endpoints expose immutable review events. Decision payloads contain a UUID `request_id`, current `revision`, `action`, human `reason`, and explicit `confirmed: true` for approval. Adjusted proposals require a fresh review.
- Research run approval reuses the existing research route and ledger.
- `POST /agents/memos`: authenticated evidence ingestion for the six agent types. Unknown strategies, stale configuration and invalid expiry are rejected. Memos are review-only.
- `POST /visualizations`: append an owner-scoped `VisualEvent`; `GET /visualizations` retrieves recorded observations.
- `GET /chart`: accepts owned `dataset_id` or `run_id`, optional `symbol`, `as_of`, and optional read-only live polling mode.

`quant_engine.terminal.adapters.native_event(**fields)` and `tradingview_event(payload)` validate the shared `VisualEvent` schema. Required fields include UUID `id`, symbol, strategy ID/version, timestamp, `available_at`, market regime, configuration version, `data_as_of`, data kind, event kind, reasoning and risk decision. Optional decimal indicator/level maps, price and availability-stamped trendline points supply overlays. Broker fills require broker-adapter provenance and an order identifier; TradingView events cannot claim fills. A TradingView bridge must validate its own inbound secret and use an authenticated owner session. Never put dashboard tokens or brokerage keys inside Pine Script. Helpers record evidence only; they do not implement an execution bridge.

## Verification

Final local regression result: **393 passed, 1 skipped** across relay, research and Quant Engine suites on Python 3.15. The skip is optional VectorBT; target Python 3.12 with research extras still needs CI verification. One existing Starlette/httpx deprecation warning remains.

The actual SQL migrations passed embedded PostgreSQL/PGlite checks for ownership, anonymous denial, append-only records, stale versions and atomic rollback. This is not a hosted Supabase end-to-end test. JavaScript syntax and DOM integration checks passed. Existing backtesting and Alpha DOM flows passed during development.

An actual in-app browser verified desktop 1440-pixel and phone 390-pixel layouts, no horizontal overflow, theme switching, navigation, research chart opening and causal replay with future signals hidden. Captures use disposable synthetic fixtures. This does not constitute testing on physical iPhone hardware. The supplied Chromium/WebKit Playwright suite could not launch under the local process restrictions and is **not reported as passed**. The new GitHub browser workflow is intentionally kept outside this branch because the current GitHub login lacks workflow-write permission.

```sh
python -m pytest -q tests research/tests quant_engine/tests
npm ci --prefix quant_engine/tests/browser
node quant_engine/tests/browser/migration.mjs
quant_engine/tests/browser/node_modules/.bin/playwright install --with-deps chromium webkit
# Start in a separate terminal; disposable fixtures, no broker keys:
PYTHONPATH=. python quant_engine/tests/browser/serve_backtesting.py
# Against that fresh server:
node quant_engine/tests/browser/terminal-browser.mjs
node quant_engine/tests/browser/dashboard.mjs
```

DOM-only checks are `terminal-dom.mjs`, `backtesting-dom.mjs` and `alpha-dom.mjs` in the same browser directory. Restart the disposable fixture server before independent test flows because tests intentionally modify configuration.

## Screenshots

![Desktop Home](screenshots/recommendation-terminal/desktop-home.jpg)
![Desktop chart](screenshots/recommendation-terminal/desktop-chart.jpg)
![Phone Home](screenshots/recommendation-terminal/iphone-home-viewport.jpg)
![Phone chart](screenshots/recommendation-terminal/iphone-chart.jpg)

Additional light-mode and Research captures are in the same directory. Values are disposable test fixtures, not account performance.

## Isolated preview instructions

Do not change the existing relay project's entrypoint or production settings. Prepare a new deployment directory containing `quant_engine/`, `research/`, `requirements.txt`, and an `app.py` with:

```python
from quant_engine.dashboard.app import app
```

Use a separate Vercel preview project with the FastAPI framework, no relay cron, and only development Supabase settings above. Include dashboard static/vendor files. Use the repository runtime requirements; optional VectorBT dependencies are unnecessary for the dashboard. Apply the reviewed dashboard migrations to that development database first, create registered test users, and check owner isolation. Local token/SQLite mode deliberately refuses hosted Vercel operation. Preview creation/deployment was not performed; these steps are instructions for review, not a verified deployment.

## File manifest and dependency provenance

Created: `quant_engine/terminal/{models,store,recommendations,api,charts,adapters}.py` and package initializer; dashboard `terminal.js`, `terminal.css`, `charts.js`; local chart distribution/license/notice and vendor package lock; terminal Python and browser/DOM tests; recommendation migration; this guide and screenshots.

Modified: dashboard `app.py`, static `app.js`, `index.html`, `research.js`; browser test package/lock, migration and dashboard regression scripts; `docs/DASHBOARD.md`. The complete authoritative manifest is `git diff --name-status dev/quant-research-enhancements...HEAD`.

Lightweight Charts is pinned to npm 5.3.0 in `quant_engine/dashboard/vendor/package-lock.json`, with its standalone distribution served from `/static/vendor/lightweight-charts.js`. Apache-2.0 license, TradingView notice and attribution are retained. No CDN or relaxed content security policy is required. No new Python runtime dependency was introduced.
