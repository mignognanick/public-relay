"""Bounded GET-only historical import. No account/order endpoints or subscriptions."""
from __future__ import annotations

import csv
import io
import time as time_mod
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Mapping, Sequence

import httpx

from quant_engine.backtesting.data import ET, HEADERS, MAX_BARS, dataset_payload, timestamp
from quant_engine.backtesting.models import MAX_RESEARCH_LOOKBACK_DAYS, parse_research_lookback_days
from quant_engine.backtesting.symbols import DEFAULT_ALPHA_UNIVERSE, validate_alpha_universe_symbol
from quant_engine.brokers.readonly import GetOnlyClient
from research.feature_store import FeatureStore, MarketBar

DEFAULT_ALPHA_LOOKBACK_DAYS = 365
ALPHA_CACHE_TTL_SECONDS = 900.0
ALPHA_CACHE_MAX_ENTRIES = 8
MIN_ALPHA_DAILY_SESSIONS = 60

_DAILY_CACHE: dict[tuple[tuple[str, ...], int, str], tuple[float, FeatureStore, tuple[str, ...]]] = {}


class DataUnavailable(ValueError):
    pass


def alpaca_paper_configured(config: Mapping[str, str] | None) -> bool:
    if not config:
        return False
    return bool(str(config.get("ALPACA_PAPER_KEY_ID", "")).strip() and str(config.get("ALPACA_PAPER_SECRET_KEY", "")).strip())


def clear_daily_cache() -> None:
    _DAILY_CACHE.clear()


def _parse_bar_decimal(raw: object, positive: bool = True) -> Decimal:
    try:
        val = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("Invalid numeric price or volume") from exc
    if not val.is_finite() or val < 0 or (positive and val == 0):
        raise ValueError("Out-of-range price or volume")
    return val


def import_alpaca(request, config, client=None, clock=None):
    today = (clock().astimezone(ET) if clock else datetime.now(ET)).date()
    if request.start is not None and request.end is not None:
        start_date, end_date = request.start, request.end
    else:
        lookback = min(
            parse_research_lookback_days(request.lookback_days),
            MAX_RESEARCH_LOOKBACK_DAYS,
        )
        end_date = today - timedelta(days=1)
        start_date = end_date - timedelta(days=lookback)
    if start_date >= end_date or end_date >= today or (end_date - start_date).days > MAX_RESEARCH_LOOKBACK_DAYS:
        raise ValueError('Choose 2–180 calendar days ending before today')
    key, secret = config.get('ALPACA_PAPER_KEY_ID'), config.get('ALPACA_PAPER_SECRET_KEY')
    if not key or not secret:
        raise DataUnavailable('Alpaca paper data access is not configured. Import a historical CSV instead.')
    headers = {'APCA-API-KEY-ID': key, 'APCA-API-SECRET-KEY': secret}
    owned = client is None
    http = client or httpx.Client(timeout=10, follow_redirects=False)
    market = GetOnlyClient(http, 'https://data.alpaca.markets')
    calendar_client = GetOnlyClient(http, 'https://paper-api.alpaca.markets')
    try:
        response = calendar_client.get('/v2/calendar', headers=headers, params={'start': str(start_date), 'end': str(end_date)})
        if response.status_code != 200:
            raise DataUnavailable('Historical calendar unavailable; no dataset imported.')
        calendar = response.json()
        sessions = {}
        for row in calendar:
            if row['open'] != '09:30' or row['close'] not in ('13:00', '16:00'):
                raise DataUnavailable('Unsupported session schedule')
            sessions[row['date']] = datetime.fromisoformat(row['date'] + 'T' + row['close']).replace(tzinfo=ET)
        bars, seen_tokens, next_token = [], set(), None
        start = datetime.combine(start_date, time(0), ET).isoformat()
        end = datetime.combine(end_date + timedelta(days=1), time(0), ET).isoformat()
        for _ in range(12):
            params = {
                'symbols': request.symbol,
                'timeframe': '5Min',
                'start': start,
                'end': end,
                'feed': 'iex',
                'adjustment': 'raw',
                'sort': 'asc',
                'limit': 10000,
            }
            if next_token:
                params['page_token'] = next_token
            response = market.get('/v2/stocks/bars', headers=headers, params=params)
            if response.status_code != 200:
                raise DataUnavailable('Historical IEX data unavailable or rate limited. Check existing data access or import CSV; no paid feed is requested.')
            payload = response.json()
            for row in (payload.get('bars') or {}).get(request.symbol, []):
                stamp = timestamp(row['t'])
                session_close = sessions.get(stamp.date().isoformat())
                if session_close and time(9, 30) <= stamp.time() < session_close.time():
                    bars.append([stamp.isoformat(), *[str(row[k]) for k in ('o', 'h', 'l', 'c', 'v')], session_close.isoformat()])
                    if len(bars) > MAX_BARS:
                        raise DataUnavailable('Too many bars; choose a shorter date range')
            next_token = payload.get('next_page_token')
            if not next_token:
                break
            if next_token in seen_tokens:
                raise DataUnavailable('Historical pagination repeated; import aborted')
            seen_tokens.add(next_token)
        else:
            raise DataUnavailable('Historical pagination limit reached; choose a shorter range')
        if set(sessions) != {r[0][:10] for r in bars}:
            raise DataUnavailable('Entire trading sessions are missing from the feed; import aborted')
        stream = io.StringIO()
        writer = csv.writer(stream, lineterminator='\n')
        writer.writerow(HEADERS)
        writer.writerows(bars)
        return dataset_payload(
            stream.getvalue(),
            request.symbol,
            'Alpaca historical IEX, raw prices; provider calendar. IEX volume is not consolidated market volume.',
            calendar_verified=True,
        )
    except (httpx.HTTPError, KeyError, TypeError):
        raise DataUnavailable('Historical data request failed; no dataset imported') from None
    finally:
        if owned:
            http.close()


def fetch_alpaca_daily_feature_store(
    config: Mapping[str, str] | None,
    *,
    symbols: Sequence[str] = DEFAULT_ALPHA_UNIVERSE,
    lookback_days: int = DEFAULT_ALPHA_LOOKBACK_DAYS,
    client: httpx.Client | None = None,
    now: datetime | None = None,
) -> tuple[FeatureStore, list[str]]:
    """Fetch bounded read-only daily IEX bars from Alpaca paper data for Alpha Center cycles.

    Strictly GET-only on https://data.alpaca.markets with feed='iex'. Never submits orders,
    never requests a paid feed, and excludes today's incomplete session to prevent lookahead.
    """
    if lookback_days < 90 or lookback_days > 730:
        raise ValueError("lookback_days must be between 90 and 730 calendar days")
    cleaned_symbols = tuple(dict.fromkeys(validate_alpha_universe_symbol(s) for s in symbols))
    if len(cleaned_symbols) < 2 or len(cleaned_symbols) > 12:
        raise ValueError("Provide between 2 and 12 valid US ticker symbols for multi-symbol Alpha Center runs")
    if not alpaca_paper_configured(config):
        raise DataUnavailable("Alpaca paper data access is not configured.")

    key = str(config["ALPACA_PAPER_KEY_ID"]).strip()  # type: ignore[index]
    secret = str(config["ALPACA_PAPER_SECRET_KEY"]).strip()  # type: ignore[index]
    ref_now = (now or datetime.now(ET)).astimezone(ET)
    end_day = ref_now.date() - timedelta(days=1)
    start_day = end_day - timedelta(days=lookback_days)
    cache_key = (cleaned_symbols, lookback_days, end_day.isoformat())

    if client is None:
        cached = _DAILY_CACHE.get(cache_key)
        if cached is not None and (time_mod.monotonic() - cached[0]) < ALPHA_CACHE_TTL_SECONDS:
            return cached[1], list(cached[2])

    headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
    owned = client is None
    http = client or httpx.Client(timeout=10, follow_redirects=False)
    market = GetOnlyClient(http, "https://data.alpaca.markets")
    grouped: dict[str, dict[str, MarketBar]] = {s: {} for s in cleaned_symbols}
    seen_tokens: set[str] = set()
    next_token: str | None = None

    try:
        for _ in range(8):
            params: dict[str, object] = {
                "symbols": ",".join(cleaned_symbols),
                "timeframe": "1Day",
                "start": start_day.isoformat(),
                "end": end_day.isoformat(),
                "feed": "iex",
                "adjustment": "split",
                "sort": "asc",
                "limit": 10000,
            }
            if next_token:
                params["page_token"] = next_token
            response = market.get("/v2/stocks/bars", headers=headers, params=params)
            if response.status_code != 200:
                raise DataUnavailable(
                    "Alpaca historical IEX daily data unavailable or rate limited; no paid feed is requested."
                )
            payload = response.json()
            bars_map = payload.get("bars") or {}
            for sym in cleaned_symbols:
                for row in bars_map.get(sym, []) or []:
                    bar_day = timestamp(row["t"]).date()
                    if bar_day > end_day:
                        continue
                    o = _parse_bar_decimal(row["o"])
                    h = _parse_bar_decimal(row["h"])
                    lo = _parse_bar_decimal(row["l"])
                    c = _parse_bar_decimal(row["c"])
                    v = _parse_bar_decimal(row["v"], positive=False)
                    if h < max(o, c, lo) or lo > min(o, c, h):
                        raise ValueError(f"Inconsistent OHLC bounds for {sym} on {bar_day.isoformat()}")
                    # Mark daily bar available at US regular-session close (21:00 UTC)
                    close_ts = datetime(bar_day.year, bar_day.month, bar_day.day, 21, 0, tzinfo=timezone.utc)
                    grouped[sym][bar_day.isoformat()] = MarketBar(
                        symbol=sym,
                        timestamp=close_ts,
                        open=o,
                        high=h,
                        low=lo,
                        close=c,
                        volume=v,
                    )
            next_token = payload.get("next_page_token")
            if not next_token:
                break
            if next_token in seen_tokens:
                raise DataUnavailable("Alpaca daily pagination repeated; import aborted.")
            seen_tokens.add(next_token)
        else:
            raise DataUnavailable("Alpaca daily pagination limit reached; choose a shorter lookback or fewer symbols.")

        warnings: list[str] = [
            "Alpaca IEX daily bars are venue-limited (IEX volume is not consolidated market volume) and include no news headlines (sentiment strategy stays flat)."
        ]
        usable: dict[str, list[MarketBar]] = {}
        dropped: list[str] = []
        for sym in cleaned_symbols:
            series = [grouped[sym][d] for d in sorted(grouped[sym])]
            if len(series) < MIN_ALPHA_DAILY_SESSIONS:
                dropped.append(sym)
            else:
                usable[sym] = series
        if dropped:
            warnings.append(
                f"Excluded sparse IEX symbols with fewer than {MIN_ALPHA_DAILY_SESSIONS} daily sessions: {', '.join(dropped)}."
            )
        if len(usable) < 2:
            raise DataUnavailable(
                f"Insufficient Alpaca IEX daily history: need at least 2 symbols with >= {MIN_ALPHA_DAILY_SESSIONS} sessions."
            )
        source_desc = (
            f"Alpaca historical IEX daily bars (split-adjusted, {lookback_days}d lookback, "
            f"{','.join(sorted(usable))}); venue-limited IEX volume."
        )
        store = FeatureStore.from_bars(usable, kind="historical", source=source_desc)
        if len(store.dates) < MIN_ALPHA_DAILY_SESSIONS:
            raise DataUnavailable(
                f"Aligned Alpaca IEX daily dataset has only {len(store.dates)} common sessions; "
                f"need at least {MIN_ALPHA_DAILY_SESSIONS} for dev/holdout validation."
            )
        if client is None:
            if len(_DAILY_CACHE) >= ALPHA_CACHE_MAX_ENTRIES:
                oldest_key = min(_DAILY_CACHE, key=lambda k: _DAILY_CACHE[k][0])
                _DAILY_CACHE.pop(oldest_key, None)
            _DAILY_CACHE[cache_key] = (time_mod.monotonic(), store, tuple(warnings))
        return store, warnings
    except DataUnavailable:
        raise
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        raise DataUnavailable("Alpaca historical IEX daily data request failed; no real dataset loaded.") from None
    finally:
        if owned:
            http.close()
