"""Immutable owner ledger, independent research settings and atomic collection claims."""
from datetime import datetime, timezone
import httpx
from quant_engine.dashboard.store import Conflict
from quant_engine.terminal.store import TerminalStore
from quant_engine.gex.provider import AlpacaIndicative, timestamp
from quant_engine.gex.model import estimate, digest, usable


class GexService:
    def __init__(self, database, config=None, client=None, clock=None):
        self.store = TerminalStore(database)
        self.provider = AlpacaIndicative(config or {}, client)
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def settings(self, who):
        rows = self.store.list(*who, 'gex_settings', limit=1)
        return rows[0]['payload'] if rows else dict(version=0, enabled=False)

    def configure(self, who, version, enabled, reason):
        if self.settings(who)['version'] != version:
            raise Conflict()
        payload = dict(version=version+1, enabled=enabled, reason=reason, actor=who[0], at=self.clock().isoformat())
        self.store.commit(*who, [dict(kind='gex_settings', id=str(version+1), payload=payload)])
        return payload

    def history(self, who, symbol, scope, limit=500, offset=0):
        rows = []
        while len(rows) < limit:
            page = self.store.list(*who, 'gex_snapshot', parent=symbol+':'+scope,
                limit=min(500,limit-len(rows)), offset=offset+len(rows))
            rows.extend(r['payload'] for r in page)
            if len(page)<500:
                break
        return rows

    def context(self, who, symbol, scope='0dte', at=None):
        if not self.settings(who)['enabled']:
            return dict(status='disabled', observational=True)
        at = at or self.clock()
        snapshots = self.history(who, symbol, scope)
        candidates = [s for s in snapshots if timestamp(s['available_at']) <= at]
        if not candidates:
            return dict(status='unavailable', observational=True)
        latest = max(candidates, key=lambda s: timestamp(s['available_at']))
        return dict(status='available' if usable(latest, at) else ('stale' if latest['status']=='available' else latest['status']), snapshot_id=latest['id'], observational=True, snapshot=latest)

    def collect(self, who, symbol, scope):
        settings = self.settings(who)
        if not settings['enabled']:
            raise ValueError('Enable observational GEX research first')
        now = self.clock()
        key = digest([symbol, scope, int(now.timestamp())//300])
        old = self.store.get(*who, 'gex_snapshot', key)
        if old:
            return old['payload']
        try:
            self.store.commit(*who, [dict(kind='gex_claim', id=key, payload=dict(at=now.isoformat(), settings_version=settings['version']))])
        except Conflict:
            old = self.store.get(*who, 'gex_snapshot', key)
            return old['payload'] if old else dict(id=key, status='pending', message='Collection already claimed; interrupted claims expire next five-minute window')
        try:
            raw = self.provider.fetch(symbol, scope, now)
            payload = estimate(raw, symbol, scope, self.clock())
            # Chunk immutable inputs to retain reproducibility within existing row limits.
            inputs = payload.pop('inputs')
            payload['contract_inputs_hash'] = digest(inputs)
            payload['open_interest_dates'] = sorted({r['open_interest_date'] for r in inputs})
            payload['quote_times'] = {'oldest': min((r['quote_at'] for r in inputs), default=None), 'newest': max((r['quote_at'] for r in inputs), default=None)}
            chunks = [dict(kind='gex_inputs', id=key+':'+str(i//200), parent=key,
                payload={'contracts':inputs[i:i+200]}) for i in range(0,len(inputs),200)]
            for i in range(0,len(chunks),10):
                self.store.commit(*who, chunks[i:i+10])
            payload['input_parts'] = [c['id'] for c in chunks]
        except (ValueError, KeyError, TypeError, AttributeError, httpx.HTTPError):
            payload = dict(status='unavailable', symbol=symbol, scope=scope, available_at=self.clock().isoformat(), message='Provider unavailable or invalid; check free-feed access and contract coverage')
        payload.update(id=key, settings_version=settings['version'], retrieved_started_at=now.isoformat(), execution_active=False)
        payload['content_hash'] = digest(payload)
        self.store.commit(*who, [dict(kind='gex_snapshot', id=key, parent=symbol+':'+scope, payload=payload)])
        return payload
