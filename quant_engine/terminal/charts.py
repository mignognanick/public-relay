"""Point-in-time chart projections. No order routing or synthetic fallback."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
from quant_engine.backtesting.data import Bar, timestamp, number
from quant_engine.brokers.readonly import GetOnlyClient


def iso(dt):
    return dt.isoformat()


def epoch(dt):
    return int(dt.timestamp())


def live_bars(symbol, config, client=None):
    key, secret = config.get("ALPACA_PAPER_KEY_ID"), config.get(
        "ALPACA_PAPER_SECRET_KEY"
    )
    if not key or not secret:
        return [], "Market data provider not connected"
    owned = client is None
    client = client or httpx.Client(timeout=10, follow_redirects=False)
    now = datetime.now(timezone.utc)
    try:
        response = GetOnlyClient(client, "https://data.alpaca.markets").get(
            "/v2/stocks/bars",
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
            params={
                "symbols": symbol,
                "timeframe": "5Min",
                "start": iso(now - timedelta(days=7)),
                "end": iso(now),
                "feed": "iex",
                "adjustment": "raw",
                "sort": "asc",
                "limit": 10000,
            },
        )
        if response.status_code != 200:
            return [], "Market data unavailable; check existing IEX access"
        payload = response.json()
        if payload.get("next_page_token"):
            return [], "Data window exceeds chart limit; no partial history shown"
        bars = []
        for row in (payload.get("bars") or {}).get(symbol, []):
            dt = timestamp(row["t"])
            if dt + timedelta(minutes=5) > now:
                continue
            o, h, l, c = [number(row[k]) for k in ("o", "h", "l", "c")]
            if h < max(o, l, c) or l > min(o, h, c):
                raise ValueError("Invalid OHLC")
            bars.append(
                Bar(
                    dt,
                    o,
                    h,
                    l,
                    c,
                    number(row["v"], False),
                    dt.replace(hour=16, minute=0),
                )
            )
        bars.sort(key=lambda b: b.start)
        if len({b.start for b in bars}) != len(bars):
            raise ValueError("Duplicate bars")
        return (
            bars,
            "Alpaca IEX raw five-minute completed bars; venue-limited, may be delayed",
        )
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return [], "Market data unavailable or invalid"
    finally:
        if owned:
            client.close()


def projection(bars, cutoff, events=(), opening_minutes=15, ema_period=20):
    # Closed-bar timestamp gates every OHLC and derived value, not merely the UI slider.
    visible = [b for b in bars if b.start + timedelta(minutes=5) <= cutoff]
    candles = []
    volume = []
    overlays = {
        k: []
        for k in (
            "vwap",
            "ema",
            "opening_high",
            "opening_low",
            "previous_high",
            "previous_low",
            "premarket_high",
            "premarket_low",
        )
    }
    sessions = {}
    for b in visible:
        sessions.setdefault(b.day, []).append(b)
    previous = None
    for day, session in sessions.items():
        regular = [
            b
            for b in session
            if (b.start.hour, b.start.minute) >= (9, 30) and b.start.hour < 16
        ]
        prem = [
            b
            for b in session
            if b.start.hour >= 4 and (b.start.hour, b.start.minute) < (9, 30)
        ]
        numerator = denominator = Decimal(0)
        ema = None
        alpha = Decimal(2) / (ema_period + 1)
        opening = []
        for b in session:
            t = epoch(b.start + timedelta(minutes=5))
            candles.append(
                {
                    "time": t,
                    "open": str(b.o),
                    "high": str(b.h),
                    "low": str(b.l),
                    "close": str(b.c),
                }
            )
            volume.append(
                {
                    "time": t,
                    "value": str(b.volume),
                    "color": "#32b8a0" if b.c >= b.o else "#ef7180",
                }
            )
            if b not in regular:
                continue
            numerator += (b.h + b.l + b.c) / 3 * b.volume
            denominator += b.volume
            ema = b.c if ema is None else alpha * b.c + (1 - alpha) * ema
            overlays["ema"].append({"time": t, "value": str(ema)})
            if denominator:
                overlays["vwap"].append(
                    {"time": t, "value": str(numerator / denominator)}
                )
            since = (b.start.hour * 60 + b.start.minute) - (9 * 60 + 30)
            if since < opening_minutes:
                opening.append(b)
            if since + 5 >= opening_minutes and len(opening) == opening_minutes // 5:
                for key, value in [
                    ("opening_high", max(x.h for x in opening)),
                    ("opening_low", min(x.l for x in opening)),
                ]:
                    overlays[key].append({"time": t, "value": str(value)})
            if previous:
                for key, value in [
                    ("previous_high", max(x.h for x in previous)),
                    ("previous_low", min(x.l for x in previous)),
                ]:
                    overlays[key].append({"time": t, "value": str(value)})
            if prem:
                for key, value in [
                    ("premarket_high", max(x.h for x in prem)),
                    ("premarket_low", min(x.l for x in prem)),
                ]:
                    overlays[key].append({"time": t, "value": str(value)})
        if regular:
            previous = regular
    shown = []
    for event in events:
        if (
            timestamp(event["available_at"]) > cutoff
            or timestamp(event["timestamp"]) > cutoff
        ):
            continue
        e = dict(event)
        e["trendlines"] = {
            name: [
                p
                for p in points
                if timestamp(p["available_at"]) <= cutoff
                and timestamp(p["time"]) <= cutoff
            ]
            for name, points in e.get("trendlines", {}).items()
        }
        shown.append(e)
    return {
        "candles": candles,
        "volume": volume,
        "overlays": overlays,
        "events": sorted(shown, key=lambda e: e["timestamp"]),
        "as_of": iso(cutoff),
        "bar_time_basis": "bar close; intrabar data is withheld until bar completion",
        "unavailable_overlays": [k for k, v in overlays.items() if not v]
        + ([] if any(any(k.startswith("gamma_node_") for k in e.get("levels", {})) for e in shown) else ["gamma_exposure"])
        + ([] if any("gamma_flip" in e.get("levels", {}) for e in shown) else ["gamma_flip"]),
        "last_bar_at": (
            iso(visible[-1].start + timedelta(minutes=5)) if visible else None
        ),
    }


def research_events(report, trial):
    events = []
    for part in ("development", "holdout"):
        for trade in report[part]["trades"]:
            base = {
                "source": "research_engine",
                "strategy_id": trial["request"]["strategy_id"],
                "strategy_version": trial["strategy_version"],
                "configuration_version": trial["configuration_version"],
                "market_regime": "not_classified",
                "data_kind": "simulated",
                "indicators": {},
                "trendlines": {},
                "broker_result": {},
                "risk_decision": "approved",
            }
            entry = timestamp(trade["entry_time"])
            signal = timestamp(trade["signal_time"])
            events.append(
                {
                    **base,
                    "id": part + trade["id"] + "signal",
                    "kind": "entry_signal",
                    "timestamp": iso(signal),
                    "available_at": iso(signal),
                    "data_as_of": iso(signal),
                    "reasoning": "Completed-bar "
                    + report["template"]
                    + " signal; next-open simulated entry.",
                }
            )
            events.append(
                {
                    **base,
                    "id": part + trade["id"] + "entry",
                    "kind": "simulated_entry",
                    "timestamp": iso(entry),
                    "available_at": iso(entry),
                    "data_as_of": iso(signal),
                    "price": trade["entry"],
                    "levels": {"stop": trade["stop"], "target": trade["target"]},
                    "reasoning": "Risk approved "
                    + str(trade["qty"])
                    + " simulated shares.",
                }
            )
            exit = timestamp(trade["exit_bar_start"])
            known = (
                exit
                if trade["reason"] in ("gap_stop", "session_flatten")
                else exit + timedelta(minutes=5)
            )
            events.append(
                {
                    **base,
                    "id": part + trade["id"] + "exit",
                    "kind": "simulated_exit",
                    "timestamp": iso(known),
                    "available_at": iso(known),
                    "data_as_of": iso(known),
                    "price": trade["exit_price"],
                    "levels": {},
                    "reasoning": trade["reason"],
                }
            )
    return events
