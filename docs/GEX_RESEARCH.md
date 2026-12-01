# Free GEX research foundation

This development feature observes SPY/QQQ gamma estimates. It does not enable strategies, submit orders, modify sizing, change approved paper plans, or interfere with protective exits. Collection is **off by default**. No production service or database was changed during implementation.

## What works

- Research → Gamma exposure: enable/disable observational collection, choose SPY/QQQ and 0DTE/0–30 calendar days, collect or inspect a snapshot, view chart nodes, and select a completed backtest for comparison.
- Authenticated GET-only Alpaca data adapter. It explicitly requests the free `indicative` options feed and IEX underlying trades. There is no OPRA fallback or subscription purchase.
- Both options-contract and options-snapshot endpoints are paginated, bounded to 20 pages each. Repeated tokens/duplicate contracts fail; an exhausted bound is incomplete. Nonstandard contract sizes/roots, missing Greeks/OI and mismatched symbols are excluded and visibly invalidate coverage.
- Immutable owner-scoped snapshots, source/retrieval times, OI dates, coverage, flags, methodology, input/content hashes, and chunked exact normalized contract inputs. Input parts are accessible only through authenticated owner lookups. No fabricated market-data fallback.
- Concurrent requests claim one symbol/scope/five-minute window atomically. Requests reuse the saved result or return pending. A crashed collection remains pending for that window; the next window can retry. Partial input chunks are never advertised as completed snapshots.
- Independent versioned GEX settings and audit records use the existing ledger and authorization. Changing them does not bump the trading configuration version or change paper-plan fingerprints.
- Optional persistent worker checks the exchange calendar (including holidays and early closes), then collects both scopes for both symbols every five minutes. The browser does not start a worker.
- Market, research and risk **shadow observations** share the same cached GEX snapshot ID; optional CIO summaries receive this evidence. Tax and long-term settings are unchanged. Paper execution does not import GEX.
- Point-in-time chart overlays use only snapshots received before the replay cutoff. Gamma flip remains unavailable.
- Persistent comparison of original matched share trades, skipping trades with a node between entry/target, and taking profit at that node while retaining the original stop and session exit. Development and holdout are separate; missing or synthetic evidence never qualifies a strategy.

## Method and limitations

Method `signed-oi-gex-v1-top3-5pct` uses:

`gamma × open_interest × contract_size × spot² × 0.01 × sign`

The convention is calls positive, puts negative. This is **not observed dealer inventory**, customer flow, or evidence that a strike will act as support/resistance. A provider upgrade must carry its own methodology/source metadata; it must not silently replace this convention.

For each scope, select the three largest positive and three largest negative aggregate strike exposures within 5% of spot. Find the nearest selected strike in the trade direction and express its distance in the original stop-risk units. The 0–30-day scope is not a full-chain estimate.

OI must match the previous exchange session; weekends and holidays use the calendar, not calendar-day subtraction. Quotes and underlying prices must not be future-dated or older than 30 minutes on receipt. Snapshots expire for comparison/context use after 15 minutes. Greek calculation timestamps are not supplied: quote timestamps do not certify Greek freshness. Even usable estimates remain indicative/delayed research observations.

These strict checks may leave many snapshots unusable on a free feed. That is a valid result, not a reason to fabricate data or fall back to a paid feed. No real provider-account entitlement was tested; tests use fakes and disconnected local previews.

Comparison is a **matched original-trade cohort**, not a rerun with changed risk capacity or reinvestment. It preserves the original entries, quantities, fees, borrow, spread/slippage, stops and closing-bar exit priority. It uses the original engine's conservative stop-before-target convention. New trades freed by earlier exits are not simulated. Realized trade-close drawdown is not comparable to the original engine's bar-close drawdown. Baseline stored prices/P&L are rounded to six decimal places; replay equivalence is tested within one cent.

Each split needs at least 30 fully covered trades to show available; otherwise matched-subset diagnostics are labeled insufficient data. Two experimental variants are recorded per comparison. Repeating comparisons consumes research trials and the holdout is no longer unseen after inspection. The feature never grants paper qualification or promotion. It models **shares, not 0DTE option returns** (no option IV, spread, expiration or exercise model).

Snapshots start accumulating after activation. Today's GEX cannot be applied to old backtests. Historical lists paginate in 500-record pages; comparisons scan at most 30,000 snapshots for a symbol/scope and flag a reached bound as insufficient data. History is retained rather than silently deleted. There is no history import, premium adapter, automated GEX strategy, flow detector or gamma-flip repricing model in this change.

## Development setup

1. Check out `dev/gex-research`, install the existing Python requirements in a Python 3.12 virtual environment, and follow `docs/DASHBOARD.md` for existing authentication setup.
2. For local testing set `QE_AUTH_MODE=local`, a private `QE_LOCAL_TOKEN` of at least 32 characters, and `QE_SQLITE_PATH` to a disposable development file. Start `python -m uvicorn quant_engine.dashboard.app:app --host 127.0.0.1 --port 8765`. Local tables initialize automatically.
3. For Supabase-backed **development** apply existing migrations in order and then `supabase/migrations/20261201044230_gex_research_ledger.sql`. It extends allowed ledger record kinds and adds a restrictive anonymous-read policy for GEX records. It adds no service-role access and does not relax existing append-only owner RLS. This migration has not been applied to any hosted database.
4. Existing server-only `ALPACA_PAPER_KEY_ID` and `ALPACA_PAPER_SECRET_KEY` provide market-data access. Configure them through your development host's secret settings, never browser fields, chat or git. No new market-data credential is required. If unavailable, collection explicitly reports unavailable. Supabase authentication continues to use `QE_SUPABASE_URL` and `QE_SUPABASE_PUBLISHABLE_KEY` plus the user's session; never a service-role key.
5. Sign in, open Research → Gamma exposure, enable observational collection, and collect during an exchange session. Inspect coverage/flags before using an estimate. Enabling collection alone does not launch a daemon.
6. Optionally set `QE_GEX_TOKEN` to your **development dashboard session** in the worker environment and run:

```sh
python -m quant_engine.gex.worker --base-url http://127.0.0.1:8765 --once
python -m quant_engine.gex.worker --base-url http://127.0.0.1:8765
```

Use the HTTPS preview origin for a remotely hosted development dashboard. Keep the worker on a persistent development host; a serverless browser request is not a scheduler. Session expiry stops the worker; restart with a refreshed development session. The worker has no brokerage credentials or order endpoint. A per-scope API failure is saved as unavailable; authentication/network failure stops the worker. No automatic credential refresh is provided.

7. Accumulate snapshots alongside historical bars; then select a matching saved SPY/QQQ backtest in the GEX panel. Earlier runs usually show insufficient data until genuinely contemporaneous coverage exists. Disable collection in the panel and stop the worker to end observation.

## Preview review

Open the draft PR against `dev/quant-engine`. Use an isolated preview of that branch with development authentication/storage and the existing dashboard entrypoint, as documented in `docs/DASHBOARD.md`. Apply the proposed migration only to its development database before testing. Do not point a preview at production state, merge to main, or promote a production deployment. This change adds no Vercel settings, workflow permissions or deployment changes.

## API

All routes use existing dashboard authentication and owner isolation:

- `GET/POST /api/gex/settings` — optimistic independent settings revision; POST requires version, enabled and reason.
- `POST /api/gex/collect` — body `{ "symbol": "SPY", "scope": "0dte" }`.
- `POST /api/gex/collector/tick` — calendar-gated explicit worker cycle.
- `GET /api/gex/latest?symbol=SPY&scope=0dte` — cached context, never provider polling.
- `GET /api/gex/history?symbol=SPY&scope=0dte&offset=0` — immutable history and next offset.
- `GET /api/gex/inputs/{part_id}` — exact normalized contract inputs referenced by the snapshot.
- `GET /api/gex/audit` — settings audit.
- `POST /api/gex/comparisons/{run_id}?scope=0dte` — new immutable comparison trial.
- `GET /api/gex/comparisons` — saved reports.
- `GET /api/gex/comparison-parts/{part_id}` — chunked immutable trade/snapshot evidence referenced by each split.
- Existing `/api/terminal/chart` accepts `gex_scope=0dte` or `0_30d`.

## Files

Created: `quant_engine/gex/{__init__,provider,model,service,api,comparison,worker}.py`, `quant_engine/dashboard/static/gex.js`, the migration above, `quant_engine/tests/test_gex.py`, `quant_engine/tests/browser/gex-{dom,browser}.mjs`, and this guide.

Modified: dashboard `app.py`, static `index.html`/`terminal.js`; shadow `service.py`; terminal `api.py`/`charts.py`/`store.py`; migration regression script. The store adds offset pagination. Production relay, paper executor, risk engine, original backtesting implementation, Vercel configuration and existing credentials remain untouched.

## Validation

Validation results: **511 passed, 1 skipped** across `tests research/tests quant_engine/tests` (Python 3.15 on this host; project target remains 3.12). The one existing FastAPI/httpx deprecation warning remains. PGlite migration and GEX/terminal DOM tests passed.

Run all three Python suites, the PGlite migration test and the GEX DOM test. `gex-browser.mjs` provides repeatable Chromium/WebKit checks when the host permits launching test browsers. On this host, macOS denied Playwright's browser process registration; desktop and 390×844 responsive browser interactions were instead verified through the connected browser. This is responsive viewport verification, not a claim of real iPhone hardware testing. Screenshots are supplied with the review deliverable. Test data is disposable; no brokerage order or real provider call was made.

## Official data contracts

- [Alpaca option chain and indicative-feed limitations](https://docs.alpaca.markets/us/reference/optionchain)
- [Alpaca option contract metadata](https://docs.alpaca.markets/us/reference/get-options-contracts)
- [Alpaca options trading documentation](https://docs.alpaca.markets/us/docs/options-trading)

## Screenshots

Disposable local preview with no connected provider; these screenshots intentionally show unavailable market evidence.

![Desktop GEX research](images/gex-desktop.jpg)
![390-pixel mobile GEX research](images/gex-iphone.jpg)
