# Core TradingView relay — development review

This branch replaces the dashboard's primary navigation with Home, Strategies, Activity and Settings. It does not replace the original production relay. Research, AI, Alpha Center, tax and custom charts remain at `/advanced`; none participate in the core entry decision.

## Audit and branch

Reviewed root `AGENTS.md`, repository tests, development branches and Vercel project metadata. Branch `dev/core-webhook-relay` starts from verified `dev/quant-engine` commit `6fd10c96e5781753cb191161e6709e1a09aa9f8b`. The separate GEX work on `dev/gex-research` is untouched.

Remote `main` was `382ed9054b616b0f35ade5a2ae7747442a70cdbc` at inspection. It contains the newer optional original-relay async job-table change (PR #19) not yet integrated into `dev/quant-engine`. This PR does **not** revert, copy or deploy over that change. A future development/main integration must retain it. No merge into main is proposed.

Vercel's `quant-engine-dashboard` was READY, FastAPI, region iad1, at deployment `dpl_HtEmwYCJRkMEUkTvd74fXncKjEqG`. Its metadata did not expose a source commit, so deployed-source parity was not verified. No credentials, production database, project settings or deployments were changed.

Reused:
- Existing FastAPI dashboard authentication, broker read-only snapshots and immutable owner-scoped Supabase ledger.
- Existing Public.com option selection and Alpaca paper order construction in `api/index.py::run_paper_alert`.
- Independent Decimal risk engine, atomic file reservations, durable journal and process lock.
- Existing advanced modules, unchanged except their primary entry URL.

**Original relay impact:** `api/index.py` adds one optional `entry_guard` callback inside the paper entry path. Every existing caller defaults to no callback; the Public.com live book, production webhook routes, quotas and settings retain their existing behavior. The risk observer is used only by the new worker.

## Operational implementation

```text
TradingView confirmed regime/strategy alert
    → authenticated /api/core/webhook
    → owner-scoped immutable event + eligible signal queue
    → pinned single-host worker rechecks current configuration
    → independent atomic risk reservation
    → existing paper relay selects Public.com contract and submits Alpaca paper order
    → broker reconciliation + protection + activity receipts
```

- Five regimes, independent high-volatility flag, instrument/version/timeframe matching, bounded feed age.
- Manual regime override with reason and maximum eight-hour expiry. Expiry restores automatic direction. A manual override **still requires fresh feed volatility**.
- Strategy instrument/regime/direction permissions; explicit enable approval evidence; global pause. Minimum 30 held-out trades, cost review and an evidence reference are required by AGENTS.md. Evidence is human attestation, not independently verified research.
- Unique immutable event IDs; reusing an ID with another payload conflicts. Original entry ID binds an exit to its position.
- Missing, invalid, future or stale regimes block entries; signal age maximum 120 seconds. Delayed old exits can close only their explicitly referenced still-held position.
- Worker rechecks queued entries at execution, including configuration changes; accepted/queued is **not** filled.
- Deterministic broker client order IDs and a pre-submission durable intent prevent retries after ambiguous outcomes. Broker lookup recovers lost responses; an unknown result remains reserved and requires review.
- Independent risk: 0.25% per trade, 0.50% aggregate premium risk, 0.75% daily loss, 2% weekly loss, 100% gross exposure, plus available cash/buying-power sizing. Strategies cannot override these. Long options reserve full premium plus a $1-per-contract modeled cost, not optimistic stop risk.
- Account monitoring latches observed daily/weekly breaches between signals. Weekly breach engages the persistent kill switch. Recovery in equity does not clear a period lockout.
- Reconciles fills before new work and between jobs; cancels an unfilled remainder after a partial fill; maintains an existing-relay 30% premium stop-limit; verifies cancellation before a competing close.
- Full close alerts bypass regime, switches, pause, entry hours, entry caps, and corrupt risk state. Broker-held quantity limits every close. Two strategies cannot own the same option contract in this dedicated account.
- New execution is **Alpaca paper long calls/long puts only**. “Short direction” means a bearish long put, never a naked short. Public.com is reused for contract data; new Public.com live execution is not enabled.
- Home displays actual read-only broker responses, or unavailable/disconnected. Equity change versus prior close includes cash flows; it is not presented as strategy profit. No sample balances or invented connection status.
- Activity contains rejected/queued messages, order acknowledgements and worker fill/protection reconciliation. Worker reports are authenticated reports, not an independent broker-stream attestation.

## Why a persistent worker

Vercel request lifetimes and weekday keepalive cron cannot reliably handle fills arriving after an alert, cancellation races, or continuous protection. Run one worker on an existing persistent host with a persistent disk and process supervision. No Railway, paid service, new package or duplicate contract-selection engine is introduced.

One dedicated Alpaca paper account, one owner, one journal directory, one host. **Do not run the advanced paper pilot, original paper relay, another journal copy or manual trading on that account.** The owner binding refuses a different worker ID. A filesystem lock serializes processes using the same journal. This is not a distributed lease or multi-host execution service. Do not copy/delete journals to reset a reservation or change accounts.

## Local setup (no credentials needed for dashboard/tests)

From the repository root, Python 3.12 recommended:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dashboard.txt -r requirements-dev.txt
export RELAY_NO_AUTOAPP=1
export QE_AUTH_MODE=local
export QE_LOCAL_TOKEN='replace-with-a-random-development-token-at-least-32-characters'
export QE_SQLITE_PATH=var/core-dashboard.sqlite3
export QE_RELAY_WEBHOOK_SECRET='replace-with-a-different-random-secret-at-least-32-characters'
.venv/bin/python -m uvicorn quant_engine.dashboard.app:app --host 127.0.0.1 --port 8765
```

Sign in with the local token. Defaults are globally paused, no registered strategies and no broker credentials. Register a strategy, review evidence and configure permissions before enabling eligibility. Add the regime indicator and alerts only to a private development setup.

## Development Supabase and preview

Use a separate development Supabase project and registered user; never production. Apply the existing dashboard/terminal migrations in timestamp order, then:
`supabase/migrations/20261205080209_core_webhook_relay.sql`.

The new migration only extends `qe_terminal_records` kinds, adds registered-owner read protection for core records, and adds owner-scoped `qe_core_pending()`. Existing immutable commit RPC and RLS enforce ownership. It does not change original production relay tables. No hosted migration was applied in this task. The Supabase CLI/local stack was unavailable here; the proposed SQL was verified in embedded PostgreSQL. Run development-project advisors and migration history checks before applying it outside tests.

Dashboard environment:

| Variable | Purpose |
| --- | --- |
| `QE_AUTH_MODE=supabase` | Required on Vercel; local mode is refused there |
| `QE_SUPABASE_URL` | HTTPS development-project URL |
| `QE_SUPABASE_PUBLISHABLE_KEY` | Development publishable/anon key, not service role |
| `QE_RELAY_WEBHOOK_SECRET` | Independent private random secret, at least 32 characters |
| `QE_RELAY_OWNER_ID` | Registered development owner UUID |
| `QE_RELAY_OWNER_EMAIL`, `QE_RELAY_OWNER_PASSWORD` | Optional dedicated development-owner login; caches short-lived user sessions and signs in again on expiry |
| `QE_RELAY_STORAGE_TOKEN` | Alternative short-lived owner JWT for supervised testing; must be renewed before expiry if owner login is not configured |
| `ALPACA_PAPER_KEY_ID`, `ALPACA_PAPER_SECRET_KEY` | Optional actual read-only paper account display |
| `PUBLIC_READONLY_SECRET`, `PUBLIC_ACCOUNT_ID` | Optional Public.com read-only account display; never copy production credentials |
| `RELAY_NO_AUTOAPP=1` | Required for worker/test imports; avoids original relay environment initialization |

Owner password is server-side only. No service-role key, client-provided owner ID, or anonymous session is accepted. Invalid/expired sessions fail closed. JWT revocation can remain effective only after token expiry; use the entry pause and rotate the webhook secret for an immediate intake stop. Never publish the webhook secret or embed owner credentials in Pine. Keep deployment logs and secrets private.

For preview review, use a separate development Vercel project or existing preview-only configuration pointing at `quant_engine.dashboard.app:app` (same dashboard entrypoint as existing deployment instructions). Do not change repository `app.py`, which remains the original relay. Configure only preview-scoped development variables and use the dashboard's existing FastAPI deployment setup in [DASHBOARD.md](DASHBOARD.md). Do not run a production deployment command. A protected preview must be reachable by TradingView for alert tests; ordinary dashboard login is separate from deployment protection. Start with local tests and keep the worker disabled until review.

Create an isolated preview source directory from the reviewed commit, without copying local environments or journals:

```bash
preview_dir="$(mktemp -d)"
git archive HEAD | tar -x -C "$preview_dir"
printf '%s\n' 'from quant_engine.dashboard.app import app' > "$preview_dir/app.py"
printf '%s\n' '{"framework":"fastapi","regions":["iad1"]}' > "$preview_dir/vercel.json"
# Link this directory ONLY to a separate development preview project.
# Configure the development-only environment above, then:
vercel --cwd "$preview_dir"
```

The command deliberately omits `--prod`. Review the generated preview URL; do not repoint the original relay project. No preview deployment was performed here.

## TradingView regime indicator

Open `tradingview/quant_regime_v1.pine` in Pine Editor. Defaults:

| Classification | Confirmed-bar rule |
| --- | --- |
| Bullish | EMA20 > EMA50, close > session VWAP, +DI > −DI, ADX ≥ 18 |
| Strong bullish | Bullish plus ADX ≥ 28 and EMA separation / ATR ≥ 0.25 |
| Bearish | EMA20 < EMA50, close < session VWAP, −DI > +DI, ADX ≥ 18 |
| Strong bearish | Bearish plus the same strength conditions |
| Sideways | Valid/warmed indicators without either directional alignment |
| High volatility (separate) | ATR14 / SMA50(ATR14) ≥ 1.5 |

Classification/background use closed candles only. EMA/VWAP lines can move on the developing candle; the regime and alert do not change until close. Volume/VWAP, ATR or indicator warmup missing means no regime webhook. No GEX dependency.

Default feed: SPY or QQQ, standard time-based 5-minute candles, one heartbeat each closed candle, maximum age 900 seconds. Configure matching version/timeframe/age in Settings. Longer heartbeat intervals must remain safely inside the freshness budget. Overnight/weekend gaps naturally make the last regime stale. Use one active indicator alert per instrument; duplicate producers can disagree.

1. Set the private webhook secret and an alphanumeric unique alert-instance ID in private indicator inputs.
2. Create an alert for **Any alert() function call**, webhook URL `https://YOUR-DEVELOPMENT-DASHBOARD/api/core/webhook`.
3. Do not append the secret to the URL. The JSON body contains it; the ledger strips it.
4. Indicator sends regime transitions (including volatility changes) and periodic heartbeats, with UTC candle-close timestamp, version and unique symbol/timeframe/bar/instance ID.
5. Recreate TradingView alerts after changing source, inputs, chart timeframe or secret: alerts retain a snapshot. If classification semantics change, bump the indicator version string and configure the same version in the dashboard.
6. Keep the chart source/session/timeframe consistent across regime and strategy. TradingView access/alert availability depends on the user's existing plan; no subscription was purchased.

Pine validated with zero errors/warnings through TradingView and compiled/calculated on AMEX:SPY 5m. No script was saved, chart changed, alert created or order sent during verification.

Supabase review references: [RLS](https://supabase.com/docs/guides/database/postgres/row-level-security), [sessions](https://supabase.com/docs/guides/auth/sessions).

References: [TradingView alerts](https://www.tradingview.com/pine-script-docs/concepts/alerts/), [confirmed bar state](https://www.tradingview.com/pine-script-docs/concepts/bar-states/).

## Strategy webhook templates

Strategies → Webhook templates generates JSON with the registered strategy and instrument. Replace all placeholders in your strategy alert source, not in this repository:

```json
{"passphrase":"YOUR_PRIVATE_WEBHOOK_SECRET","kind":"signal","event_id":"trend-SPY-ENTRY_TIMESTAMP-INSTANCE","symbol":"SPY","timestamp":"2026-12-07T15:00:00Z","strategy_id":"trend","intent":"entry","direction":"long","underlying_price":"580.00"}
```

```json
{"passphrase":"YOUR_PRIVATE_WEBHOOK_SECRET","kind":"signal","event_id":"trend-SPY-EXIT_TIMESTAMP-INSTANCE","symbol":"SPY","timestamp":"2026-12-07T15:10:00Z","strategy_id":"trend","intent":"exit","position_id":"trend-SPY-ENTRY_TIMESTAMP-INSTANCE"}
```

Prices/timestamps above are schema examples, not market data. Omit `underlying_price` to use the existing provider lookup; do not hardcode it. Use actual signal time and a unique event ID per entry/exit. Preserve the entry ID in the strategy for its exit. Separate entries/exits explicitly; never infer an exit from BUY/SELL order-action placeholders. No pyramiding or partial-target webhook is supported in this first core version. Retransmit the identical payload with the identical event ID only.

## Paper worker activation — human only, after review

This task **did not activate a worker or submit any broker orders**. All execution tests used simulated transports.

On the selected persistent development host, store credentials in its private environment:
- `QE_CORE_PAPER_ENABLED=true` is the explicit activation switch.
- `QE_CORE_TOKEN`: local token or current development-owner JWT. For Supabase, optionally set `QE_CORE_EMAIL` and `QE_CORE_PASSWORD` to renew via existing dashboard login on HTTP 401; otherwise supervise token expiry.
- `ALPACA_PAPER_KEY_ID`, `ALPACA_PAPER_SECRET_KEY`: dedicated, initially flat paper account.
- `PUBLIC_READONLY_SECRET`: development contract-data access.
- `RELAY_NO_AUTOAPP=1`.

Human activation command (replace URL, directory and **verified current-week starting equity**):

```bash
RELAY_NO_AUTOAPP=1 .venv/bin/python -m quant_engine.relay.worker \
  --base-url https://YOUR-DEVELOPMENT-DASHBOARD \
  --directory /persistent/private/core-relay \
  --week-start-equity VERIFIED_AMOUNT
```

Weekly baseline is required on first activation and each new ISO week; lower replacements during the same week cannot erase losses. Initial activation refuses a non-flat account. Journal is permanently account-bound. Do not use production/live keys. Host is pinned to `https://paper-api.alpaca.markets`; no live mode option exists.

Pausing stops only new entries. Never stop the worker merely to pause trading: keep reconciliation running. Review every uncertainty/rejection in Activity and the local journal. Known positions continue reconciliation if dashboard authentication/control plane fails. Broker outages cannot be solved by resending unknown orders. Do not delete a journal or manually “clear” risk to retry.

## Limits and required paper validation

- This is a development implementation validated with fakes, not a demonstrated broker-connected trading service. Human paper rollout, real alert delivery, latency, data permissions and broker edge cases remain to validate.
- Dedicated single account/host only; no distributed takeover. Lost journal recovery requires broker/manual reconciliation, not rebinding an empty worker.
- Stop-limit orders can remain unfilled in fast/gapping markets. Full premium is reserved. No guarantee of the stop percentage; no automatic strategy promotion, optimization or autonomous AI.
- Targets/normal strategy exits come from explicit TradingView close alerts. No independent second target order is submitted, avoiding competing exits. No new automatic expiry flatten scheduler is implemented; monitor 0DTE positions and send/reconcile exits before expiry.
- An in-flight manual close suppresses replacement stops to prevent overselling. If it is canceled/rejected with contracts still held, reconciliation restores protection. An unknown close outcome requires review rather than a second competing order.
- A submit intent with no discoverable broker order remains uncertain, retaining its risk reservation. This favors missed trades over duplicates; recovery tooling is not yet automated.
- Data freshness here verifies alert timestamps and recent broker reads/clock, not exchange-level option quote timestamps. Existing Public.com contract data/entitlements and fill realism require paper validation.
- The dashboard labels execution health from recent authenticated heartbeats. It does not claim fills from alert acceptance.
- Risk monitoring observes samples; it cannot detect a breach that occurred only while disconnected. Cash transfers distort equity-change P&L and require baseline review.
- Rendered desktop/iPhone tests and screenshots remain blocked in this session: local listening sockets were denied and Playwright browser binaries were absent. The runnable browser suite is included below. DOM tests are not a substitute for visual verification.
- No production deployment, production migration, credential change, main merge, paid purchase or actual paper/live order occurred.

## Verification and screenshots

Run Python regressions:
```bash
RELAY_NO_AUTOAPP=1 .venv/bin/python -m pytest -q tests research/tests quant_engine/tests
```

Run migration and real-ASGI DOM tests without opening a socket:
```bash
node quant_engine/tests/browser/migration.mjs
node --import ./quant_engine/tests/browser/api-bridge.mjs quant_engine/tests/browser/core-dom.mjs
```

The same bridge runs existing `terminal-dom.mjs`, `paper-dom.mjs`, `shadow-dom.mjs`, `research-queue-dom.mjs`, `alpha-dom.mjs` and `backtesting-dom.mjs`. Test dependencies already live in `quant_engine/tests/browser/package.json`; restore with `npm ci --prefix quant_engine/tests/browser` if needed.

On a machine with loopback-server access and Playwright browsers:
```bash
cd quant_engine/tests/browser
npx playwright install chromium webkit
cd ../../..
RELAY_NO_AUTOAPP=1 .venv/bin/python -m quant_engine.tests.browser.serve_backtesting
# In another terminal, from repo root:
node quant_engine/tests/browser/core-browser.mjs
node quant_engine/tests/browser/terminal-browser.mjs
node quant_engine/tests/browser/dashboard.mjs
```

Core suite covers desktop Chromium and iPhone WebKit, four-page navigation, registration, templates, authentication, overflow and CSP. It writes dark/light Home screenshots and results under `outputs/core-relay-verification/`. No screenshots were fabricated or relabeled from earlier UI versions. Existing browser flows now open `/advanced`.

## Changed files

- `quant_engine/relay/{models,control,api,session,execution,worker}.py`, `__init__.py`: schemas, owner-scoped intake/config/audit, renewable owner sessions, safe adapters and persistent worker.
- `quant_engine/dashboard/app.py`: core router/root, retained advanced route and private configuration keys.
- `quant_engine/dashboard/static/core.{html,css,js}`: four-page responsive dark/light dashboard.
- `api/index.py`: optional paper-entry guard only; live path unaffected.
- `quant_engine/risk/engine.py`: shared loss gate and account observer.
- `quant_engine/brokers/readonly.py`: actual equity change versus prior close.
- `tradingview/quant_regime_v1.pine`: confirmed regime indicator.
- `supabase/migrations/20261205080209_core_webhook_relay.sql`: proposed development ledger/queue migration.
- `tests/test_core_execution.py`, `quant_engine/tests/test_core_relay.py`: safety/control regressions.
- `quant_engine/tests/browser/{api_bridge.py,api-bridge.mjs,core-dom.mjs,core-browser.mjs,migration.mjs}`: disposable integration, migration and browser verification.
- `quant_engine/tests/browser/{dashboard.mjs,terminal-browser.mjs}`: retained advanced UI regression URLs.
- `quant_engine/tests/{test_risk_engine,test_risk_concurrency,workers}.py`: account-observer validity and real thread/process loss-latch regressions.
- This guide and `docs/CORE_RELAY_VERIFICATION.md`: setup, boundaries and recorded validation.
