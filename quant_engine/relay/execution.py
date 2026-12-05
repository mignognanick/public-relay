"""Safety adapters around api.index.run_paper_alert, not another order engine.

One dedicated paper account, one pinned journal on a persistent host. The original
relay owns contract selection/order construction; this adapter owns its durable
risk reservation, deterministic submission intent and broker reconciliation.
"""
import asyncio
import json
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from fastapi.responses import JSONResponse
from api import index as legacy
from quant_engine.paper.journal import Journal
from quant_engine.relay.control import digest
from quant_engine.relay.models import Event, Configuration
from quant_engine.risk.config import RiskConfig
from quant_engine.risk.engine import RiskEngine
from quant_engine.risk.models import AccountSnapshot, EntryRequest
from quant_engine.risk.state import FileStateStore, StateUnavailable

TERMINAL={'filled','canceled','expired','rejected'}


def held_quantity(positions, symbol):
    value=Decimal(str(next((p['qty'] for p in positions if p['symbol']==symbol),'0')))
    if not value.is_finite() or value<0 or value!=value.to_integral_value():
        raise legacy.Reject('Invalid reconciled long-option quantity')
    return int(value)


class PaperSettings(legacy.Settings):
    def for_strategy(self, name):
        # Registered TradingView strategies use explicit core settings, not legacy name overrides.
        return self


class RelayJournal(Journal):
    def __init__(self,directory):
        super().__init__(directory)
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS relay_positions (id TEXT PRIMARY KEY, payload TEXT NOT NULL)')

    def rows(self):
        with self.connect() as db:
            return [json.loads(r[0]) for r in db.execute('SELECT payload FROM relay_positions')]

    def write_position(self,row):
        with self.connect() as db:
            db.execute('INSERT INTO relay_positions VALUES (?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',
                (row['underlying']+':'+row['strategy'],json.dumps(row,default=str)))

    def remove_position(self,row):
        with self.connect() as db:
            db.execute('DELETE FROM relay_positions WHERE id=?',(row['underlying']+':'+row['strategy'],))


class LocalRelayStore:
    """Implements the original relay store interface on the worker's durable journal."""
    configured=True
    def __init__(self,journal):
        self.journal=journal

    async def get_position(self,symbol,strategy,mode):
        return next((r for r in self.journal.rows() if r['underlying']==symbol and r['strategy']==strategy),None)

    async def list_open_positions(self,mode):
        return self.journal.rows()

    async def save_paper(self,row):
        old=await self.get_position(row['underlying'],row['strategy'],'PAPER') or {}
        self.journal.write_position({**old,**row})

    async def record_open(self,underlying,strategy,mode,symbol,entry_side,right_side,qty,strike,alert_id,**values):
        old=await self.get_position(underlying,strategy,mode) or {}
        self.journal.write_position({**old,**values,'underlying':underlying,'strategy':strategy,'mode':'PAPER',
            'symbol':symbol,'entry_side':entry_side,'right_side':right_side,'qty':qty,'strike':strike,'position_id':alert_id})

    async def record_close(self,underlying,strategy,mode,symbol,alert_id,**values):
        row=await self.get_position(underlying,strategy,mode)
        if row:
            self.journal.write_position({**row,'closing':True})

    async def log_pick(self,alert_id,day,mode,selection):
        self.journal.event('selection',{'event_id':alert_id,'selection':selection})

    async def finish(self,alert_id,status,open_close='',notional=Decimal(0),mode='',detail=None):
        self.journal.event('decision',{'event_id':alert_id,'status':status,'intent':open_close,'detail':detail})

    async def try_consume(self,day,mode,notional,is_open,settings,is_exit=False,exit_counts=False):
        # Entry capacity is independently reserved by the injected guard; exits have no quota.
        if mode!='PAPER':
            return 'Paper only'
        return None

    async def release(self,*args,**kwargs):
        return None


class SafeAlpaca:
    def __init__(self,broker,journal,risk):
        self.broker,self.journal,self.risk=broker,journal,risk
        self.event_id='reconcile'

    async def get_contract(self,symbol):
        return await self.broker.get_contract(symbol)

    async def get_order(self,id):
        return await self.broker.get_order(id)

    async def read(self,path):
        response=await self.broker._req('GET',path)
        if response.status_code!=200:
            raise legacy.Reject('Broker reconciliation unavailable',503)
        return response.json()

    async def by_client(self,id):
        response=await self.broker._req('GET','/v2/orders:by_client_order_id',params={'client_order_id':id})
        if response.status_code==404:
            return None
        if response.status_code!=200:
            raise legacy.Reject('Order lookup unavailable; no resubmission',503)
        return response.json()

    async def cancel(self,id):
        await self.broker.cancel(id)
        row=await self.broker.get_order(id)
        if row.get('status') not in TERMINAL:
            raise legacy.Reject('Cancellation not confirmed; retain protection and retry reconciliation',503)

    async def place(self,body):
        body=dict(body)
        if body.get('position_intent')=='buy_to_open':
            client_id='qe-'+digest([self.event_id,'entry'])[:40]
        elif body.get('position_intent')=='sell_to_close':
            positions=await self.read('/v2/positions')
            held=held_quantity(positions,body['symbol'])
            if held<=0:
                raise legacy.Reject('No reconciled long contracts to close')
            body['qty']=min(int(body['qty']),held)
            seed=[self.event_id,body['symbol'],body['type']]
            if body['type']=='stop_limit':
                seed=[body['client_order_id'],'protection']
            client_id='qe-'+digest(seed)[:40]
        else:
            raise legacy.Reject('Only long-option opens and reduce-only closes are supported')
        body['client_order_id']=client_id
        if body['position_intent']=='sell_to_close' and body['type']!='stop_limit':
            for row in self.journal.rows():
                if row['symbol']==body['symbol']:
                    self.journal.write_position({**row,'closing':True,'close_client_id':client_id})
        key='order:'+client_id
        old=self.journal.meta(key)
        if old:
            found=await self.by_client(client_id)
            if found:
                return found
            raise legacy.Reject('Submission outcome uncertain; automatic resubmission disabled',503)
        self.journal.meta(key,{'body':body,'event_id':self.event_id,'phase':'submitting'})
        # Persist before the network call. A timeout cannot cause a second submission.
        placed=await self.broker.place(body)
        self.journal.meta(key,{'body':body,'event_id':self.event_id,'phase':'acknowledged','order_id':placed['id']})
        self.journal.event('order_submitted',{'event_id':self.event_id,'order':placed})
        return placed


class Runner:
    def __init__(self,journal,settings,public,alpaca,context,clock=None):
        if settings.mode!='PAPER' or settings.alpaca_base_url!=legacy.PAPER_BASE_URL:
            raise ValueError('Core relay requires the pinned Alpaca paper host')
        self.journal,self.settings,self.public,self.context=journal,settings,public,context
        self.clock=clock or (lambda:datetime.now(timezone.utc))
        self.risk=RiskEngine(RiskConfig(),FileStateStore(journal.directory/'core-risk.json'),self.clock)
        self.alpaca=SafeAlpaca(alpaca,journal,self.risk)
        self.store=LocalRelayStore(journal)

    async def activate(self,week_start_equity):
        account=await self.alpaca.read('/v2/account')
        positions=await self.alpaca.read('/v2/positions')
        orders=await self.open_orders()
        old=self.journal.meta('account')
        if old and old!=account['id']:
            raise ValueError('Journal belongs to a different paper account')
        if not old and (positions or orders):
            raise ValueError('Initial activation requires a dedicated flat paper account')
        baseline=Decimal(str(week_start_equity))
        if not baseline.is_finite() or baseline<Decimal(account['equity']) or baseline<=0:
            raise ValueError('Verified week-start equity must be at least current equity')
        week=self.risk._periods(self.clock())[1]
        previous=self.journal.meta('weekly')
        if previous and previous['week']==week:
            baseline=max(baseline,Decimal(previous['equity']))
        self.journal.meta('weekly',{'week':week,'equity':str(baseline)})
        self.journal.meta('account',account['id'])
        self.journal.event('activation',{'account_bound':True,'week':week,'week_start_equity':str(baseline)})

    async def open_orders(self):
        response=await self.alpaca.broker._req('GET','/v2/orders',params={'status':'open','limit':500})
        if response.status_code!=200 or not isinstance(response.json(),list) or len(response.json())>=500:
            raise legacy.Reject('Open orders incomplete',503)
        return response.json()

    async def guard(self,event,order,selection):
        latest=self.context(event)
        if not latest['assessment']['allowed']:
            raise legacy.Reject(latest['assessment']['reason'])
        conf=Configuration.model_validate(latest['configuration'])
        strategy=next(s for s in conf.strategies if s.id==event.strategy_id)
        account=await self.alpaca.read('/v2/account')
        clock=await self.alpaca.read('/v2/clock')
        weekly=self.journal.meta('weekly')
        if not self.journal.meta('account') or account['id']!=self.journal.meta('account'):
            raise legacy.Reject('Dedicated paper account activation required')
        if not weekly or weekly['week']!=self.risk._periods(self.clock())[1]:
            raise legacy.Reject('Verified week-start baseline required')
        try:
            broker_time=datetime.fromisoformat(clock['timestamp'].replace('Z','+00:00'))
            fresh=broker_time.tzinfo is not None and abs((self.clock()-broker_time).total_seconds())<=30
        except (ValueError,KeyError,TypeError):
            fresh=False
        if not fresh:
            raise legacy.Reject('Broker clock stale or invalid')
        if account.get('trading_blocked') or account.get('account_blocked') or account.get('status')!='ACTIVE' or not clock.get('is_open'):
            raise legacy.Reject('Broker account or exchange session not ready')
        held=await self.alpaca.read('/v2/positions')
        orders=await self.open_orders()
        owned={r['symbol'] for r in self.journal.rows()}
        if any(p['symbol'] not in owned for p in held) or any(not self.journal.meta('order:'+o.get('client_order_id','')) for o in orders):
            raise legacy.Reject('Unmanaged account positions or orders; dedicated account required')
        if order['symbol'] in owned:
            raise legacy.Reject('Contract already belongs to another strategy; portfolio separation required')
        if any(r.get('uncertain') or r.get('closing') for r in self.journal.rows()):
            raise legacy.Reject('Resolve pending execution before a new entry')
        # Long calls/puts reserve the entire premium, not an optimistic stop fill.
        buying=Decimal(str(account.get('buying_power','0')))
        cash=Decimal(str(account.get('cash','0')))
        max_qty=min(strategy.max_contracts,int(max(Decimal(0),min(buying,cash))//(order['limit_price']*100+Decimal('1'))))
        if max_qty<1:
            raise legacy.Reject('Insufficient reconciled paper cash')
        final=self.context(event)
        if not final['assessment']['allowed'] or final['configuration']!=latest['configuration']:
            raise legacy.Reject('Entry configuration changed or eligibility expired before risk reservation')
        decision=self.risk.evaluate_entry(EntryRequest(event.event_id,event.strategy_id,order['symbol'],'LONG',
            order['limit_price'],requested_qty=max_qty,multiplier=100,cost_per_unit=Decimal('1'),mode='PAPER'),
            AccountSnapshot(account['equity'],self.clock(),account['last_equity'],weekly['equity']))
        self.journal.event('risk_decision',{'event_id':event.event_id,**decision.as_dict()})
        if not decision.approved:
            raise legacy.Reject('; '.join(decision.messages))
        result={**order,'qty':decision.qty,'notional':order['limit_price']*decision.qty*100}
        self.journal.write_position(dict(underlying=event.symbol,strategy=event.strategy_id,mode='PAPER',symbol=order['symbol'],
            position_id=event.event_id,qty=decision.qty,entry_filled=0,entry_status='PENDING',entry_order_id=None,
            entry_limit=str(order['limit_price']),entry_side='BUY' if event.direction=='long' else 'SELL',
            strike=str(selection['chosen_strike']),right_side=selection['right'],uncertain=True,tp_filled=0,stop_filled=0))
        return result

    async def process(self,event):
        event=Event.model_validate(event) if isinstance(event,dict) else event
        key='signal:'+digest(event.event_id)
        cached=self.journal.meta(key)
        if cached:
            return cached
        if event.intent=='entry':
            current=self.context(event)
            if not current['assessment']['allowed']:
                result={'status':'rejected','reason':current['assessment']['reason']}
                self.journal.meta(key,result)
                return result
        existing=await self.store.get_position(event.symbol,event.strategy_id,'PAPER')
        if event.intent=='exit' and (not existing or existing['position_id']!=event.position_id):
            return {'status':'rejected','reason':'Exit does not match the held position ID'}
        if existing and event.intent=='entry':
            return {'status':'rejected','reason':'Position already exists; explicit exits only'}
        if existing and existing.get('closing'):
            return {'status':'pending','reason':'Existing close is awaiting reconciliation'}
        self.alpaca.event_id=event.event_id
        # Isolate new core profiles: original callers retain all original settings.
        profile=replace(self.settings,allowlist={event.symbol},enforce_hours=event.intent=='entry',take_profit=False,
            stop_loss_percent=Decimal('30'),flow_rules=False,max_qty=5 if event.intent=='entry' else 1000000,order_qty=5)
        payload=dict(alert_id=event.event_id,symbol=event.symbol,strategy=event.strategy_id,
            side='BUY' if event.direction=='long' else 'SELL',open_close='OPEN' if event.intent=='entry' else 'CLOSE')
        if event.underlying_price is not None:
            payload['underlying_price']=str(event.underlying_price)
        # The queue/journal key is claimed before invoking the original execution function.
        self.journal.meta(key,{'status':'uncertain','reason':'Processing claimed; reconcile before any retry'})
        async def guard(order,selection):
            return await self.guard(event,order,selection)
        response=await legacy.run_paper_alert(payload,event.event_id,self.clock().astimezone(legacy.ET).date().isoformat(),
            self.clock(),profile,self.store,self.public,self.alpaca,asyncio.sleep,
            lambda status,body,*args:JSONResponse(body,status_code=status),entry_guard=guard if event.intent=='entry' else None)
        body=json.loads(response.body)
        if body.get('alpaca_order_id'):
            try:
                body['broker_order']=await self.alpaca.get_order(body['alpaca_order_id'])
            except legacy.Reject:
                body['broker_receipt_pending']=True
        result={'status':'submitted' if body.get('order_placed') else ('acknowledged' if body.get('ok') else 'rejected'),
            'reason':body.get('error') or 'Existing paper relay processed signal','details':body}
        position=await self.store.get_position(event.symbol,event.strategy_id,'PAPER')
        if not body.get('ok') and position and (position.get('uncertain') or position.get('closing')):
            result['status']='uncertain'
            result['reason']='Execution outcome requires reconciliation; reservation retained'
        self.journal.meta(key,result)
        return result

    async def reconcile(self):
        reports=[]
        for row in self.journal.rows():
            self.alpaca.event_id=row['position_id']
            try:
                client_id='qe-'+digest([row['position_id'],'entry'])[:40]
                entry=await self.alpaca.by_client(client_id)
                if not entry:
                    reports.append({'position_id':row['position_id'],'status':'uncertain','reason':'Entry not located; reservation retained'})
                    continue
                row.update(entry_order_id=entry['id'],uncertain=False)
                self.journal.write_position(row)
                if entry.get('status')=='partially_filled':
                    await self.alpaca.cancel(entry['id'])
                    entry=await self.alpaca.get_order(entry['id'])
                held=await self.alpaca.read('/v2/positions')
                actual=held_quantity(held,row['symbol'])
                fills=int(Decimal(entry.get('filled_qty','0')))
                if entry['status'] in TERMINAL and not actual:
                    open_orders=await self.open_orders()
                    for order in open_orders:
                        if order['symbol']==row['symbol']:
                            await self.alpaca.cancel(order['id'])
                    try:
                        if self.risk.store.read().positions.get(row['position_id']):
                            self.risk.confirm_entry_fill(row['position_id'],0)
                    except StateUnavailable:
                        pass  # Broker exits are already complete; corrupt risk state still blocks entries.
                    self.journal.remove_position(row)
                    reports.append({'position_id':row['position_id'],'status':'closed','filled_qty':fills})
                    continue
                if actual and entry['status'] in TERMINAL:
                    try:
                        self.risk.confirm_entry_fill(row['position_id'],actual,entry.get('filled_avg_price'))
                    except (StateUnavailable,KeyError,ValueError):
                        pass  # Never prevent protection due to risk-state damage.
                    row.update(entry_filled=fills,entry_status='FILLED',qty_open=actual,qty=actual)
                    if row.get('close_client_id'):
                        close=await self.alpaca.by_client(row['close_client_id'])
                        if not close or close['status'] not in TERMINAL:
                            reports.append({'position_id':row['position_id'],'status':'close_pending','held_qty':actual,'reason':'Close working or uncertain; no competing stop submitted'})
                            continue
                        row.update(closing=False,close_client_id=None)
                    if row.get('stop_order_id'):
                        stop=await self.alpaca.get_order(row['stop_order_id'])
                        if stop['status'] in TERMINAL:
                            row['stop_order_id']=None
                            row['entry_order_id']=entry['id']+':replace:'+stop['id']
                    if not row.get('stop_order_id'):
                        _,stop=await legacy.submit_paper_exits(self.alpaca,self.store,
                            replace(self.settings,take_profit=False,stop_loss_percent=Decimal('30'),flow_rules=False),
                            self.clock().date().isoformat(),{**row,'entry_filled':actual},Decimal(entry['filled_avg_price']),True)
                        row.update(stop_order_id=stop.get('orderId'),stop_status=stop.get('status'),stop_qty=actual,
                            stop_limit=stop.get('stop_price'),exits_placed=stop.get('attached',False),entry_order_id=entry['id'])
                    self.journal.write_position(row)
                reports.append({'position_id':row['position_id'],'status':'open' if actual else 'pending','held_qty':actual,'entry_filled_qty':fills,'entry_order_id':entry['id'],'symbol':row['symbol'],'strategy_id':row['strategy'],'stop_order_id':row.get('stop_order_id'),'protected':bool(row.get('stop_order_id'))})
            except (legacy.Reject,ValueError,KeyError,TypeError,legacy.httpx.HTTPError):
                reports.append({'position_id':row['position_id'],'status':'reconciliation_required'})
        try:
            account=await self.alpaca.read('/v2/account')
            broker_clock=await self.alpaca.read('/v2/clock')
            stamp=datetime.fromisoformat(broker_clock['timestamp'].replace('Z','+00:00'))
            weekly=self.journal.meta('weekly')
            if account['id']==self.journal.meta('account') and weekly and weekly['week']==self.risk._periods(self.clock())[1]:
                self.risk.observe_account(AccountSnapshot(account['equity'],stamp,account['last_equity'],weekly['equity']))
        except (legacy.Reject,ValueError,KeyError,TypeError,StateUnavailable,legacy.httpx.HTTPError):
            reports.append({'status':'account_risk_unavailable','reason':'Entries require fresh independently verified account data'})
        self.journal.event('reconciliation',{'positions':reports})
        return reports
