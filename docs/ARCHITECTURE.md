# Architecture

`public-relay` is a FastAPI webhook relay deployed on Vercel (`app.py` -> `api/index.py`) with persistent state in Supabase Postgres. It receives TradingView strategy alerts, selects 0DTE (or configured-expiry) single-leg option contracts using Public.com market data, enforces allowlist/hours/daily-cap guardrails, and routes execution according to `MODE` (`PREFLIGHT`, `PAPER`, or `LIVE`).

This repository also contains two sibling modules that are not wired into the live webhook path yet:

- `quant_engine/risk/` — standalone portfolio risk engine (`docs/RISK_ENGINE.md`).
- `research/` — stdlib Python backtester and implied-vol pricer mirroring relay selection and exits (`research/results/summary.json`, `tradingview/qqq_ema_vwap_0dte.pine`).

## Request flow

```mermaid
flowchart TD
    TV[TradingView Alert] -->|POST /webhook + passphrase| WH["api/index.py<br/>FastAPI (app.py)"]
    OP[Operator / Script] -->|POST /preflight + passphrase| PF_EP["Read-only preflight<br/>(no state writes)"]
    OP -->|POST /levels + Bearer CRON_SECRET| LVL["Store daily UW levels<br/>(daily_levels)"]
    EXT[External Scheduler] -->|GET/POST /flowvwap-monitor<br/>+ Bearer CRON_SECRET| MON["FlowVWAP monitor<br/>(stop / target / 11:30 flatten)"]
    CRON["Vercel Cron (13:00 UTC)<br/>or Manual Call"] -->|GET /keepalive or /jobs/drain<br/>+ Bearer CRON_SECRET| KA["Ping Supabase,<br/>drain relay_jobs,<br/>reconcile paper fills"]

    WH --> ASYNC{WEBHOOK_ASYNC?}
    ASYNC -->|true| ENQ["Supabase relay_enqueue_job<br/>(relay_jobs, strips secrets)"]
    ENQ -->|200 queued: true| TV
    ENQ -->|BackgroundTasks / drain_jobs| RUN[run_alert]
    ASYNC -->|false| RUN
    KA -->|WEBHOOK_ASYNC=true| RUN

    RUN --> RES["Supabase relay_reserve<br/>(processed_alerts idempotency)"]
    RES -->|duplicate| DUP[200 duplicate: true]
    RES -->|new alert| PROF["Resolve strategy profile<br/>(BUILTIN_STRATEGY_OVERRIDES + STRATEGY_OVERRIDES)"]

    PROF --> SEL["Contract selection / close prep<br/>(Public.com chain, greeks, quotes;<br/>FlowVWAP gates via api/flowvwap.py)"]
    SEL --> CAPS["Validate & reserve daily caps<br/>(Supabase relay_try_consume)"]

    CAPS --> MODE{Effective MODE &<br/>live ceiling}
    MODE -->|PREFLIGHT| PF["Public.com preflight/single-leg<br/>(order_placed: false;<br/>reports TP/stop only)"]
    MODE -->|"PAPER (or LIVE for<br/>non-live strategies)"| ALP["Alpaca Paper API<br/>(paper-api.alpaca.markets)<br/>buy_to_open -> poll -> TP/stop"]
    MODE -->|"LIVE + LIVE_CONFIRM<br/>(PremarketES only, 1 lot)"| PUB["Public.com portfolio/v2 cash check<br/>-> preflight -> /order"]

    PF --> BOOK["Persist open_positions,<br/>contract_picks, processed_alerts"]
    ALP --> BOOK
    PUB --> BOOK
    PF_EP --> SEL
    MON --> ALP
    MON --> PUB
```

## Components

| Component | Where | Role |
| --- | --- | --- |
| FastAPI entrypoint | `app.py` | Re-exports `app` from `api/index.py` for Vercel's FastAPI preset and local ASGI servers (`uvicorn app:app`). |
| Relay core | `api/index.py` (~3,868 lines) | Env config (`Settings.from_env`), validation, OCC/underlying selection, exit planning, Supabase RPC client (`Store`), Public.com client (`PublicClient`), Alpaca paper client (`AlpacaClient`) and data fallback (`AlpacaData`), async job queue drain, and all 7 HTTP endpoints. |
| FlowVWAP rules | `api/flowvwap.py` | Pure functions for FlowVWAP entry window (09:30–11:30 ET), flip-skip check, regime check (`open_930 < prior_rth_low` and `TREND_SHORT`), King-capped underlying stop/target math, and bar parsing. |
| State store | `supabase/migrations/0001`–`0007` | RLS-locked Postgres tables (`processed_alerts`, `daily_counters`, `open_positions`, `contract_picks`, `daily_levels`, `relay_jobs`) accessed solely through `service_role` PostgREST RPCs (`relay_reserve`, `relay_try_consume`, `relay_release`, `relay_get_position`, `relay_record_open`, `relay_record_close`, `relay_list_open_positions`, `relay_save_paper`, `relay_upsert_levels`, `relay_save_session`, `relay_get_levels`, `relay_enqueue_job`, `relay_claim_jobs`, `relay_finish_job`). |
| Strategy profiles | `BUILTIN_STRATEGY_OVERRIDES` in `api/index.py` | Checked-in profiles for `FlowVWAP`, `QQQ_EMA_VWAP`, `PremarketES`, and `PremarketES_MU`, overridable per key via `STRATEGY_OVERRIDES`. Any unlisted strategy uses global env defaults. |
| Modes & live ceiling | `Settings.from_env`, `LIVE_STRATEGY_CEILING` | `PREFLIGHT` (default, never places), `PAPER` (Alpaca paper host only), `LIVE` (requires `MODE=LIVE` and `LIVE_CONFIRM=I_UNDERSTAND`; live Public.com execution is hard-capped to `PremarketES`, 1 contract, `$2.50` max premium, 1 entry/day, `$250`/day; all other strategies route to Alpaca paper). |
| Deploy config | `vercel.json` | Vercel FastAPI preset, region `iad1`, single weekday cron (`0 13 * * 1-5` UTC -> `GET /keepalive`). |
| TradingView assets | `tradingview/qqq_ema_vwap_0dte.pine`, `sample_alert.json` | Pine v6 strategy for `QQQ_EMA_VWAP` and ready-to-paste webhook alert JSON templates. |
| Standalone risk engine | `quant_engine/risk/` | Broker-agnostic portfolio risk gate with equity-relative sizing, daily/weekly loss lockouts, and file-backed persistent kill switch (`docs/RISK_ENGINE.md`). Not yet called by `api/index.py`. |
| Strategy research | `research/` | Stdlib Python backtester (`backtest.py`, `pricing.py`, `strategies.py`, `fetch_data.py`) that mirrors relay selection and exit logic; output in `research/results/summary.json`. |

## How the pieces connect

1. **Ingress & authentication.**
   - `POST /webhook` and `POST /preflight` authenticate using a constant-time comparison (`hmac.compare_digest`) against `WEBHOOK_PASSPHRASE` inside the JSON body.
   - `GET /keepalive`, `POST /levels`, `GET`/`POST /flowvwap-monitor`, and `GET`/`POST /jobs/drain` authenticate with `Authorization: Bearer <CRON_SECRET>`.
   - `GET /health` is unauthenticated and returns non-secret configuration (`Settings.public_view()`), connectivity flags, and (in `MODE=PAPER`) Alpaca account status/equity.
2. **Synchronous vs. async webhook handling.**
   - When `WEBHOOK_ASYNC=false` (default), `POST /webhook` runs `run_alert()` inline and returns the final HTTP status (`200`, `409`, `422`, `502`, or `503`).
   - When `WEBHOOK_ASYNC=true` (requires migration `0007_relay_jobs.sql`), `POST /webhook` strips secret keys (`job_payload()`), inserts into `relay_jobs` via `relay_enqueue_job`, schedules `drain_jobs` on FastAPI `BackgroundTasks`, and immediately returns `200 {"ok": true, "queued": true, ...}` so TradingView does not time out. If the serverless instance terminates before the background task completes, `/jobs/drain` or `/keepalive` claims pending/stale jobs (lock timeout 90s, up to 3 attempts) and processes them.
3. **Contract selection & position tracking.**
   - Raw OCC option symbols (e.g., `AAPL261120C00250000`) are validated and forwarded directly without position tracking.
   - Underlying symbols (`SPY`, `QQQ`, `MU`, or allowlisted tickers) look up the open row in `open_positions` keyed by `(underlying, strategy, mode)` and infer `open` vs. `close` from `open_close`, `market_position`, `prev_market_position`, and `side`.
   - On open, `PublicClient` fetches the option chain for `today_et + EXPIRY_DAYS` and greeks, filters strikes to `[-otm_points, +itm_points]` relative to `underlying_price` (or Public equity quote), picks the contract closest to `[delta_band_min, delta_band_max]`, and prices the limit at bid/ask mid (falling back to `OPEN_LIMIT_FALLBACK`).
   - On close/flatten, the relay cancels resting take-profit/stop orders (in `PAPER`) or reports cancels (in `PREFLIGHT`/`LIVE`), calculates remaining open contracts, and sells them at mid (or `CLOSE_LIMIT_FALLBACK`; `LIVE` flattens sell at bid).
4. **Data sources & fail-closed state.**
   - All broker and Supabase HTTP calls use `httpx.AsyncClient` with explicit timeouts (5s Supabase, 8s Alpaca Data, 10s Public/Alpaca Trading).
   - If Supabase is unconfigured or unreachable, `/webhook`, `/keepalive`, `/levels`, `/flowvwap-monitor`, and `/jobs/drain` fail closed with `503`.
   - For FlowVWAP session facts (`open_930`, `prior_rth_low`), the relay queries Public.com regular-hours bars first and falls back to `AlpacaData` (`https://data.alpaca.markets` IEX feed) if Alpaca keys are configured.

## Existing risk controls

- Underlying allowlist (`ALLOWLIST`, plus built-in `QQQ`, and `MU` on `PremarketES_MU` only); per-order `MAX_QTY`; `MAX_PREMIUM` on opens only.
- `MAX_ORDERS_PER_DAY` and `MAX_DAILY_OPENS` (dollars of open premium) per ET day and mode, shared across strategies; `MAX_EXIT_ORDERS_PER_DAY` for take-profit, stop, and flatten orders.
- Market-hours window 09:31–15:55 ET; FlowVWAP 09:30–11:30 ET; paper 0DTE entry cutoffs at 15:30 ET (`SPY`, `QQQ`) and 15:15 ET (all others).
- Live ceiling enforced in code, not env: `PremarketES` only, 1 contract, settled-cash check (`cashOnlyBuyingPower` / `optionsBuyingPower`), preflight buying-power check, deterministic UUIDv5 `orderId` per alert.
- Supabase unreachable fails closed (`503`).

These are spend and count controls. None of them measure realized or unrealized loss.

---

## Execution and risk-management weaknesses (Milestone 1 review)

The review below was performed at `main` commit `5922da0` ("Route live Public.com orders to PremarketES only"). Line references are from `api/index.py` at that commit; the behaviors remain present on `main` because Milestone 1 intentionally left `api/index.py` untouched. Severity reflects money at risk on the paper and live books. "Verified" means reproduced against the relay with test fakes during the review.

### High

**H1. Close alerts are rejected outside 09:31–15:55 ET (verified).** The hours check runs before the open/close decision for every strategy except FlowVWAP (`prepare_underlying`, the paper OCC path, and the non-paper OCC path). A `PremarketES` flat alert at 15:56 ET returns `422 outside trading window`. A 0DTE position whose close alert arrives late, or after 15:55, cannot be exited by alert. On paper Alpaca liquidates at 15:45; on the live Public.com book nothing else closes it.

**H2. The exit-order cap rejects flattens (verified).** Closes call `try_consume(..., is_exit=True)`, and `relay_try_consume` returns `MAX_EXIT_ORDERS_PER_DAY reached` once the count is used. With the cap at 1, the second flatten of the day (a different position) returned `422`. The default of 6 is shared with take-profit and stop placements (3 per round trip with both), so the third flatten on a day with two bracketed round trips is refused.

**H3. `EXITS_COUNT_TOWARD_ORDER_CAP=true` lets the entry cap block exits.** The same call increments and checks `MAX_ORDERS_PER_DAY` for closes. `tests/test_index.py::test_exits_can_count_toward_the_order_cap` pins this: a close after the cap is full returns `422`. Default is off (and `PAPER` forces `exit_counts=False`).

**H4. No loss-based limits or equity-relative sizing.** There is no realized or unrealized P&L tracking, no daily or weekly loss stop, and no per-trade risk budget. Paper sizes are fixed (5 contracts for FlowVWAP, PremarketES, and PremarketES_MU) regardless of account equity. FlowVWAP has no premium cap (`max_premium: None`), so its only dollar bound is the shared `MAX_DAILY_OPENS`.

**H5. No runtime kill switch.** Settings are read once at start. Halting entries means editing Vercel env and redeploying. There is no endpoint, flag, or table that stops new entries while leaving exits working.

### Medium

**M1. `validate()` applies `MAX_QTY` to closes.** A close larger than the current profile's `max_qty` is rejected. Underlying flattens are sized from the stored position, so this bites when `STRATEGY_OVERRIDES` lowers `max_qty` while a position is open, or on an OCC close.

**M2. A rejected alert id cannot be retried.** `relay_reserve` runs first and is never released, so a close that failed on a transient `502` returns `200 duplicate` when resent with the same `alert_id`. TradingView ids include `{{timenow}}`, so a manual resend has to use a new id.

**M3. Live protective exits are not at the broker.** The live take-profit and stop are preflighted and reported, not submitted. `PremarketES` depends entirely on its TradingView close alert, and the FlowVWAP monitor skips it. Combined with H1, a missed or late alert leaves the live contract open into expiry.

**M4. The FlowVWAP monitor cannot exit without an option quote.** `PAPER` and `LIVE` return an error and place nothing; the next minute retries. The every-minute scheduler is external and not in the repo.

**M5. Paper fills that miss the in-request poll wait for `/keepalive`.** A paper entry still working after ~2.5s is stored `PENDING` without exits. The only cron is 13:00 UTC, before the open, so same-day exits for that position rely on a manual keepalive or the next alert.

**M6. Exchange holidays and half days are not detected.** On a 13:00 close the 15:55 window is wrong for entries and exits.

**M7. No broker position reconciliation.** Positions are the relay's own rows. A `LIVE` transport error during `place()` keeps the caps consumed (safe) but records no position, so the close alert then fails with `no open position`. `PREFLIGHT` records positions as if filled.

### Low

**L1.** Audit writes to `processed_alerts` swallow failures. The decision stands; only the record is lost.

**L2.** One ~3.8k-line module (`api/index.py`) mixes config, clients, sizing, state, and routing, so risk logic cannot be tested without the HTTP stack and fakes. This is why `quant_engine/risk` is a separate package.

**L3.** Option tick rounding in `PREFLIGHT` and `LIVE` uses the `$3` rule (`$0.01` under `$3`, `$0.05` at/above `$3`) because the penny-program flag (`ppind`) is only known on Alpaca.

## What Milestone 1 added

Milestone 1 left `api/`, `supabase/`, `tradingview/`, `vercel.json`, and existing relay behavior untouched, and added `quant_engine/risk` — a standalone risk engine addressing H4 and H5 while guaranteeing it cannot reproduce H1–H3 (see `docs/RISK_ENGINE.md` and `docs/MILESTONE_1.md`). Fixing H1–H3 inside the relay and wiring the risk engine into `MODE=PAPER` are planned follow-up milestones.
