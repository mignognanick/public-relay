import asyncio
import json
from datetime import timezone
from decimal import Decimal

import httpx
import pytest

from test_index import FakeAlpaca, ChainPublic, OPEN_TIME, SECRET, CHOSEN_CALL, chain_row
from api import index as legacy
from quant_engine.relay.execution import Runner, RelayJournal, PaperSettings, held_quantity
from quant_engine.relay.models import Event, Configuration, Strategy


class CoreBroker(FakeAlpaca):
    def __init__(self):
        super().__init__()
        self.account.update(id='dedicated-fake-account', cash='100000', buying_power='100000', last_equity='100000')
        self.clock = OPEN_TIME.isoformat()
        self.timeout_after_submit = False
        self.fill_close = True

    def __call__(self, req):
        path=req.url.path
        if path=='/v2/clock':
            return httpx.Response(200,json={'timestamp':self.clock,'is_open':True})
        if path=='/v2/positions':
            amounts={}
            for order in self.orders.values():
                sign=1 if order['position_intent']=='buy_to_open' else -1
                amounts[order['symbol']]=amounts.get(order['symbol'],0)+sign*int(order['filled_qty'])
            return httpx.Response(200,json=[{'symbol':s,'qty':str(q)} for s,q in amounts.items() if q])
        if path=='/v2/orders:by_client_order_id':
            order=next((o for o in self.orders.values() if o['client_order_id']==req.url.params['client_order_id']),None)
            return httpx.Response(200 if order else 404,json=order or {})
        if path=='/v2/orders' and req.method=='GET':
            return httpx.Response(200,json=[o for o in self.orders.values() if o['status'] not in ('filled','canceled','expired','rejected')])
        response=super().__call__(req)
        if path=='/v2/orders' and req.method=='POST':
            order=self.orders[response.json()['id']]
            if order['type']=='limit' and order['position_intent']=='sell_to_close' and self.fill_close:
                order.update(status='filled',filled_qty=order['qty'],filled_avg_price=order['limit_price'])
                response=httpx.Response(200,json=order)
            if self.timeout_after_submit and order['position_intent']=='buy_to_open':
                raise httpx.ReadTimeout('simulated lost response',request=req)
        return response


def event(**values):
    return Event.model_validate(dict(event_id='entry-1',symbol='SPY',strategy_id='trend',kind='signal',
        timestamp=OPEN_TIME,intent='entry',direction='long',underlying_price='580')|values)


@pytest.fixture
def rig(tmp_path):
    broker=CoreBroker()
    settings=PaperSettings(mode='PAPER',requested_mode='PAPER',alpaca_base_url=legacy.PAPER_BASE_URL,
        alpaca_key_id='alpaca-key',alpaca_secret_key='alpaca-secret',public_secret=SECRET,allowlist={'SPY'})
    conf=Configuration(paused=False, strategies=[Strategy(id='trend',name='Test',enabled=True,
        evidence='fixture evidence only',held_out_trades=30,costs_reviewed=True,max_contracts=5)])
    context={'assessment':{'allowed':True,'reason':'fixture'},'configuration':conf.model_dump(mode='json')}
    public=ChainPublic(quotes={CHOSEN_CALL:chain_row(CHOSEN_CALL,'579','0.55','1.40','1.50')})
    runner=Runner(RelayJournal(tmp_path/'journal'),settings,legacy.PublicClient(settings,httpx.MockTransport(public)),
        legacy.AlpacaClient(settings,httpx.MockTransport(broker)),lambda e:context,lambda:OPEN_TIME)
    asyncio.run(runner.activate('100000'))
    return runner,broker,context


def test_existing_relay_execution_is_risk_sized_idempotent_and_protected(rig):
    runner,broker,_=rig
    result=asyncio.run(runner.process(event()))
    assert result['status']=='submitted', result
    buys=[o for o in broker.posts() if o['position_intent']=='buy_to_open']
    assert len(buys)==1 and int(buys[0]['qty'])==1  # entire premium fits 0.25% risk; five do not
    assert len(broker.posts())==2 and broker.posts()[1]['type']=='stop_limit'
    assert asyncio.run(runner.process(event()))==result
    asyncio.run(runner.reconcile())
    assert len(broker.posts())==2
    restart=Runner(runner.journal,runner.settings,runner.public,runner.alpaca.broker,runner.context,runner.clock)
    assert asyncio.run(restart.process(event()))==result
    assert len(broker.posts())==2


def test_exit_ignores_regime_pause_loss_state_and_removed_instrument(rig):
    runner,broker,context=rig
    assert asyncio.run(runner.process(event()))['status']=='submitted'
    asyncio.run(runner.reconcile())
    context['assessment']={'allowed':False,'reason':'Paused and stale regime'}
    runner.settings.allowlist=set()
    (runner.journal.directory/'core-risk.json').write_text('corrupt')
    result=asyncio.run(runner.process(event(event_id='exit-1',intent='exit',direction=None,position_id='entry-1')))
    assert result['status']=='submitted',result
    assert broker.posts()[-1]['position_intent']=='sell_to_close'
    assert len([o for o in broker.posts() if o['type']=='limit' and o['side']=='sell'])==1
    assert asyncio.run(runner.reconcile())[0]['status']=='closed'
    assert not runner.journal.rows()


def test_lost_response_never_duplicates_order_and_reconciles_protection(rig):
    runner,broker,_=rig
    broker.timeout_after_submit=True
    result=asyncio.run(runner.process(event()))
    assert result['status']=='uncertain',result
    assert len(broker.posts())==1
    assert asyncio.run(runner.process(event()))==result
    reports=asyncio.run(runner.reconcile())
    assert reports[0]['status']=='open'
    assert len(broker.posts())==2  # only missing protection, never a second entry


@pytest.mark.parametrize('equity', ['99000','97000'])
def test_daily_and_weekly_limits_latch_across_restart(rig,equity):
    runner,broker,_=rig
    broker.account['equity']=equity
    result=asyncio.run(runner.process(event()))
    assert result['status']=='rejected',result
    assert not broker.posts()
    broker.account['equity']='100000'
    restart=Runner(runner.journal,runner.settings,runner.public,runner.alpaca.broker,runner.context,runner.clock)
    assert asyncio.run(restart.process(event(event_id='entry-2')))['status']=='rejected'
    assert not broker.posts()


def test_stale_account_clock_blocks_and_cross_strategy_contract_isolation(rig):
    runner,broker,context=rig
    broker.clock='2020-01-01T00:00:00Z'
    assert asyncio.run(runner.process(event()))['status']=='rejected'
    assert not broker.posts()
    broker.clock=OPEN_TIME.isoformat()
    assert asyncio.run(runner.process(event(event_id='entry-2')))['status']=='submitted'
    asyncio.run(runner.reconcile())
    context['configuration']['strategies'].append(context['configuration']['strategies'][0]|{'id':'another'})
    result=asyncio.run(runner.process(event(event_id='entry-3',strategy_id='another')))
    assert result['status']=='rejected' and 'separation' in result['reason']
    assert len(broker.posts())==2


def test_pending_close_does_not_create_competing_stop(rig):
    runner,broker,_=rig
    asyncio.run(runner.process(event()))
    asyncio.run(runner.reconcile())
    broker.fill_close=False
    result=asyncio.run(runner.process(event(event_id='exit-1',intent='exit',direction=None,position_id='entry-1')))
    assert result['status']=='submitted',result
    assert asyncio.run(runner.reconcile())[0]['status']=='close_pending'
    assert len(broker.posts())==3
    close=next(o for o in broker.orders.values() if o['side']=='sell' and o['type']=='limit')
    close['status']='canceled'
    assert asyncio.run(runner.reconcile())[0]['status']=='open'
    assert len(broker.posts())==4 and broker.posts()[-1]['type']=='stop_limit'


def test_old_exit_cannot_close_new_position_and_invalid_quantity_rejected(rig):
    runner,broker,_=rig
    asyncio.run(runner.process(event()))
    assert asyncio.run(runner.process(event(event_id='old-exit',intent='exit',position_id='old-entry')))['status']=='rejected'
    assert len(broker.posts())==2
    with pytest.raises(legacy.Reject):
        held_quantity([{'symbol':'SPY','qty':'1.5'}],'SPY')


@pytest.mark.parametrize('equity', ['99000','97000'])
def test_reconciliation_latches_losses_without_an_entry_signal(rig,equity):
    runner,broker,_=rig
    broker.account['equity']=equity
    asyncio.run(runner.reconcile())
    broker.account['equity']='100000'
    assert asyncio.run(runner.process(event()))['status']=='rejected'
    assert not broker.posts()


def test_late_fill_gets_protection_and_partial_fill_cancels_remainder(rig):
    runner,broker,_=rig
    broker.entry_status='new'
    async def no_sleep(_):
        return None
    original=legacy.poll_alpaca_order
    # Keep real polling semantics, without the wall-clock wait.
    async def poll(alpaca,id,qty,sleep):
        return await original(alpaca,id,qty,no_sleep)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(legacy,'poll_alpaca_order',poll)
        result=asyncio.run(runner.process(event()))
    assert result['status']=='submitted'
    assert len(broker.posts())==1
    entry=next(iter(broker.orders.values()))
    entry.update(status='partially_filled',filled_qty=1,filled_avg_price=entry['limit_price'])
    assert asyncio.run(runner.reconcile())[0]['status']=='open'
    assert entry['status']=='canceled'
    assert len(broker.posts())==2 and int(broker.posts()[-1]['qty'])==1
