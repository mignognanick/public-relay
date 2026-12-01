from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import threading
import httpx
import pytest
from fastapi.testclient import TestClient
from quant_engine.dashboard.app import create_app
from quant_engine.dashboard.store import SQLiteStore, Conflict
from quant_engine.gex.provider import AlpacaIndicative
from quant_engine.gex.model import estimate, room, usable
from quant_engine.gex.service import GexService
from quant_engine.gex.comparison import compare, target_replay
from quant_engine.gex.worker import run
from quant_engine.backtesting.data import Bar, parse_csv, demo_csv, dataset_payload
from quant_engine.backtesting.engine import simulate, run_backtest
from quant_engine.backtesting.models import Parameters, RunRequest
from quant_engine.backtesting.store import ResearchStore

NOW = datetime(2026, 11, 30, 16, tzinfo=timezone.utc)
TOKEN = 'gex-disposable-test-token-at-least-32-characters'
WHO = ('local-operator', TOKEN)


def raw():
    return dict(spot='100', spot_at=NOW.isoformat(), complete=True, session_open=True,
        prior_session='2026-11-27', session_date='2026-11-30',
        contracts={'SPY261130C00101000':dict(symbol='SPY261130C00101000', underlying_symbol='SPY', expiration_date='2026-11-30', type='call', strike_price='101', size='100', open_interest='20', open_interest_date='2026-11-27')},
        snapshots={'SPY261130C00101000':dict(greeks={'gamma':'.02'}, latestQuote={'t':NOW.isoformat()})})


def snapshot():
    return dict(estimate(raw(), 'SPY', '0dte', NOW), id='test-snapshot')


def test_formula_causality_and_room():
    s = snapshot()
    assert s['status']=='available'
    assert Decimal(s['nodes'][0]['exposure'])==4000
    assert usable(s, NOW) and not usable(s, NOW-timedelta(seconds=1))
    assert not usable(s, NOW+timedelta(minutes=16))
    assert room(s, '100', '99', '102')['flagged']
    assert room(s, '100', '99', '102')['distance_r']=='1'
    assert not room(s, '100', '101', '98')['flagged']
    assert 'gamma_flip' not in s


@pytest.mark.parametrize('mutate', [
    lambda r:r.update(complete=False),
    lambda r:r.update(session_open=False),
    lambda r:r['contracts']['SPY261130C00101000'].update(open_interest_date='2026-11-20'),
    lambda r:r['contracts']['SPY261130C00101000'].update(size='150'),
    lambda r:r['contracts']['SPY261130C00101000'].update(underlying_symbol='QQQ'),
    lambda r:r['snapshots']['SPY261130C00101000']['greeks'].update(gamma='NaN'),
    lambda r:r['snapshots']['SPY261130C00101000']['latestQuote'].update(t=(NOW+timedelta(seconds=1)).isoformat()),
    lambda r:r['snapshots'].clear(),
])
def test_invalid_or_incomplete_never_usable(mutate):
    data=raw(); mutate(data)
    s=estimate(data, 'SPY', '0dte', NOW)
    assert s['status']=='incomplete' and not usable(s, NOW)


def test_empty_chain_distinct():
    data=raw(); data.update(contracts={}, snapshots={})
    assert estimate(data,'SPY','0dte',NOW)['status']=='no_contracts'


def test_settings_are_independent_and_owner_scoped(tmp_path):
    db=SQLiteStore(str(tmp_path/'gex.sqlite'))
    service=GexService(db, clock=lambda:NOW)
    before=db.read(*WHO)
    assert not service.settings(WHO)['enabled']
    service.configure(WHO,0,True,'Research only')
    assert db.read(*WHO)==before
    assert not service.settings(('other',TOKEN))['enabled']
    with pytest.raises(Conflict): service.configure(WHO,0,False,'Stale review')


def test_concurrent_collection_single_provider_call(tmp_path):
    db=SQLiteStore(str(tmp_path/'gex.sqlite'))
    service=GexService(db, clock=lambda:NOW)
    service.configure(WHO,0,True,'Research only')
    lock=threading.Lock(); calls=[]
    def fetch(*args):
        with lock: calls.append(args)
        return raw()
    service.provider.fetch=fetch
    with ThreadPoolExecutor(max_workers=8) as pool:
        results=list(pool.map(lambda _:service.collect(WHO,'SPY','0dte'),range(8)))
    assert len(calls)==1
    assert len({s['id'] for s in results})==1
    assert service.context(WHO,'SPY')['snapshot']['status']=='available'
    assert not service.history(('other',TOKEN),'SPY','0dte')


def test_provider_get_only_and_pagination():
    calls=[]
    def respond(request):
        calls.append(request)
        assert request.method=='GET'
        path=request.url.path
        if path=='/v2/calendar': value=[{'date':'2026-11-27','open':'09:30','close':'13:00'},{'date':'2026-11-30','open':'09:30','close':'16:00'}]
        elif path.endswith('/trades/latest'): value={'trade':{'p':'100','t':NOW.isoformat()}}
        elif path=='/v2/options/contracts':
            value={'option_contracts':list(raw()['contracts'].values()) if not request.url.params.get('page_token') else [], 'next_page_token':None if request.url.params.get('page_token') else 'second'}
        else:
            assert request.url.params['feed']=='indicative'
            value={'snapshots':raw()['snapshots']}
        return httpx.Response(200,json=value)
    provider=AlpacaIndicative({'ALPACA_PAPER_KEY_ID':'fake','ALPACA_PAPER_SECRET_KEY':'fake'}, httpx.Client(transport=httpx.MockTransport(respond)))
    result=provider.fetch('SPY','0dte',NOW)
    assert result['complete'] and result['session_open']
    assert len(calls)==5
    assert all('opra' not in str(r.url) for r in calls)
    assert not provider.session_open(NOW.replace(day=27,hour=18))


def test_auth_disabled_collection_unavailable_and_scope(tmp_path):
    app=create_app(env={'QE_LOCAL_TOKEN':TOKEN,'QE_SQLITE_PATH':str(tmp_path/'gex.sqlite')})
    client=TestClient(app)
    assert client.get('/api/gex/latest').status_code==401
    client.headers['Authorization']='Bearer '+TOKEN
    initial=client.get('/api/state').json()
    assert client.post('/api/gex/collect',json={}).status_code==422
    assert client.post('/api/gex/settings',json={'version':0,'enabled':True,'reason':'Test research'}).status_code==200
    assert client.post('/api/gex/collect',json={'symbol':'SPX'}).status_code==422
    assert client.post('/api/gex/collect',json={}).json()['status']=='unavailable'
    assert client.get('/api/state').json()==initial
    assert client.get('/api/gex/audit').json()[0]['payload']['actor']=='local-operator'
    assert client.post('/api/gex/comparisons/missing').status_code==404


def trade():
    return dict(id='t', signal_time=NOW.isoformat(), entry_time=NOW.isoformat(), exit_bar_start=NOW.isoformat(), direction='long', entry='100', stop='99', target='102', qty=1, fees_and_borrow='0', net_pnl='2')


def test_comparison_no_lookahead_and_stop_first():
    bar=Bar(NOW,Decimal(100),Decimal(102),Decimal(98),Decimal(100),Decimal(1000),NOW+timedelta(hours=5))
    report={'dataset':{'symbol':'SPY','kind':'historical'},'parameters':{'spread_bps':'0','slippage_bps':'0'},'development':{'trades':[trade()]},'holdout':{'trades':[trade()]}}
    s=snapshot()
    result=compare(report,[bar],[s],'0dte')
    assert result['status']=='insufficient_data'
    assert result['splits']['holdout']['target_at_node']['net_pnl']=='-1'
    assert result['splits']['holdout']['skipped_winners']==1
    s['available_at']=(NOW+timedelta(seconds=1)).isoformat()
    assert compare(report,[bar],[s],'0dte')['splits']['holdout']['missing_snapshots']==1
    assert target_replay(trade(), {'strike':'102'},[bar], report['parameters'])==Decimal('-1')


def test_worker_has_no_broker_capability():
    calls=[]
    def respond(request):
        calls.append(request)
        return httpx.Response(200,json={'status':'outside_session','snapshots':[]})
    client=httpx.Client(transport=httpx.MockTransport(respond))
    assert run('http://localhost:8765',TOKEN,True,client)['status']=='outside_session'
    assert len(calls)==1 and calls[0].url.path=='/api/gex/collector/tick'
    with pytest.raises(ValueError): run('http://example.com',TOKEN,True,client)


@pytest.mark.parametrize('template',['orb_bull','orb_bear','vwap_bull','vwap_bear'])
def test_replay_matches_existing_engine_original_target(template):
    bars = parse_csv(demo_csv())
    params = Parameters()
    baseline = simulate(bars,template,params)
    for t in baseline['trades']:
        replayed = target_replay(t, {'strike':t['target']}, bars, params.model_dump(mode='json'))
        assert abs(replayed-Decimal(t['net_pnl']))<Decimal('.01')


def test_collector_closed_calendar_does_not_fetch_options(tmp_path):
    requests=[]
    def respond(request):
        requests.append(request)
        assert request.url.path=='/v2/calendar'
        return httpx.Response(200,json=[])
    app=create_app(env={'QE_LOCAL_TOKEN':TOKEN,'QE_SQLITE_PATH':str(tmp_path/'state.sqlite'),
        'ALPACA_PAPER_KEY_ID':'fake','ALPACA_PAPER_SECRET_KEY':'fake'},
        history_client=httpx.Client(transport=httpx.MockTransport(respond)))
    client=TestClient(app);client.headers['Authorization']='Bearer '+TOKEN
    assert client.post('/api/gex/collector/tick').json()['status']=='disabled'
    assert not requests
    client.post('/api/gex/settings',json={'version':0,'enabled':True,'reason':'Research only'})
    assert client.post('/api/gex/collector/tick').json()['status']=='outside_session'
    assert len(requests)==1


def test_chunked_inputs_reproducible_and_owned(tmp_path):
    service=GexService(SQLiteStore(str(tmp_path/'gex.sqlite')),clock=lambda:NOW)
    service.configure(WHO,0,True,'Research only')
    service.provider.fetch=lambda *args:raw()
    saved=service.collect(WHO,'SPY','0dte')
    part=service.store.get(*WHO,'gex_inputs',saved['input_parts'][0])
    assert part['payload']['contracts'][0]['gamma']=='.02' or part['payload']['contracts'][0]['gamma']=='0.02'
    assert service.store.get('other',TOKEN,'gex_inputs',saved['input_parts'][0]) is None
    assert service.context(WHO,'SPY',at=NOW-timedelta(seconds=1))['status']=='unavailable'


def test_short_target_replay_costs_and_session_close():
    t=trade();t.update(direction='short',stop='101',target='98',net_pnl='2')
    bar=Bar(NOW,Decimal(100),Decimal('100.5'),Decimal(98),Decimal(99),Decimal(1000),NOW+timedelta(hours=5))
    assert target_replay(t,{'strike':'99'},[bar],{'spread_bps':'2','slippage_bps':'1'})==Decimal('.9802')
    closing=Bar(NOW,Decimal(100),Decimal(102),Decimal(98),Decimal(99),Decimal(1000),NOW+timedelta(minutes=5))
    assert target_replay(t,{'strike':'99'},[closing],{'spread_bps':'0','slippage_bps':'0'})==0


def test_saved_comparison_and_evidence_parts(tmp_path):
    db=SQLiteStore(str(tmp_path/'state.sqlite'))
    research=ResearchStore(db)
    dataset_id,dataset=dataset_payload(demo_csv(),'SPY','Synthetic test only','synthetic')
    request=RunRequest.model_validate(dict(request_id=str(uuid4()),dataset_id=dataset_id,strategy_id='test',template='orb_bull',split_date='2024-02-12'))
    report=run_backtest(dataset,request)
    run_id=str(uuid4())
    research.append(*WHO,'dataset',dataset_id,dataset)
    research.append(*WHO,'trial',run_id,{'request':request.model_dump(mode='json')})
    research.append(*WHO,'result',run_id,{'status':'completed','report':report})
    service=GexService(db)
    for split in ('development','holdout'):
        for i,t in enumerate(report[split]['trades']):
            s=snapshot();s.update(id=split+str(i),available_at=t['signal_time'])
            service.store.commit(*WHO,[dict(kind='gex_snapshot',id=s['id'],parent='SPY:0dte',payload=s)])
    client=TestClient(create_app(store=db,env={'QE_LOCAL_TOKEN':TOKEN}))
    client.headers['Authorization']='Bearer '+TOKEN
    response=client.post('/api/gex/comparisons/'+run_id)
    assert response.status_code==200
    body=response.json()
    assert body['status']=='insufficient_data' and not body['paper_qualification']
    part=body['splits']['holdout']['evidence_parts'][0]
    assert client.get('/api/gex/comparison-parts/'+part).json()['payload']['evidence']
    assert len(client.get('/api/gex/comparisons').json())==1
