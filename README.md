# public-relay

A FastAPI webhook relay that translates TradingView strategy alerts into single-leg options orders (0DTE by default) using Public.com for contract selection/preflight/live `PremarketES` orders, Alpaca Paper for rehearsing fills, and Supabase Postgres for idempotency, daily caps, position state, and optional async job queueing.

Deployed on Vercel (`app.py` -> `api/index.py`, region `iad1`). Defaults safely to `MODE=PREFLIGHT`, which never places an order.

> **Quant Engine V1:** Ongoing Quant Engine V1 development lives on `dev/quant-engine`. Read [`AGENTS.md`](AGENTS.md) before making changes. The standalone portfolio risk engine is in [`quant_engine/risk/`](docs/RISK_ENGINE.md) (not yet wired into `api/index.py`), and known relay weaknesses are cataloged in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Documentation

- [**Hands-on Tutorial**](docs/TUTORIAL.md) — 10–15 minute walkthrough from `git clone` to a working local relay, tests, and mocked 0DTE open/flatten cycle.
- [**Architecture**](docs/ARCHITECTURE.md) — Request-flow Mermaid diagram, component map, and Milestone 1 execution/risk review.
- [**Portfolio Risk Engine**](docs/RISK_ENGINE.md) — Design, API, and CLI for `quant_engine/risk/`.
- [**Milestone 1 Notes**](docs/MILESTONE_1.md) — Scope delivered, test summary, and planned next steps.
- [**Agent & Safety Rules**](AGENTS.md) — Hard safety rules, risk constraints, and development workflow.
- [**Environment Template**](.env.example) & [**Alert Templates**](sample_alert.json) — Placeholder env config and TradingView webhook JSON templates.

---

## Why it exists

TradingView strategies emit equity/index signals (`BUY` / `SELL` / `flat`), not broker-ready OCC option orders. `public-relay` bridges that gap with:

- **Automatic 0DTE contract selection:** Given an underlying (`SPY`, `QQQ`, `MU`, or allowlisted tickers), it queries Public.com's option chain and greeks, filters strikes inside the strategy's ITM/OTM window, ranks by `|delta|` band, and prices limit orders at bid/ask mid (with configurable fallback).
- **Per-strategy profiles:** Checked-in profiles for `FlowVWAP`, `QQQ_EMA_VWAP`, `PremarketES`, and `PremarketES_MU`, plus optional JSON overrides via `STRATEGY_OVERRIDES`.
- **Position lifecycle & guardrails:** Atomic Supabase RPCs enforce alert idempotency (`alert_id`), per-day order/spend/exit caps, allowlists, market-hours windows, and one open position per `(underlying, strategy, mode)`.
- **Safe progression from dry run to paper to tightly-capped live:** `PREFLIGHT` never places orders; `PAPER` routes to `paper-api.alpaca.markets` only; `LIVE` requires `MODE=LIVE` + `LIVE_CONFIRM=I_UNDERSTAND` and is code-capped to 1-contract `PremarketES` entries (`$2.50` max premium, 1 entry/day, `$250`/day) while routing all other strategies to Alpaca paper.

---

## Quick start

```bash
git clone https://github.com/mignognanick/public-relay.git
cd public-relay
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt

# Run all 311 unit/integration tests (Public.com, Alpaca, and Supabase are mocked)
python3 -m pytest -q tests research/tests quant_engine/tests

# Start locally in safe PREFLIGHT mode (no external accounts required to inspect /health)
WEBHOOK_PASSPHRASE=replace-with-local-passphrase \
MODE=PREFLIGHT \
ALLOWLIST=SPY,QQQ \
ENFORCE_MARKET_HOURS=false \
python3 -m uvicorn app:app --host 127.0.0.1 --port 8000
```

In a second terminal:

```bash
curl -s http://127.0.0.1:8000/health | python3 -m json.tool
```

For a step-by-step walkthrough including a full mocked open/duplicate/flatten cycle, see [**docs/TUTORIAL.md**](docs/TUTORIAL.md).

---

## Requirements

- **Python 3.12** (standard library + `fastapi==0.146.0`, `httpx==0.28.1` in `requirements.txt`; `pytest==9.1.1` and `uvicorn==0.56.0` in `requirements-dev.txt` for local serving and tests).
- **Supabase Postgres** project with `supabase/migrations/0001_relay_state.sql` through `0007_relay_jobs.sql` applied in order (fails closed with `503` if unconfigured or unreachable).
- **Public.com API** secret (`PUBLIC_SECRET`) for option chains, greeks, quotes, preflight, and live `PremarketES` orders.
- **Alpaca Paper account** (`ALPACA_KEY_ID`, `ALPACA_SECRET_KEY`) for `MODE=PAPER` and for non-live strategies when `MODE=LIVE`.
- **Vercel** account for serverless deployment (`vercel.json`), plus an optional external scheduler (e.g., cron-job.org or GitHub Actions) if running `FlowVWAP`.

---

## Configuration

All relay settings are read from environment variables **once at process start** (`Settings.from_env` in `api/index.py`). Changing a variable requires restarting the local server or redeploying on Vercel. Start from [`.env.example`](.env.example) and never commit real credentials. The tables below list code defaults and placeholders only; deployment-specific values are kept in a private runbook.

### Core secrets & external services

| Variable | Required? | Default | What it does |
| --- | --- | --- | --- |
| `PUBLIC_SECRET` | Required for broker/chain calls | empty | Public.com API secret (`public.com > Settings > API`). Required for contract selection, quotes, `/preflight`, and live orders. |
| `WEBHOOK_PASSPHRASE` | Required for `/webhook` and `/preflight` | empty | Shared secret checked via constant-time comparison against the alert JSON `passphrase` field. Blank rejects all calls with `401`. |
| `SUPABASE_URL` | Required for stateful endpoints | empty | Supabase project URL (e.g., `https://your-project-ref.supabase.co`). Missing causes `/webhook`, `/keepalive`, `/levels`, `/flowvwap-monitor`, `/jobs/drain`, and underlying `/preflight` to return `503`. |
| `SUPABASE_SERVICE_KEY` | Required with `SUPABASE_URL` | empty | Supabase `service_role` key. Server-side only; never place in TradingView or client code. |
| `CRON_SECRET` | Required for cron/ops endpoints | empty | Bearer token (`Authorization: Bearer $CRON_SECRET`) for `GET /keepalive`, `POST /levels`, `/flowvwap-monitor`, and `/jobs/drain`. Blank rejects all calls with `401`. |
| `PUBLIC_ACCOUNT_ID` | Optional (`PREFLIGHT`/`PAPER`); **Required** for `LIVE` | empty | Public.com brokerage account ID. Blank auto-selects the first account reporting an options level in `PREFLIGHT`/`PAPER`; blank rejects `LIVE` orders with `422`. |

### Execution mode, Alpaca paper & live guardrails

| Variable | Required? | Default | What it does |
| --- | --- | --- | --- |
| `MODE` | Optional | `PREFLIGHT` | `PREFLIGHT` never places an order. `PAPER` places on Alpaca paper and ignores `LIVE_CONFIRM`. `LIVE` is ignored (falls back to `PREFLIGHT`) unless `LIVE_CONFIRM=I_UNDERSTAND`. |
| `LIVE_CONFIRM` | Required only for `MODE=LIVE` | empty | Must be set to exactly `I_UNDERSTAND` together with `MODE=LIVE`. |
| `LIVE_STRATEGIES` | Optional | `PremarketES` | Comma-separated strategies eligible for Public.com live orders. Intersected with the code ceiling `LIVE_STRATEGY_CEILING = {"PremarketES"}`; other names are ignored and cannot widen the ceiling. |
| `LIVE_MAX_PREMIUM` | Optional | `2.50` | Max limit price per contract on live opens. Refuses to start if `<= 0` or `> 2.50`. |
| `LIVE_MAX_ORDERS_PER_DAY` | Optional | `1` | Live entry orders per ET day. Refuses to start outside `1..1`. |
| `LIVE_MAX_DAILY_OPENS` | Optional | `250.00` | Max dollars of live OPEN premium per ET day. Refuses to start if `<= 0` or `> 250.00`. |
| `ALPACA_KEY_ID` | Required for `MODE=PAPER`; optional for `MODE=LIVE` | empty | Alpaca Paper API key ID. In `MODE=LIVE`, keeps non-live strategies on paper; if any `ALPACA_*` var is set in `LIVE`, both key and secret are required. Ignored in `PREFLIGHT`. |
| `ALPACA_SECRET_KEY` | Required with `ALPACA_KEY_ID` | empty | Alpaca Paper API secret key. Do not use a live Alpaca trading key. |
| `ALPACA_BASE_URL` | Optional | `https://paper-api.alpaca.markets` | Must be `https://paper-api.alpaca.markets`; startup raises `ValueError` for any other host. |

### Global guardrails & strategy overrides

| Variable | Required? | Default | What it does |
| --- | --- | --- | --- |
| `ALLOWLIST` | Optional | empty | Comma-separated allowed underlyings (e.g., `SPY,QQQ,AAPL`). `QQQ` is always added automatically (`BUILTIN_UNDERLYINGS`), and `MU` is auto-allowed on `PremarketES_MU` only. |
| `MAX_QTY` | Optional | `1` | Max contracts per order (`1–100`). Overridable per strategy. Partial take-profit requires at least `2` unless `TP_SINGLE=true`. |
| `MAX_PREMIUM` | Optional | `5.00` | Max limit price per contract on OPEN orders. Closes, flattens, take-profit, and stop orders are never capped. Overridable per strategy (`null` disables). |
| `STRATEGY_OVERRIDES` | Optional | empty | JSON object keyed by exact strategy name merging per key on top of `BUILTIN_STRATEGY_OVERRIDES` (e.g., `{"QQQ_EMA_VWAP":{"max_premium":"6.00","stop_loss_percent":null}}`). |
| `MAX_ORDERS_PER_DAY` | Optional | `3` | Entry orders per ET day (`1–1000`), counted per `(day, mode)` and shared across strategies. |
| `MAX_DAILY_OPENS` | Optional | `1500` | Max dollars of OPEN premium per ET day (`limit × full qty × 100`), shared across strategies. |
| `MAX_EXIT_ORDERS_PER_DAY` | Optional | `6` | Take-profit, stop, and flatten orders per ET day (`1–1000`). A round trip with TP + stop + flatten uses 3. |
| `EXITS_COUNT_TOWARD_ORDER_CAP` | Optional | `false` | When `true`, exits also consume `MAX_ORDERS_PER_DAY` (ignored in `PAPER` mode, where `exit_counts=False`). |
| `ENFORCE_MARKET_HOURS` | Optional | `true` | Reject alerts outside Mon–Fri `09:31–15:55` ET (FlowVWAP entries use `09:30–11:30` ET). Exchange holidays and half days are not detected. |

### Contract selection & exits

| Variable | Required? | Default | What it does |
| --- | --- | --- | --- |
| `DELTA_BAND_MIN` | Optional | `0.50` | Low end of target `\|delta\|` band (`0 <= min <= max <= 1`). Overridable per strategy. |
| `DELTA_BAND_MAX` | Optional | `0.60` | High end of target `\|delta\|` band (`0 <= min <= max <= 1`). Overridable per strategy. |
| `ITM_POINTS` | Optional | `5` | Max points in the money for candidate strikes (`0–50`; `0` is ATM only). Overridable per strategy. |
| `EXPIRY_DAYS` | Optional | `0` | Calendar days after today in `America/New_York` (`0–30`; `0` is 0DTE). The chain must list that date. |
| `OPEN_LIMIT_FALLBACK` | Optional | `ask` | Pricing fallback when bid/ask mid is missing on an open: `ask`, `bid`, or `reject`. |
| `CLOSE_LIMIT_FALLBACK` | Optional | `bid` | Pricing fallback when bid/ask mid is missing on a flatten: `ask`, `bid`, or `reject`. |
| `TP_PERCENT` | Optional | `20` | Take-profit limit = `entry × (1 + TP_PERCENT / 100)` (`0–500`), rounded to the option tick. Overridable per strategy. |
| `TP_FRACTION` | Optional | `0.50` | Fraction of contracts to sell at take-profit (`0–1`), rounded down, minimum 1 when `qty >= 2`. |
| `TP_SINGLE` | Optional | `false` | When `true`, 1-contract opens also attach a take-profit. Overridable per strategy. |
| `STOP_LOSS_PERCENT` | Optional | empty (off) | Optional stop-limit percent below entry (strictly between `0` and `100`). Overridable per strategy (`null` disables). |

### Async queue & test controls

| Variable | Required? | Default | What it does |
| --- | --- | --- | --- |
| `WEBHOOK_ASYNC` | Optional | `false` | When `true`, `POST /webhook` inserts into `relay_jobs` (requires migration `0007_relay_jobs.sql`), returns `200 {"queued": true}`, and runs the order in a background task / `/jobs/drain` / `/keepalive`. |
| `RELAY_NO_AUTOAPP` | Optional | unset | Set to `1` to import `api/index.py` without instantiating the module-level `app = create_app()` (used by test suites). |

### Standalone portfolio risk engine (`quant_engine/risk` — not wired into `api/index.py` yet)

Read by `RiskConfig.from_env(os.environ)` (used by `python3 -m quant_engine.risk.cli`). Every percentage is a percent of account equity (`0.25` = `0.25%`). See [`docs/RISK_ENGINE.md`](docs/RISK_ENGINE.md).

| Variable | Required? | Default | What it does |
| --- | --- | --- | --- |
| `RISK_MAX_TRADE_RISK_PCT` | Optional | `0.25` | Maximum planned risk per trade (`> 0` and `<= max_open_risk_pct`). |
| `RISK_DAILY_LOSS_LIMIT_PCT` | Optional | `0.75` | Daily loss threshold vs. ET day-start equity (`> 0` and `<= weekly_loss_limit_pct`). |
| `RISK_WEEKLY_LOSS_LIMIT_PCT` | Optional | `2.00` | Weekly loss threshold vs. ISO week-start equity (`> 0` and `<= 100`). |
| `RISK_MAX_OPEN_RISK_PCT` | Optional | `0.50` | Aggregate planned open risk across all `PENDING` and `OPEN` positions. |
| `RISK_MAX_GROSS_EXPOSURE_PCT` | Optional | `100` | Gross entry notional cap (`100` = no leverage; `> 0` and `<= 1000`). |
| `RISK_MAX_SNAPSHOT_AGE_SECONDS` | Optional | `120` | Maximum allowed age of an `AccountSnapshot` (`1–86400` seconds). |
| `RISK_KILL_SWITCH_ON_WEEKLY_BREACH` | Optional | `true` | Automatically engage the persistent kill switch on a weekly loss breach. |

---

## Running locally & deploying

### Local development

```bash
cp .env.example .env
# Edit .env with your placeholder/dev values (keep MODE=PREFLIGHT), then export them:
set -a && source .env && set +a
python3 -m uvicorn app:app --host 127.0.0.1 --port 8000 --reload
```

### Supabase migrations (apply in order before deploying)

Apply every SQL file in `supabase/migrations/` in numeric order (they replace PostgREST RPC signatures and drop old overloads):

1. `0001_relay_state.sql` — `processed_alerts`, `daily_counters`, `relay_reserve`, `relay_try_consume`, `relay_release`.
2. `0002_positions_and_picks.sql` — `open_positions`, `contract_picks`, position RPCs.
3. `0003_take_profit_and_exit_caps.sql` — take-profit columns, `exit_orders` daily cap, updated RPCs (required for all alerts, including OCC).
4. `0004_flatten_and_stop.sql` — filled quantities and optional stop columns/RPCs.
5. `0005_paper_orders.sql` — Alpaca entry tracking columns, `relay_list_open_positions`, `relay_save_paper` (required before `MODE=PAPER`).
6. `0006_flowvwap_levels.sql` — underlying exit levels on `open_positions` and `daily_levels` table/RPCs (required before serving `FlowVWAP`).
7. `0007_relay_jobs.sql` — `relay_jobs` table and `relay_enqueue_job` / `relay_claim_jobs` / `relay_finish_job` RPCs (required before enabling `WEBHOOK_ASYNC=true`).

### Deploying to Vercel

`vercel.json` configures Vercel's FastAPI framework preset (`app.py` exports `app`), region `iad1`, and a weekday cron job (`0 13 * * 1-5` UTC -> `GET /keepalive`).

1. Import the repository in Vercel and configure your environment variables under **Project Settings -> Environment Variables** (never commit secrets).
2. Start with `MODE=PREFLIGHT` (or `MODE=PAPER` once Alpaca Paper keys and `0005` are in place) and redeploy whenever you change an env var.
3. Verify `GET https://<your-deployment>/health`.
4. If running `FlowVWAP`, configure an external scheduler (cron-job.org, GitHub Actions, etc.) to:
   - `POST https://<your-deployment>/levels` once around `09:15 ET` with that day's `flip`, `king`, and `daybreak_bias`.
   - `GET https://<your-deployment>/flowvwap-monitor` every minute from `09:30` to `11:35 ET` on weekdays (do not add this to `vercel.json` crons unless on a paid Vercel cron tier):

```bash
curl -fsS -H "Authorization: Bearer $CRON_SECRET" \
  "https://<your-deployment>/flowvwap-monitor"
```

---

## API overview

| Endpoint | Methods | Auth | Purpose |
| --- | --- | --- | --- |
| `/health` | `GET` | None | Returns `mode`, config status flags, non-secret `settings` (including resolved per-strategy profiles and live ceilings), and (in `MODE=PAPER`) Alpaca account status/equity. |
| `/webhook` | `POST` | JSON `passphrase` (`WEBHOOK_PASSPHRASE`) | Receives a TradingView alert (`alert_id` required). Runs synchronously or enqueues to `relay_jobs` when `WEBHOOK_ASYNC=true`. |
| `/preflight` | `POST` | JSON `passphrase` (`WEBHOOK_PASSPHRASE`) | Read-only contract selection + Public.com `preflight/single-leg`. Ignores market hours, places no orders, writes no DB rows, and consumes no daily caps. |
| `/keepalive` | `GET` | `Authorization: Bearer $CRON_SECRET` | Pings Supabase, drains `relay_jobs` if `WEBHOOK_ASYNC=true`, and reconciles open Alpaca paper fills/exits in `PAPER` or `LIVE` mode. |
| `/levels` | `POST` | `Authorization: Bearer $CRON_SECRET` | Upserts daily FlowVWAP levels (`symbol`, `day`, `flip`, `king`, `daybreak_bias`) into `daily_levels` without erasing cached `open_930` / `prior_rth_low`. |
| `/flowvwap-monitor` | `GET`, `POST` | `Authorization: Bearer $CRON_SECRET` | Checks open `FlowVWAP` positions for the underlying stop (`-0.50`), King-capped target (`+1.00`), or `11:30 ET` flatten. Idempotent; skips `QQQ_EMA_VWAP`, `PremarketES`, and `PremarketES_MU`. Does not consume daily order/exit caps. |
| `/jobs/drain` | `GET`, `POST` | `Authorization: Bearer $CRON_SECRET` | Drains pending/stale jobs from `relay_jobs` when `WEBHOOK_ASYNC=true` (no-op with `skipped: true` when off). |

### `/levels` payload example

```json
{
  "symbol": "SPY",
  "day": "2026-11-03",
  "flip": 580.25,
  "king": 585.0,
  "daybreak_bias": "TREND_SHORT"
}
```

`symbol` defaults to `SPY` and `day` defaults to today in `America/New_York`.

---

## Strategy profiles & execution behavior

Checked-in defaults live in `BUILTIN_STRATEGY_OVERRIDES` in `api/index.py`. `STRATEGY_OVERRIDES` merges per key on top of these profiles. Overridable keys are: `delta_band_min`, `delta_band_max`, `itm_points`, `otm_points`, `max_premium`, `tp_percent`, `tp_single`, `take_profit`, `stop_loss_percent`, `max_qty`, `order_qty`, and `flow_rules`. Daily caps, expiry, limit fallbacks, and mode remain global.

| Strategy | Target `\|delta\|` | Strike window | Max premium (opens) | Exits | Qty |
| --- | --- | --- | --- | --- | --- |
| `FlowVWAP` | `0.50–0.60` | ATM through `0.50` ITM | none (`null`) | SPY underlying stop `0.50` / target `+1.00` (capped 2 strikes before UW King; skipped if room `< 0.50`) / `11:30 ET` flatten. No premium TP/stop. Entries `09:30–11:30 ET`. | `5` (`order_qty`) |
| `QQQ_EMA_VWAP` | `0.60–0.75` | ATM through `5` ITM | `5.00` | `50%` take-profit (`TP_SINGLE` on), premium stop off | `1` |
| `PremarketES` | `0.35–0.40` | ATM through `5` OTM | global `MAX_PREMIUM` | Close alert flattens whole position. No premium TP/stop; skipped by `/flowvwap-monitor`. | `5` (`order_qty`; `1` in `LIVE`) |
| `PremarketES_MU` | `0.125–0.15` | ATM through `70` OTM | global `MAX_PREMIUM` | Close alert flattens whole position. No premium TP/stop; `MU` auto-allowed for this profile only. Mon/Wed/Fri 0DTE only (`expiry_unavailable` if not listed). | `5` (`order_qty`) |
| Any other name | global (`0.50–0.60`) | ATM through global `ITM_POINTS` | global `MAX_PREMIUM` | global premium take-profit and optional stop | global `MAX_QTY` |

### Key behavioral details

- **Open vs. close inference:** An underlying alert with `open_close` omitted infers `open` vs. `close` from `market_position` / `prev_market_position` and `side`. A `CLOSE`, `market_position: "flat"`, reversal, or opposite-side alert flattens the stored `(underlying, strategy, mode)` position and **does not** open the opposite side on the same alert.
- **Public.com token caching:** Access tokens are cached per warm instance and refreshed 2 minutes before expiry (`TOKEN_VALIDITY_MIN = 15`) or automatically retried once on `401`.
- **Take-profit, stop, and option tick rounding:** On `PREFLIGHT` and `LIVE`, option prices round to `$0.01` under `$3` and `$0.05` at/above `$3`; on `PAPER`, Alpaca's `ppind` penny-program flag keeps `$0.01` above `$3` when true. On `PREFLIGHT`, take-profit and `STOP_LIMIT` exits are preflighted and reported only (never sent to `/order`). On `PAPER`, they are placed on Alpaca once the entry fills (in-request polling runs 5 times × 0.5s, and `/keepalive` reconciles any entry still `PENDING`).
- **Paper 0DTE cutoffs:** In `MODE=PAPER`, new 0DTE entries are rejected at or after `15:30 ET` for `SPY`/`QQQ` and `15:15 ET` for other underlyings (Alpaca auto-liquidates 0DTE options at `15:45 ET`).
- **Live `PremarketES` book (`MODE=LIVE` + `LIVE_CONFIRM=I_UNDERSTAND`):**
  - Hard-coded to `PremarketES` only (`LIVE_STRATEGY_CEILING`), `1` contract, `$2.50` max premium, `1` entry/day, `$250`/day. Every other strategy in the same process routes to Alpaca paper (and fails closed `503` if Alpaca keys are missing).
  - Requires `PUBLIC_ACCOUNT_ID` to be explicitly set, checks settled cash via `GET /userapigateway/trading/{accountId}/portfolio/v2` (`min(cashOnlyBuyingPower, optionsBuyingPower)`), verifies `preflight/single-leg` `buyingPowerRequirement <= settled_cash`, submits a DAY limit buy-to-open with a deterministic UUIDv5 `orderId`, and exits via marketable limit sell-to-close at the bid on the TradingView flat/close alert.
  - Protective TP/stop orders are **not** submitted on Public.com live orders (`PremarketES` relies on its TradingView close alert).
- **FlowVWAP session gates (`api/flowvwap.py`):** Skips the day if `|open_930 - flip| <= 1.00`. Requires `open_930 < prior_rth_low` and `daybreak_bias == "TREND_SHORT"` (missing inputs log `unverified` and allow entry). Session bars come from Public.com regular-hours bars with fallback to Alpaca IEX (`data.alpaca.markets`).

### TradingView alert messages

Paste one template object from [`sample_alert.json`](sample_alert.json) into the TradingView strategy alert **Message** box (condition: **Order fills only**) and replace only `REPLACE_WITH_WEBHOOK_PASSPHRASE`:

```json
{
  "passphrase": "REPLACE_WITH_WEBHOOK_PASSPHRASE",
  "symbol": "{{ticker}}",
  "side": "{{strategy.order.action}}",
  "qty": "{{strategy.order.contracts}}",
  "underlying_price": "{{close}}",
  "market_position": "{{strategy.market_position}}",
  "prev_market_position": "{{strategy.prev_market_position}}",
  "strategy": "PremarketES",
  "alert_id": "{{ticker}}-{{strategy.order.id}}-{{timenow}}"
}
```

Set `"strategy"` to `"FlowVWAP"`, `"PremarketES"`, `"PremarketES_MU"`, or `"QQQ_EMA_VWAP"` to select the matching checked-in profile. Unknown extra keys (such as `pm_log`) are ignored.

### Strategy research & Pine script

- [`tradingview/qqq_ema_vwap_0dte.pine`](tradingview/qqq_ema_vwap_0dte.pine) — Pine v6 strategy (`QQQ`, 5-minute regular trading hours, EMA 5/13 + VWAP filter, max 3 entries/day, 15:30 ET entry cutoff, 15:40 ET flatten).
- [`research/`](research/) — Stdlib-only Python backtester (`backtest.py`, `pricing.py`, `strategies.py`, `fetch_data.py`) calibrated to real 0DTE option marks (`research/data/` is git-ignored; summary in `research/results/summary.json`). Run `python3 -m pytest -q research/tests` to verify fill logic, or `python3 research/backtest.py` once `research/data/` is populated.

---

## Troubleshooting

| Symptom / Response | Likely Cause | What to Check |
| --- | --- | --- |
| `401 {"ok": false, "error": "unauthorized"}` on `/webhook` or `/preflight` | Missing or mismatched `WEBHOOK_PASSPHRASE` | Ensure `WEBHOOK_PASSPHRASE` is non-empty in the environment and matches the alert JSON `passphrase`. |
| `401 {"ok": false, "error": "unauthorized"}` on `/keepalive`, `/levels`, `/flowvwap-monitor`, or `/jobs/drain` | Missing or mismatched `CRON_SECRET` | Set `CRON_SECRET` and send header `Authorization: Bearer <CRON_SECRET>`. |
| `503 state store unavailable: StoreError` | Supabase env vars unset, unreachable, or missing migrations | Set `SUPABASE_URL` and `SUPABASE_SERVICE_KEY`, and verify `0001`–`0007` are applied in order (especially `0007` when `WEBHOOK_ASYNC=true`). |
| `422 outside trading window 09:31-15:55 ET` | Alert sent outside regular hours with `ENFORCE_MARKET_HOURS=true` | For local testing set `ENFORCE_MARKET_HOURS=false`, or use `POST /preflight` which ignores market hours. Note: holidays/half days are not detected. |
| `422 underlying <SYM> not in ALLOWLIST` | Ticker not permitted | Add the ticker to `ALLOWLIST` (note `QQQ` is always allowed, and `MU` is auto-allowed only for `PremarketES_MU`). |
| `422 no <SYM> call/put expiry on YYYY-MM-DD` | No listed 0DTE expiry for that symbol today (e.g., `MU` on Tue/Thu) | The relay intentionally does not roll to a later expiry (`EXPIRY_DAYS=0`). |
| `422 MAX_ORDERS_PER_DAY` / `MAX_EXIT_ORDERS_PER_DAY` / `daily OPEN spend cap` | Daily counter reached in `daily_counters` | Counters reset per ET day and are tracked separately per mode (`PREFLIGHT`, `PAPER`, `LIVE`). |
| `200 {"ok": true, "duplicate": true}` | `alert_id` was already reserved in `processed_alerts` (or `relay_jobs`) | Even rejected alerts reserve their `alert_id`. Send a new `alert_id` when retrying manually. |
| `502 upstream error: RuntimeError` | `PUBLIC_SECRET` is unset (or Public.com token/account lookup failed) | Set `PUBLIC_SECRET` and verify `GET /health` reports `"public_configured": true`. |
| `MODE=LIVE` still reports `"mode": "PREFLIGHT"` in `/health` | `LIVE_CONFIRM` missing or not exact | Both `MODE=LIVE` and `LIVE_CONFIRM=I_UNDERSTAND` are required. |
| Startup `ValueError` on boot | Invalid env var range, non-paper `ALPACA_BASE_URL`, missing Alpaca key/secret in `PAPER`, or `LIVE_MAX_*` above hard ceiling | Check stderr / Vercel build logs; `ALPACA_BASE_URL` must be `https://paper-api.alpaca.markets` and `LIVE_MAX_*` cannot exceed the checked-in ceilings. |
| `No module named uvicorn` locally | Only runtime dependencies (`requirements.txt`) were installed | Install dev dependencies (`pip install -r requirements-dev.txt`). |
