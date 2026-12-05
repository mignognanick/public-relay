"""Owner-scoped control/audit ledger. Only the worker calls the existing relay."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from quant_engine.dashboard.store import Conflict
from quant_engine.terminal.store import TerminalStore
from quant_engine.relay.models import Configuration, Event


def digest(value):
    return sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def effective(config, symbol, observation, now):
    instrument = next((i for i in config.instruments if i.symbol==symbol), None)
    if instrument is None:
        return {'status':'blocked','reason':'Instrument is not approved'}
    if not observation:
        return {'status':'blocked','reason':'Regime missing'}
    try:
        event=Event.model_validate(observation)
    except ValueError:
        return {'status':'blocked','reason':'Regime invalid'}
    age=(now-event.timestamp).total_seconds()
    if event.kind!='regime' or event.symbol!=symbol or event.indicator_version!=instrument.indicator_version or event.timeframe!=instrument.timeframe or not 0<=age<=instrument.max_age_seconds:
        return {'status':'blocked','reason':'Regime stale, future-dated or incompatible'}
    manual=bool(instrument.override and instrument.override_until>now)
    return dict(status='available', regime=instrument.override if manual else event.regime,
        high_volatility=event.high_volatility, source='manual' if manual else 'automatic',
        timestamp=event.timestamp.isoformat(), event_id=event.event_id,
        override_until=instrument.override_until.isoformat() if manual else None)


def eligibility(config, event, observation, now):
    if event.intent=='exit':
        return {'allowed':True,'reason':'Protective exit bypasses entry filters; held-position verification required'}
    if not 0<=(now-event.timestamp).total_seconds()<=120:
        return {'allowed':False,'reason':'Signal stale or future-dated'}
    strategy=next((s for s in config.strategies if s.id==event.strategy_id),None)
    if config.paused:
        return {'allowed':False,'reason':'New entries globally paused'}
    if not strategy or not strategy.enabled:
        return {'allowed':False,'reason':'Strategy unknown or paused'}
    if event.symbol not in strategy.instruments or event.direction not in strategy.directions:
        return {'allowed':False,'reason':'Instrument or direction not permitted'}
    regime=effective(config,event.symbol,observation,now)
    if regime['status']!='available':
        return {'allowed':False,'reason':regime['reason']}
    if regime['regime'] not in strategy.regimes:
        return {'allowed':False,'reason':'Regime incompatible with strategy'}
    if regime['high_volatility'] and not strategy.allow_high_volatility:
        return {'allowed':False,'reason':'High volatility is restricted'}
    return dict(allowed=True,reason='Regime eligible; independent risk and broker checks still required',regime=regime)


class Control:
    def __init__(self, database, clock=None):
        self.store=TerminalStore(database)
        self.clock=clock or (lambda:datetime.now(timezone.utc))

    def configuration(self, who):
        rows=self.store.list(*who,'core_config',limit=1)
        return rows[0]['payload'] if rows else dict(version=0,configuration=Configuration().model_dump(mode='json'))

    def save(self, who, change):
        current=self.configuration(who)
        if current['version']!=change.version:
            raise Conflict()
        now=self.clock()
        previous={i['symbol']:i for i in current['configuration']['instruments']}
        for instrument in change.configuration.instruments:
            old=previous.get(instrument.symbol,{})
            unchanged=(old.get('override')==instrument.override and old.get('override_until')==instrument.model_dump(mode='json')['override_until'])
            if instrument.override_until and not unchanged and not now<instrument.override_until<=now+timedelta(hours=8):
                raise ValueError('Manual overrides must expire within eight hours')
        payload=dict(version=change.version+1,configuration=change.configuration.model_dump(mode='json'),
            actor=who[0],reason=change.reason,at=now.isoformat())
        self.store.commit(*who,[dict(kind='core_config',id=str(payload['version']),payload=payload)])
        return payload

    def regime(self, who, symbol):
        rows=self.store.list(*who,'core_regime',parent=symbol,limit=500)
        if not rows:
            return None
        return max((r['payload']['event'] for r in rows),key=lambda e:e['timestamp'])

    def assess(self, who, event):
        settings=self.configuration(who)
        result=eligibility(Configuration.model_validate(settings['configuration']),event,
            self.regime(who,event.symbol) if event.intent!='exit' else None,self.clock())
        return {**result,'configuration_version':settings['version']}

    def ingest(self, who, event):
        payload=event.model_dump(mode='json')
        id=digest(event.event_id)
        old=self.store.get(*who,'core_event',id)
        if old:
            if old['payload']['event']!=payload:
                raise Conflict()
            return {**old['payload'],'duplicate':True}
        settings=self.configuration(who)
        config=Configuration.model_validate(settings['configuration'])
        now=self.clock()
        if event.kind=='regime':
            evaluated=effective(config,event.symbol,payload,now)
            allowed=evaluated['status']=='available'
            previous=self.regime(who,event.symbol)
            if previous and event.timestamp<=Event.model_validate(previous).timestamp:
                allowed=False
                evaluated={'reason':'Out-of-order regime event'}
            decision={'allowed':allowed,'reason':'Regime updated' if allowed else evaluated['reason']}
        else:
            decision=self.assess(who,event)
        record=dict(event=payload,received_at=now.isoformat(),configuration_version=settings['version'],
            status=('accepted' if event.kind=='regime' else 'queued') if decision['allowed'] else 'rejected',reason=decision['reason'])
        rows=[dict(kind='core_event',id=id,parent=event.symbol,payload=record)]
        if decision['allowed']:
            kind='core_regime' if event.kind=='regime' else 'core_signal'
            rows.append(dict(kind=kind,id=id,parent=event.symbol,payload=record))
        try:
            self.store.commit(*who,rows)
        except Conflict:
            old=self.store.get(*who,'core_event',id)
            if not old or old['payload']['event']!=payload:
                raise
            return {**old['payload'],'duplicate':True}
        return record

    def pending(self, who):
        if not self.store.local:
            return self.store.db.request('POST','/rest/v1/rpc/qe_core_pending',who[1],json={}).json()
        with self.store.db.connect() as db:
            rows=db.execute("SELECT s.id,s.payload FROM qe_terminal_records s WHERE s.owner=? AND s.kind='core_signal' AND NOT EXISTS (SELECT 1 FROM qe_terminal_records r WHERE r.owner=s.owner AND r.kind='core_result' AND r.id=s.id) ORDER BY CASE json_extract(s.payload,'$.event.intent') WHEN 'exit' THEN 0 ELSE 1 END,s.created_at LIMIT 100",(who[0],)).fetchall()
        return [dict(id=r[0],payload=json.loads(r[1])) for r in rows]

    def result(self, who, id, payload):
        existing=self.store.get(*who,'core_result',id)
        if existing:
            return existing['payload']
        self.store.commit(*who,[dict(kind='core_result',id=id,payload=payload)])
        return payload
