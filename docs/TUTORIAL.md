# Hands-on tutorial: Clone to a working local relay

This walkthrough takes about 10–15 minutes. By the end you will have:

1. Installed `public-relay` and passed all 311 automated tests.
2. Started the real FastAPI relay locally in safe `PREFLIGHT` mode and verified `/health`, authentication, validation, and fail-closed behavior with `curl`.
3. Executed a full 0DTE `SPY` open -> duplicate -> flatten cycle locally using the repo's in-process fakes (no broker or database accounts needed).
4. Tested the standalone risk engine CLI (`quant_engine.risk.cli`).
5. Reviewed the exact steps to connect real Supabase, Public.com, Alpaca Paper, Vercel, and TradingView accounts.

> **Verification note:** Steps 1–6 below were executed directly in a Linux VM with Python 3.12.3; expected outputs match what was actually observed. Step 7 requires real third-party accounts and secrets (Supabase, Public.com, Alpaca Paper, Vercel, TradingView) and was **not** executed against live services.

## Prerequisites

- Python 3.12+ (`python3`)
- `git` and `curl`
- No external brokerage or Supabase accounts are required for Steps 1–6.

---

## Step 1: Clone and install dependencies

```bash
git clone https://github.com/mignognanick/public-relay.git
cd public-relay
```

Create a virtual environment and install runtime and dev dependencies (`requirements.txt` contains only `fastapi` and `httpx` because Vercel provides the ASGI runtime; `requirements-dev.txt` adds `pytest` and `uvicorn` for local development and tests):

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
```

> **Debian/Ubuntu note:** If `python3 -m venv .venv` prints `ensurepip is not available`, install `python3.12-venv` first (`sudo apt install python3.12-venv`) or install into your user site packages.

Verify your Python version:

```bash
python3 --version
```

Expected output (3.12+):

```text
Python 3.12.3
```

---

## Step 2: Run the test suite

All three test suites (`tests/`, `research/tests/`, and `quant_engine/tests/`) run completely offline against in-memory fakes and never call a real broker or database:

```bash
python3 -m pytest -q tests research/tests quant_engine/tests
```

Expected output:

```text
........................................................................ [ 23%]
........................................................................ [ 46%]
........................................................................ [ 69%]
........................................................................ [ 92%]
.......................                                                  [100%]
311 passed, 2 warnings in 3.01s
```

(The two warnings are harmless third-party deprecation notices from `starlette.testclient` / `opentelemetry`.)

---

## Step 3: Start the relay locally in `PREFLIGHT` mode

`MODE` defaults to `PREFLIGHT`, which never places an order. Start the FastAPI server (`app:app`) with a local passphrase and market-hours enforcement turned off so you can test at any time of day:

```bash
WEBHOOK_PASSPHRASE=local-dev-passphrase \
MODE=PREFLIGHT \
ALLOWLIST=SPY,QQQ \
ENFORCE_MARKET_HOURS=false \
python3 -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Leave this terminal running and open a second terminal for Step 4.

On startup, stdout logs a structured JSON `startup` event showing the effective mode, allowlist, and non-secret settings (secrets are redacted). It also logs `store_unconfigured` because `SUPABASE_URL` and `SUPABASE_SERVICE_KEY` are not set yet.

---

## Step 4: Verify the HTTP endpoints with `curl`

### 4a. Check `/health`

```bash
curl -s http://127.0.0.1:8000/health | python3 -m json.tool
```

Expected output (abbreviated `strategies` block shown in full):

```json
{
    "ok": true,
    "mode": "PREFLIGHT",
    "store_configured": false,
    "public_configured": false,
    "webhook_configured": true,
    "alpaca_configured": false,
    "settings": {
        "delta_band_min": "0.50",
        "delta_band_max": "0.60",
        "itm_points": "5",
        "expiry_days": 0,
        "open_limit_fallback": "ask",
        "close_limit_fallback": "bid",
        "max_qty": 1,
        "max_premium": "5.00",
        "max_orders_per_day": 3,
        "max_daily_opens": "1500",
        "tp_percent": "20",
        "tp_fraction": "0.50",
        "tp_single": false,
        "stop_loss_percent": null,
        "exits_count_toward_order_cap": false,
        "max_exit_orders_per_day": 6,
        "enforce_hours": false,
        "alpaca_configured": false,
        "strategies": {
            "FlowVWAP": {
                "delta_band_min": "0.50",
                "delta_band_max": "0.60",
                "itm_points": "0.50",
                "otm_points": "0",
                "max_premium": null,
                "max_qty": 5,
                "order_qty": 5,
                "flow_rules": true,
                "tp_percent": "20",
                "tp_single": false,
                "take_profit": true,
                "stop_loss_percent": null
            },
            "PremarketES": {
                "delta_band_min": "0.35",
                "delta_band_max": "0.40",
                "itm_points": "0",
                "otm_points": "5",
                "max_premium": "5.00",
                "max_qty": 5,
                "order_qty": 5,
                "flow_rules": false,
                "tp_percent": "20",
                "tp_single": false,
                "take_profit": false,
                "stop_loss_percent": null
            },
            "PremarketES_MU": {
                "delta_band_min": "0.125",
                "delta_band_max": "0.15",
                "itm_points": "0",
                "otm_points": "70",
                "max_premium": "5.00",
                "max_qty": 5,
                "order_qty": 5,
                "flow_rules": false,
                "tp_percent": "20",
                "tp_single": false,
                "take_profit": false,
                "stop_loss_percent": null
            },
            "QQQ_EMA_VWAP": {
                "delta_band_min": "0.60",
                "delta_band_max": "0.75",
                "itm_points": "5",
                "otm_points": "0",
                "max_premium": "5.00",
                "max_qty": 1,
                "order_qty": null,
                "flow_rules": false,
                "tp_percent": "50",
                "tp_single": true,
                "take_profit": true,
                "stop_loss_percent": null
            }
        },
        "daily_caps": "shared",
        "live_strategies": [
            "PremarketES"
        ],
        "live_qty": 1,
        "live_max_orders_per_day": 1,
        "live_max_premium": "2.50",
        "live_max_daily_opens": "250.00",
        "live_account_configured": false,
        "webhook_async": false
    }
}
```

### 4b. Verify authentication, validation, and fail-closed safety

Wrong passphrase (`401`):

```bash
curl -s -w "\nHTTP %{http_code}\n" -X POST http://127.0.0.1:8000/webhook \
  -H "Content-Type: application/json" \
  -d '{"passphrase":"wrong","symbol":"SPY","side":"BUY","alert_id":"demo-1"}'
```

Expected output:

```text
{"ok":false,"error":"unauthorized"}
HTTP 401
```

Missing `alert_id` (`422`):

```bash
curl -s -w "\nHTTP %{http_code}\n" -X POST http://127.0.0.1:8000/webhook \
  -H "Content-Type: application/json" \
  -d '{"passphrase":"local-dev-passphrase","symbol":"SPY","side":"BUY"}'
```

Expected output:

```text
{"ok":false,"error":"alert_id required"}
HTTP 422
```

Valid alert while Supabase is unconfigured (`503` fail-closed):

```bash
curl -s -w "\nHTTP %{http_code}\n" -X POST http://127.0.0.1:8000/webhook \
  -H "Content-Type: application/json" \
  -d '{"passphrase":"local-dev-passphrase","symbol":"SPY","side":"BUY","qty":1,"underlying_price":"580.00","market_position":"long","prev_market_position":"flat","strategy":"PremarketES","alert_id":"demo-open-1"}'
```

Expected output:

```text
{"ok":false,"alert_id":"demo-open-1","stage":"reserve","error":"state store unavailable: StoreError"}
HTTP 503
```

Read-only `/preflight` with an OCC symbol while `PUBLIC_SECRET` is unset (`502`):

```bash
curl -s -w "\nHTTP %{http_code}\n" -X POST http://127.0.0.1:8000/preflight \
  -H "Content-Type: application/json" \
  -d '{"passphrase":"local-dev-passphrase","symbol":"SPY261209C00580000","side":"BUY","open_close":"OPEN","limit_price":"1.50","qty":1}'
```

Expected output:

```text
{"ok":false,"error":"upstream error: RuntimeError","order_placed":false}
HTTP 502
```

Cron endpoint without `CRON_SECRET` (`401`):

```bash
curl -s -w "\nHTTP %{http_code}\n" http://127.0.0.1:8000/keepalive
```

Expected output:

```text
{"ok":false,"error":"unauthorized"}
HTTP 401
```

You can stop the `uvicorn` process (`Ctrl+C`) once Step 4 is complete.

---

## Step 5: Run a complete 0DTE open, duplicate, and flatten cycle locally

To see the full contract-selection, idempotency, and flatten workflow without creating Supabase or Public.com accounts, run the relay in-process against the fake Public.com and Supabase transports in `tests/`:

```bash
python3 - <<'PY'
import json
import logging
import sys

sys.path.insert(0, "tests")
import test_index as ti
import test_premarketes as tp

logging.getLogger("relay").setLevel(logging.CRITICAL)

client, _fake = ti.make(
    None,
    mode="PREFLIGHT",
    public=tp.es_public(quotes={tp.ES_CALL: ti.option_quote(tp.ES_CALL, "1.10", "1.30")}),
)

opened = client.post("/webhook", json=tp.es_alert(alert_id="demo-open-1"))
print("1) OPEN:", opened.status_code)
print(json.dumps({
    "ok": opened.json()["ok"],
    "mode": opened.json()["mode"],
    "order_placed": opened.json()["order_placed"],
    "chosen_symbol": opened.json()["selection"]["chosen_symbol"],
    "delta": opened.json()["selection"]["delta"],
    "order": opened.json()["order"],
}, indent=2))

dup = client.post("/webhook", json=tp.es_alert(alert_id="demo-open-1"))
print("2) DUPLICATE:", dup.status_code, json.dumps(dup.json()))

closed = client.post("/webhook", json=tp.es_alert(
    alert_id="demo-close-1",
    side="SELL",
    market_position="flat",
    prev_market_position="long",
))
print("3) CLOSE:", closed.status_code)
print(json.dumps({
    "ok": closed.json()["ok"],
    "mode": closed.json()["mode"],
    "order_placed": closed.json()["order_placed"],
    "contracts_closed": closed.json()["contracts_closed"],
    "order": closed.json()["order"],
}, indent=2))
PY
```

Expected output:

```text
1) OPEN: 200
{
  "ok": true,
  "mode": "PREFLIGHT",
  "order_placed": false,
  "chosen_symbol": "SPY261019C00581000",
  "delta": "0.36",
  "order": {
    "instrument": {
      "symbol": "SPY261019C00581000",
      "type": "OPTION"
    },
    "orderSide": "BUY",
    "orderType": "LIMIT",
    "expiration": {
      "timeInForce": "DAY"
    },
    "quantity": "5",
    "limitPrice": "0.90",
    "openCloseIndicator": "OPEN"
  }
}
2) DUPLICATE: 200 {"ok": true, "duplicate": true, "alert_id": "demo-open-1"}
3) CLOSE: 200
{
  "ok": true,
  "mode": "PREFLIGHT",
  "order_placed": false,
  "contracts_closed": 5,
  "order": {
    "instrument": {
      "symbol": "SPY261019C00581000",
      "type": "OPTION"
    },
    "orderSide": "SELL",
    "orderType": "LIMIT",
    "expiration": {
      "timeInForce": "DAY"
    },
    "quantity": "5",
    "limitPrice": "1.20",
    "openCloseIndicator": "CLOSE"
  }
}
```

What happened:

1. **Open:** `PremarketES` selected the 0DTE `SPY` 581 call (`delta 0.36`, inside its `0.35–0.40` OTM band), sized it to 5 contracts (`order_qty`), priced the limit at the bid/ask mid (`0.90`), preflighted it against Public.com, and stored the open position under `(SPY, PremarketES, PREFLIGHT)`.
2. **Duplicate:** Replaying `demo-open-1` returned `200 {"ok": true, "duplicate": true, ...}` without calling Public.com again.
3. **Close:** Sending `market_position: "flat"` looked up the stored `SPY261019C00581000` position, fetched its quote (`1.10 / 1.30`), and preflighted a `SELL` `CLOSE` for all 5 open contracts at the mid (`1.20`).

---

## Step 6 (Optional): Try the standalone risk engine CLI

`quant_engine/risk/` is not wired into `api/index.py` yet, but its file-backed CLI works locally right now:

```bash
python3 -m quant_engine.risk.cli --state /tmp/tutorial_risk_state.json status
python3 -m quant_engine.risk.cli --state /tmp/tutorial_risk_state.json engage --reason "tutorial test" --actor dev
python3 -m quant_engine.risk.cli --state /tmp/tutorial_risk_state.json disengage --reason "test complete" --actor dev
rm -f /tmp/tutorial_risk_state.json /tmp/tutorial_risk_state.json.lock
```

Expected output (timestamps will reflect your clock):

```json
{
  "ok": true,
  "entries_allowed": true,
  "kill_switch": {
    "engaged": false,
    "reason": null,
    "actor": null,
    "changed_at": null
  },
  "day_locked": false,
  "week_locked": false,
  "open_risk": "0.00",
  "gross_exposure": "0.00",
  "positions": {},
  "config": {
    "max_trade_risk_pct": "0.25",
    "daily_loss_limit_pct": "0.75",
    "weekly_loss_limit_pct": "2.00",
    "max_open_risk_pct": "0.50",
    "max_gross_exposure_pct": "100",
    "max_snapshot_age_seconds": 120,
    "kill_switch_on_weekly_breach": true,
    "timezone": "America/New_York"
  }
}
```

Followed by the `engage` (`"engaged": true`) and `disengage` (`"engaged": false`) state records. See [docs/RISK_ENGINE.md](RISK_ENGINE.md) for the full Python API.

---

## Step 7: Connect real third-party services and deploy

> **Not run in the verification VM:** The substeps below require real third-party accounts and API credentials (Supabase, Public.com, Alpaca Paper, Vercel, and TradingView). Do not commit real credentials or `.env` files.

### 7a. Set up Supabase

1. Create a Supabase project and open the SQL Editor.
2. Run every migration in `supabase/migrations/` **strictly in order**:
   1. `0001_relay_state.sql`
   2. `0002_positions_and_picks.sql`
   3. `0003_take_profit_and_exit_caps.sql`
   4. `0004_flatten_and_stop.sql`
   5. `0005_paper_orders.sql`
   6. `0006_flowvwap_levels.sql`
   7. `0007_relay_jobs.sql` (required before setting `WEBHOOK_ASYNC=true`)
3. Copy your Project URL (`SUPABASE_URL`) and Service Role key (`SUPABASE_SERVICE_KEY`) from **Project Settings -> API**.

### 7b. Test real `PREFLIGHT` against Public.com

1. Generate an API secret in Public.com (**Settings -> API**).
2. Copy `.env.example` to `.env`, fill in `PUBLIC_SECRET`, `WEBHOOK_PASSPHRASE`, `CRON_SECRET`, `SUPABASE_URL`, and `SUPABASE_SERVICE_KEY`, and keep `MODE=PREFLIGHT`.
3. Export your `.env` values and start `uvicorn app:app --host 127.0.0.1 --port 8000`.
4. Verify `GET /health` now shows `"store_configured": true` and `"public_configured": true`.
5. Send a read-only preflight check (ignores market hours, writes no DB rows, places no order):

```bash
curl -s -X POST http://127.0.0.1:8000/preflight \
  -H "Content-Type: application/json" \
  -d '{
    "passphrase": "REPLACE_WITH_WEBHOOK_PASSPHRASE",
    "symbol": "SPY",
    "side": "BUY",
    "qty": 1,
    "market_position": "long",
    "prev_market_position": "flat",
    "strategy": "PremarketES"
  }' | python3 -m json.tool
```

Expected shape: `200 OK` with `"order_placed": false`, `"passed": true`, `"contract"` (selected OCC symbol), `"premium"`, `"delta"`, and `"selection"`.

### 7c. Rehearse real fills with Alpaca Paper (`MODE=PAPER`)

1. Create an Alpaca account and generate **Paper** API keys (never live keys).
2. Set `ALPACA_KEY_ID`, `ALPACA_SECRET_KEY`, `ALPACA_BASE_URL=https://paper-api.alpaca.markets`, and `MODE=PAPER` (leave `LIVE_CONFIRM` blank).
3. Restart the server and check `GET /health`: it will include `"mode": "PAPER"`, `"alpaca_configured": true`, and an `"alpaca": {"ok": true, "status": "ACTIVE", "equity": "..."}` block.

### 7d. Deploy to Vercel and wire TradingView

1. Connect the repository to a Vercel project (`vercel.json` configures the `fastapi` framework preset in region `iad1` and a weekday `/keepalive` cron at `0 13 * * 1-5` UTC).
2. Add your environment variables in Vercel Project Settings (**Environment Variables**), starting with `MODE=PREFLIGHT` or `MODE=PAPER`.
3. Deploy and verify `GET https://<your-deployment>/health`.
4. In TradingView, create a strategy alert set to **Order fills only**, point the Webhook URL to `https://<your-deployment>/webhook`, and paste one template from `sample_alert.json` with your `WEBHOOK_PASSPHRASE` filled in.
5. If running `FlowVWAP`, configure an external scheduler (cron-job.org, GitHub Actions, etc.) to `POST /levels` around 09:15 ET and call `GET /flowvwap-monitor` every minute from 09:30 to 11:35 ET with `Authorization: Bearer $CRON_SECRET`.
