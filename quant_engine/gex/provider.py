"""Free indicative Alpaca adapter; bounded GETs, no paid-feed fallback."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo
import httpx
from quant_engine.brokers.readonly import GetOnlyClient

NY = ZoneInfo('America/New_York')


def decimal(value, positive=False):
    try:
        result = Decimal(str(value))
        if not result.is_finite() or result < 0 or result > Decimal('1e12') or result.as_tuple().exponent < -18 or (positive and result == 0):
            raise ValueError('Invalid numeric input')
        return result
    except InvalidOperation:
        raise ValueError('Invalid numeric input') from None


def timestamp(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('Timestamp requires timezone')
    return result


class AlpacaIndicative:
    def __init__(self, config, client=None):
        self.config, self.client = config, client

    def session_open(self, now):
        day = now.astimezone(NY).date()
        key, secret = self.config.get('ALPACA_PAPER_KEY_ID'), self.config.get('ALPACA_PAPER_SECRET_KEY')
        if not key or not secret:
            return False
        client = self.client or httpx.Client(timeout=15, follow_redirects=False)
        try:
            response = GetOnlyClient(client, 'https://paper-api.alpaca.markets').get('/v2/calendar',
                headers={'APCA-API-KEY-ID':key, 'APCA-API-SECRET-KEY':secret},
                params={'start':str(day), 'end':str(day)}, follow_redirects=False)
            response.raise_for_status()
            session = next((s for s in response.json() if s['date']==str(day)), None)
            if not session:
                return False
            opening = datetime.fromisoformat(str(day)+'T'+session['open']).replace(tzinfo=NY)
            closing = datetime.fromisoformat(str(day)+'T'+session['close']).replace(tzinfo=NY)
            return opening <= now < closing
        finally:
            if self.client is None:
                client.close()

    def fetch(self, symbol, scope, now):
        if symbol not in ('SPY', 'QQQ') or scope not in ('0dte', '0_30d'):
            raise ValueError('Unsupported symbol or expiry scope')
        key = self.config.get('ALPACA_PAPER_KEY_ID')
        secret = self.config.get('ALPACA_PAPER_SECRET_KEY')
        if not key or not secret:
            raise ValueError('Paper-account market data is not connected')
        client = self.client or httpx.Client(timeout=15, follow_redirects=False)
        headers = {'APCA-API-KEY-ID': key, 'APCA-API-SECRET-KEY': secret}
        def get(host, path, params):
            response = GetOnlyClient(client, host).get(path, headers=headers, params=params, follow_redirects=False)
            response.raise_for_status()
            return response.json()
        def pages(host, path, params, field):
            result, seen, tokens = {}, set(), set()
            for _ in range(20):
                payload = get(host, path, params)
                rows = payload[field]
                items = rows.items() if isinstance(rows, dict) else ((r['symbol'], r) for r in rows)
                for name, row in items:
                    if name in seen:
                        raise ValueError('Duplicate contract across provider pages')
                    seen.add(name)
                    result[name] = row
                token = payload.get('next_page_token')
                if not token:
                    return result, True
                if token in tokens:
                    raise ValueError('Repeated provider pagination token')
                tokens.add(token)
                params = {**params, 'page_token': token}
            return result, False
        try:
            day = now.astimezone(NY).date()
            end = day + timedelta(days=0 if scope == '0dte' else 30)
            calendar = get('https://paper-api.alpaca.markets', '/v2/calendar', {'start': str(day-timedelta(days=10)), 'end': str(day)})
            prior = [r['date'] for r in calendar if r['date'] < str(day)]
            session = next((r for r in calendar if r['date'] == str(day)), None)
            active = False
            if session:
                opening = datetime.fromisoformat(str(day)+'T'+session['open']).replace(tzinfo=NY)
                closing = datetime.fromisoformat(str(day)+'T'+session['close']).replace(tzinfo=NY)
                active = opening <= now < closing
            trade = get('https://data.alpaca.markets', f'/v2/stocks/{symbol}/trades/latest', {'feed': 'iex'})['trade']
            contracts, complete_c = pages('https://paper-api.alpaca.markets', '/v2/options/contracts', {'underlying_symbols': symbol, 'expiration_date_gte': str(day), 'expiration_date_lte': str(end), 'limit': 1000}, 'option_contracts')
            snapshots, complete_s = pages('https://data.alpaca.markets', f'/v1beta1/options/snapshots/{symbol}', {'feed': 'indicative', 'expiration_date_gte': str(day), 'expiration_date_lte': str(end), 'limit': 1000}, 'snapshots')
            return dict(contracts=contracts, snapshots=snapshots, spot=trade['p'], spot_at=trade['t'], complete=complete_c and complete_s, session_open=active, prior_session=max(prior) if prior else None, session_date=str(day))
        finally:
            if self.client is None:
                client.close()
