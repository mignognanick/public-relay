"""Minimal paper-only execution adapter; never imports the production relay."""
import hashlib
from urllib.parse import quote

import httpx

from quant_engine.brokers.readonly import PAPER_ALPACA_URL


class BrokerError(RuntimeError):
    pass


class PaperBroker:
    def __init__(self, key, secret, *, enabled=False, client=None):
        if not key or not secret:
            raise ValueError('Paper credentials must be configured privately')
        self.identity = hashlib.sha256((key + ':' + secret).encode()).hexdigest()
        self.enabled = enabled
        self.client = client or httpx.Client(timeout=10, follow_redirects=False)
        self.headers = {'APCA-API-KEY-ID': key, 'APCA-API-SECRET-KEY': secret}

    def request(self, method, path, *, params=None, body=None, missing=False):
        if not path.startswith('/v2/') or '..' in path or '?' in path:
            raise ValueError('Invalid paper API path')
        if method != 'GET' and not self.enabled:
            raise BrokerError('Paper writes are not explicitly enabled')
        try:
            response = self.client.request(method, PAPER_ALPACA_URL + path,
                headers=self.headers, params=params, json=body, follow_redirects=False)
            if missing and response.status_code == 404:
                return None
            if response.status_code == 204:
                return None
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError):
            # Never expose request headers, provider body, or credentials in logs.
            raise BrokerError('Paper broker request failed; reconcile before retrying writes') from None

    def account(self):
        return self.request('GET', '/v2/account')

    def positions(self):
        return self.request('GET', '/v2/positions')

    def orders(self):
        rows = self.request('GET', '/v2/orders', params={'status': 'open', 'limit': 500, 'nested': 'false'})
        if not isinstance(rows, list) or len(rows) >= 500:
            raise BrokerError('Open-order list is invalid or may be truncated')
        return rows

    def clock(self):
        return self.request('GET', '/v2/clock')

    def order(self, client_id):
        row = self.request('GET', '/v2/orders:by_client_order_id',
                           params={'client_order_id': client_id}, missing=True)
        if row:
            return self.request('GET', '/v2/orders/' + quote(row['id'], safe=''),
                                params={'nested': 'true'})
        return None

    def submit(self, body):
        return self.request('POST', '/v2/orders', body=body)

    def cancel(self, order_id):
        return self.request('DELETE', '/v2/orders/' + quote(order_id, safe=''))
