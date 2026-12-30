# Automated research: idea to recorded evidence

For the separately activated one-share paper worker, see [Paper execution pilot](PAPER_EXECUTION.md). The milestone description below retains its original scope.

Branch `dev/automated-research`, based on merged `dev/quant-engine` at `b7a69b6`. The new default Research screen replaces manual strategy registration, backtest setup and routine stage entry with a single idea input, a persistent queue and results to review.

## Use the workflow

Type a supported idea such as **“Test a bullish SPY opening range breakout”** or **“Test a bearish QQQ VWAP pullback”**, then select **Research this idea**.

The application saves a job, maps it to a fixed supported template, selects the newest owned historical dataset for the symbol covering the requested lookback (or imports a bounded recent IEX window of `30`, `60`, `90`, `120`, or `180` calendar days — default `60`, clamped server-side to the `180`-day cap — when permitted), registers a new disabled strategy specification, and runs the existing backtester. Under **Data, AI & research limits**, use **Import lookback (calendar days)** to pick a longer window such as `120` or `180` days when the default `60`-day window produces too few held-out trades (typically ~12) to meet the 30-trade qualifying gate. It writes metrics, provenance, modeled-cost evidence and trial count automatically. Results and validation blockers appear in the queue; charts use the existing research report. A review-only recommendation appears in the CIO inbox. Advanced manual tools, Alpha Center and VectorBT remain available.

The page starts the submitted job immediately and polls progress while Research is open. The separately running queue worker handles saved jobs when the browser is closed and recovers interrupted work. No worker is silently installed, scheduled or started on a remote host.

| Outcome | Automatic registry behavior |
| --- | --- |
| Supported idea with usable data | Creates a new disabled `specified` strategy; existing strategies are not overwritten |
| Completed historical backtest | Records engine evidence and advances to `backtested` |
| All automatic validation gates pass | Advances to `validated`; remains disabled and has no paper approval |
| Synthetic run | Saves results for testing; stays `specified` and cannot qualify research |
| Missing data, unsupported idea or model refusal | Saves a blocked job with the reason; no fabricated results |
| Archived, paper-approved or otherwise manually advanced strategy | Does not overwrite that manual lifecycle decision |

**Paper promotion and activation remain separate human actions.** The queue cannot set `paper`, populate `approved_by`, enable a strategy, change pauses/regimes, alter risk limits or submit any broker order. The independent risk engine and strategy algorithms are unchanged.

## Templates and validation policy

Automated research covers underlying US equity and ETF shares using the four existing ORB/VWAP templates (`orb_bull`, `orb_bear`, `vwap_bull`, `vwap_bear`) across a curated liquid whitelist (`quant_engine/backtesting/symbols.py`): broad index ETFs (`SPY`, `QQQ`, `IWM`, `DIA`), major sector/macro ETFs (`XLF`, `XLK`, `XLE`, `XLV`, `XLI`, `XLP`, `XLU`, `XLY`, `XLB`, `XLRE`, `XLC`, `SMH`, `TLT`, `GLD`, `SLV`, `EEM`), and liquid large-cap US stocks (`AAPL`, `MSFT`, `NVDA`, `AMZN`, `GOOGL`, `GOOG`, `META`, `TSLA`, `AMD`, `AVGO`, `NFLX`, `JPM`, `BAC`, `WMT`, `XOM`, `UNH`, `PLTR`, `MU`, `INTC`, `ORCL`, `CRM`). Defaults are the existing `Parameters`: 15-minute opening range, EMA20, 0.30% stop, 2R target and maximum three entries per day, with spread, slippage, commissions and short-borrow assumptions. ORB ignores EMA-specific parameters and VWAP uses its own existing rule. This is a fixed baseline test, not a compiler for arbitrary ideas. Read the saved specification and exact backtester rules when reviewing results.

Rule-based interpretation recognizes template names, common aliases, and explicit ticker/cashtag references from the supported whitelist. Unsupported symbols, missing symbols, multiple symbols in one idea, explicit unsupported assets (options, 0DTE, futures, crypto, forex), combined templates, ambiguous directions, custom numeric parameters, code and links are rejected with an explicit blocked reason — the planner never silently substitutes `SPY`. Optional AI interpretation is constrained to the same four templates and supported symbol whitelist (`symbol: null` when `unsupported`). No strategy code, research paper or TradingView link is fetched or executed. No parameter search or automatic “best strategy” selection is implemented.

The chronological split reserves roughly the final third of complete sessions, with at least two sessions in each split. Automatic `validated` status requires:

- Historical data with a provider-verified session calendar.
- At least 30 held-out trades.
- Positive held-out net profit and expectancy after modeled costs.
- Held-out bar-close drawdown no greater than 2%.
- No known previous observation or reservation of that held-out period.
- An unchanged implementation hash when recording the lifecycle result.

These are explicit research gates, not proof of an edge or approval to trade. They do not replace statistical significance, multiple-testing corrections, walk-forward analysis or prospective paper evidence. CSV uploads without independent calendar verification can become `backtested`, but cannot automatically become `validated`.

Held-out reservations are atomic per owner, symbol, template, and calendar month (`research-holdout:{symbol}:{template}:{YYYY-MM}`). Testing a different symbol or a different template on the same period gets its own independent reservation, while retesting the same symbol and template in an overlapping month marks `holdout_reused=true` and blocks automatic validation. Manual trial overlap checks likewise scope to matching symbol and template. If the 100-row history window is full, provenance is treated as uncertain and automatic validation is blocked. Previous tests remain visible; retesting does not manufacture fresh out-of-sample evidence. A failed/interrupted planned trial can leave its holdout reservation consumed. No reservation is removed automatically.

Longer lookback windows follow these exact same holdout-reuse rules:

- **180-day cap fit:** 180 calendar days is roughly 124–126 US trading sessions (~9,700–9,830 five-minute RTH bars including early closes and DST transitions), which serializes to ~0.93–1.05 MB of CSV (~1.0–1.1 MB JSON payload). This stays well inside the existing **25,000-bar**, **3 MB CSV**, and **4 MB** `qe_research_records` payload ceilings; no cap increase or Supabase schema migration is required.
- **Overlapping holdout vs. development:** Changing lookback (for example, running 60 days first and then 180 days ending on the same date) for the **same** `(symbol, template)` overlaps the already-observed/reserved recent holdout month(s) and therefore marks `holdout_reused=true` to prevent reusing an observed holdout. By contrast, a longer lookback whose **development** split overlaps an earlier run's holdout — while its own holdout months are strictly later and unreserved — or a run on a different symbol or different template is **not** marked reused (`holdout_reused=false`). Choose `180 days` (or `120 days`) before running a shorter window on the same `(symbol, template)` when seeking fresh automatic validation.
- **Automatic dataset reuse:** When `dataset_id` is omitted, the queue reuses the newest owned historical dataset for the symbol that covers the requested `lookback_days` (allowing up to 10 calendar days of weekend/holiday slack at the window edges). If only a shorter saved dataset exists and `allow_import` is enabled with configured Alpaca paper credentials, the queue imports the requested lookback window instead of reusing the shorter dataset. Without configured Alpaca credentials (or with `allow_import: false`), it falls back to the latest owned historical dataset if one exists.

## Persistence, concurrency and recovery

Jobs, claims, plans and terminal results are immutable owner-scoped records. Each submitted idea has a client UUID; retries of identical input return the same job, while changed input with the same ID is rejected. Atomic daily quota receipts allow **12 jobs per owner per UTC day**, including blocked jobs. Each job specifies exactly one candidate trial and no parameter search. Manual legacy backtests retain their existing behavior and are not governed by this new queue's daily job quota.

A process claim lasts five minutes. Another worker can reclaim an unfinished job after expiry, for at most three processing attempts. Recovery calls the shared existing backtest execution with the same request ID and frozen inputs, so it preserves one recorded trial rather than counting a retry as a new parameter trial. Computation can repeat after a lease expires; this is not an exactly-once CPU execution guarantee. Immutable result IDs and atomic configuration/result commits prevent duplicate lifecycle completion. Existing manual `/api/research/runs` still rejects incomplete trials rather than silently restarting them.

A completed AI interpretation and its usage receipt are saved before data preparation, so recovery can reuse them. An interrupted or uncertain AI request is not charged again automatically. A model timeout/refusal, missing data or unsupported input creates a blocked job; after correcting setup, submit a new job. Unexpected process/storage interruption retains a recoverable claim. Authentication/network failures stop the CLI with a sanitized message; queued jobs remain saved and can recover after their lease expires. Prefer Supabase refresh-token renewal (below) so the worker can keep a valid development owner session unattended; static `QE_RESEARCH_TOKEN` alone still works for short local runs. There is no cancellation API in this milestone.

Research stage updates reread the latest configuration and use optimistic version checks, retaining unrelated manual changes. A manually archived or paper-approved strategy is not overwritten. Completed results remain available independently of whether a lifecycle update was applied. The queue is research evidence, not execution authorization.

## Development setup

1. Review the development PR. Use the separate dashboard entrypoint `quant_engine.dashboard.app:app`; the repository's root application still serves the existing relay.
2. Follow [dashboard setup](DASHBOARD.md) and [shadow-mode setup](AGENT_SHADOW_MODE.md). Use a fresh local SQLite database or dedicated development Supabase project, never production credentials or the production relay environment.
3. For Supabase, apply `supabase/migrations/20261129203534_automated_research_queue.sql` after the shadow and recommendation migrations, apply `supabase/migrations/20261130050000_alpha_center_schema_alignment.sql` after `20261126230000_quant_alpha_research.sql` for Alpha Center persistence, and apply `supabase/migrations/20261130180000_cio_daily_attempts.sql` for configurable AI CIO daily attempt tracking. SQLite creates its existing ledgers automatically and needs no new schema migration.
4. For automatic data import, put **paper-account** `ALPACA_PAPER_KEY_ID` and `ALPACA_PAPER_SECRET_KEY` in the development host's secret manager. No paid-feed fallback or subscription purchase occurs. Without keys, use an owned historical dataset; missing data produces a visible blocked job. An explicit synthetic dataset is available under collapsed advanced options for interface testing only.
5. Start the development dashboard with the existing dependencies. Python 3.12 is the target; no new runtime package is required.
6. Start the research worker in a separate terminal on the development machine or a separately managed worker host.

**Static token (local / short runs):**

```sh
# Only when QE_LOCAL_TOKEN is already privately exported for local development:
export QE_RESEARCH_TOKEN="$QE_LOCAL_TOKEN"
python -m quant_engine.research_queue.worker \
  --base-url http://127.0.0.1:8765
```

**Unattended renewal (development Supabase, recommended for hosted dashboard):** seed a rotated refresh token once on the worker host. Use a dedicated private directory so this file never shares the paper worker's single-use refresh token:

```sh
export QE_SUPABASE_URL='https://YOUR-DEV-PROJECT.supabase.co'
export QE_SUPABASE_PUBLISHABLE_KEY='YOUR-DEV-PUBLISHABLE-KEY'
python -m quant_engine.research_queue.worker seed-token --directory var/research-queue
```

The command prompts for the development owner email and password (password is hidden via `getpass`), authenticates once against the development Supabase project, and writes `var/research-queue/refresh_token` atomically with mode `0600`. No token is printed. Then start the worker with the same Supabase URL/publishable key and directory (you do not need `QE_RESEARCH_TOKEN` once the persisted refresh token exists):

```sh
python -m quant_engine.research_queue.worker \
  --base-url https://your-dev-dashboard.example.com \
  --directory var/research-queue
```

| Variable | Required | Purpose |
| --- | --- | --- |
| `QE_SUPABASE_URL` | When renewing | HTTPS development Supabase project origin |
| `QE_SUPABASE_PUBLISHABLE_KEY` | When renewing | Development publishable/anon key (**never** a service-role key) |
| `QE_RESEARCH_REFRESH_TOKEN` | Optional seed | Initial refresh token; ignored once `<directory>/refresh_token` exists |
| `QE_RESEARCH_TOKEN` | Static mode only | Owner access token; optional when renewal is configured |
| `QE_RESEARCH_OWNER_EMAIL` / `QE_RESEARCH_OWNER_PASSWORD` | Optional fallback | Used only if refresh fails and both are set |

Renewal mirrors the paper worker: proactive refresh before JWT `exp`, one refresh-and-retry on HTTP 401, atomic `0600` persistence, same-owner pinning, sanitized logging, and fail-closed stop (no unauthenticated poll). Paper and research workers must use separate `--directory` values so they never rotate the same refresh-token file. Never use a broker, publishable or service-role key as the worker Bearer token. The worker polls every 15 seconds, never requests a job that wasn't already explicitly submitted, and keeps the existing owner's scope so queued research jobs remain visible. Use `--once` for a single queue check.

Do not run the polling loop inside a short-lived Vercel function. The worker calls a synchronous bounded job endpoint; a deployment's function timeout can interrupt execution, so verify job duration and recovery on an isolated preview before relying on hosted processing. No production settings or hosting purchases were made. Existing Git integration may create its normal branch preview; it is not evidence that the separate dashboard entrypoint or development migrations are configured there.

## Optional AI connection

Core research automation works without an AI key. To enable optional natural-language template interpretation, configure the existing server-side `QE_CIO_ENABLED=true`, `QE_CIO_API_KEY` and `QE_CIO_MODEL` in the development environment (and optionally `QE_CIO_DAILY_LIMIT`, positive integer, default `5`), then explicitly check the optional AI box under **Data, AI & research limits** before submitting an idea. The model must support the Responses API structured-output format. No model is automatically selected.

The checkbox authorizes sending that idea text (up to 4,000 characters) to OpenAI. Account balances, brokerage secrets and dashboard session tokens are not sent. Output is constrained to a template enum, symbol enum and explanation, then validated again locally. The model gets no tools and cannot choose arbitrary parameters, approve stages or execute code. The server requests `store:false`; review provider retention controls separately.

AI interpretation shares the per-owner UTC-day `QE_CIO_DAILY_LIMIT` allowance (default **5 successful AI attempts per owner per UTC day**; invalid values fall back to `5` and are logged) with the shadow CIO. Before calling OpenAI, the server atomically reserves a `pending` row so parallel requests cannot exceed the limit. Only successful OpenAI responses count toward the daily limit; failed, timed-out or errored calls release their reservation without consuming an attempt, and stale `pending` rows expire after 120 seconds. Counts reset each UTC day, and the UI displays the remaining allowance alongside the configured limit. Output is capped at 500 tokens; actual token usage is saved when returned. Dollar cost remains unknown, so use separate provider project spending controls. The daily request count is not a dollar-budget guarantee. A model mapping does not replace the deterministic validation gates.

The [OpenAI structured-output guide](https://developers.openai.com/api/docs/guides/structured-outputs) was checked during implementation. No real AI call or paid data request was made in development; provider behavior was tested with mocks.

## API

All endpoints reuse existing owner authentication:

- `GET /api/research-queue/jobs`: recent jobs plus oldest unfinished jobs, dataset choices, worker observation and limits (including `default_lookback_days: 60`, `allowed_lookback_days: [30, 60, 90, 120, 180]`, and `max_lookback_days: 180`).
- `POST /api/research-queue/jobs`: persist `{request_id, text, dataset_id: null, use_ai: false, allow_import: true, lookback_days: 60}`. `lookback_days` accepts `30`, `60`, `90`, `120`, or `180` (default `60`); values above `180` are clamped server-side to `180`, while non-positive, non-integer, or other unallowed values return HTTP 422. Extra fields are rejected.
- `GET /api/research-queue/jobs/{id}`: owned job (including `lookback_days`), frozen plan (including `lookback_days`), attempts, phase and result.
- `POST /api/research-queue/jobs/{id}/process`: process/recover that owned job, or return its existing status/result.
- `POST /api/research-queue/process-next`: process the oldest available pending job; returns idle if none is available.

Worker health means a recent authenticated poll, not guaranteed continuous uptime. No endpoint provides execution authorization. Keep direct database writes restricted: existing owner-editable configuration remains insufficient authorization for a future execution worker.

## Verification

- **424 Python tests passed, 1 optional VectorBT test skipped**, across relay, research and Quant Engine on local Python 3.15. One existing Starlette/httpx deprecation warning remains. Python 3.12/optional research extras still require environment-specific verification.
- New tests cover full automatic registration/run/evidence, real-engine advancement to `validated` using an explicitly manufactured isolated provider fixture, no paper approval/activation, synthetic and missing-data rejection, deterministic gates, reused holdout periods, ownership, daily quota races, concurrent workers, interrupted-trial recovery, recovery exhaustion, manual archive preservation, AI opt-in/cap/schema and worker transport restrictions.
- Actual SQL passed embedded PostgreSQL/PGlite migration checks for pending-job selection, ownership, anonymous denial and immutable grants, plus the existing migrations. No hosted Supabase migration or advisor was run.
- Automatic research DOM and existing recommendation DOM flows passed against disposable data. Actual in-app browser verified submitting an idea, automatic completion, blocked unsupported input, resuming a saved job, chart actions, and desktop/390px phone layout with no horizontal overflow or console errors. Physical-iPhone and standalone Chromium/WebKit suites are not claimed as tested in this milestone.
- No production database, production deployment, brokerage order, main merge, subscription purchase or paid model call was performed. Broker credentials were not inspected.

```sh
python -m pytest -q tests research/tests quant_engine/tests
node quant_engine/tests/browser/migration.mjs
# Separate terminal: disposable fixture server
PYTHONPATH=. python quant_engine/tests/browser/serve_backtesting.py
node quant_engine/tests/browser/research-queue-dom.mjs
node quant_engine/tests/browser/terminal-dom.mjs
```

## Files and screenshots

New: `quant_engine/research_queue/` (API, service, interpreter, worker), `quant_engine/backtesting/execution.py` shared execution helper, queue migration, queue Python/DOM tests, this guide and screenshots. Updated: research API delegation, dashboard router wiring, default Research UI, report wording and migration tests. No CI workflow, production relay path, risk engine or strategy algorithm was changed.

![Automatic research desktop](screenshots/automated-research/desktop-research.jpg)
![Automatic research phone](screenshots/automated-research/phone-research.jpg)

Screenshots use explicitly synthetic disposable fixtures. They are not strategy performance evidence.
