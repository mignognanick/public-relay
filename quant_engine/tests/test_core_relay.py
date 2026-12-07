from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from quant_engine.dashboard.app import create_app
from quant_engine.dashboard.store import SQLiteStore, Conflict
from quant_engine.relay.control import Control, effective, eligibility
from quant_engine.relay.models import Change, Configuration, Event, Strategy, REGIMES
from quant_engine.relay.session import OwnerSession
from quant_engine.relay.worker import Dashboard

TOKEN = 'disposable-core-test-token-at-least-32-characters'
NOW = datetime(2026, 10, 19, 14, tzinfo=timezone.utc)
WHO = ('local-operator', '')


def configuration(**values):
    strategy = Strategy(id='trend', name='Reviewed trend', enabled=True,
                        evidence='test-fixture-only-not-real-evidence', held_out_trades=30, costs_reviewed=True)
    return Configuration(paused=False, strategies=[strategy], **values)


def signal(**values):
    return Event.model_validate(dict(kind='signal', event_id='entry-1', symbol='SPY',
                                    strategy_id='trend', intent='entry', direction='long', timestamp=NOW) | values)


def regime(**values):
    return Event.model_validate(dict(kind='regime', event_id='regime-1', symbol='SPY',
                                    indicator_version='qe-regime-v1', timeframe='5', timestamp=NOW,
                                    regime='bullish', high_volatility=False) | values)


@pytest.fixture
def control(tmp_path):
    return Control(SQLiteStore(tmp_path/'core.sqlite'), lambda: NOW)


def test_regimes_direction_volatility_and_manual_expiration():
    conf = configuration()
    for name in REGIMES:
        decision = eligibility(conf, signal(), regime(regime=name).model_dump(mode='json'), NOW)
        assert decision['allowed'] == (name in ['bullish', 'strong_bullish'])
    conf.strategies[0].regimes = ['sideways']
    assert eligibility(conf, signal(), regime(regime='sideways').model_dump(mode='json'), NOW)['allowed']
    assert not eligibility(conf, signal(direction='short'), regime().model_dump(mode='json'), NOW)['allowed']
    conf.strategies[0].regimes = ['bullish']
    obs = regime(regime='bearish').model_dump(mode='json')
    instrument = conf.instruments[0]
    instrument.override, instrument.override_until = 'bullish', NOW+timedelta(minutes=5)
    assert eligibility(conf, signal(), obs, NOW)['allowed']
    assert effective(conf, 'SPY', obs, NOW+timedelta(minutes=5))['source'] == 'automatic'
    assert not eligibility(conf, signal(timestamp=NOW+timedelta(minutes=5)), obs, NOW+timedelta(minutes=5))['allowed']
    assert not eligibility(conf, signal(), regime(high_volatility=True).model_dump(mode='json'), NOW)['allowed']


@pytest.mark.parametrize('observation', [None, {}, regime(timestamp=NOW-timedelta(minutes=16)).model_dump(mode='json'),
    regime(timestamp=NOW+timedelta(seconds=1)).model_dump(mode='json'),
    regime(indicator_version='unknown').model_dump(mode='json'),
    regime(timeframe='15').model_dump(mode='json')])
def test_invalid_regime_blocks_even_manual_override(observation):
    conf = configuration()
    conf.instruments[0].override = 'bullish'
    conf.instruments[0].override_until = NOW+timedelta(minutes=5)
    assert not eligibility(conf, signal(), observation, NOW)['allowed']


@pytest.mark.parametrize('name', REGIMES)
def test_exits_bypass_every_entry_filter(name):
    conf = configuration()
    conf.paused = True
    conf.strategies[0].enabled = False
    exit_event = signal(intent='exit', direction=None, position_id='entry-0', timestamp=NOW-timedelta(days=1))
    assert eligibility(conf, exit_event, regime(regime=name, high_volatility=True).model_dump(mode='json'), NOW)['allowed']
    assert eligibility(Configuration(), exit_event, None, NOW)['allowed']


def test_control_atomic_duplicates_versions_and_owner_separation(control):
    control.save(WHO, Change(version=0, configuration=configuration(), reason='Test review'))
    control.ingest(WHO, regime())
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _:control.ingest(WHO, signal()), range(16)))
    assert all(r['status']=='queued' for r in results)
    assert len(control.pending(WHO)) == 1
    assert not control.pending(('other-owner',''))
    with pytest.raises(Conflict):
        control.ingest(WHO, signal(direction='short'))
    with pytest.raises(Conflict):
        control.save(WHO, Change(version=0, configuration=configuration(), reason='Stale edit'))
    control.result(WHO, control.pending(WHO)[0]['id'], {'status':'submitted'})
    assert not control.pending(WHO)
    assert Control(SQLiteStore(control.store.db.path)).configuration(WHO)['version'] == 1


def test_override_expiry_does_not_block_pause(control):
    conf = configuration()
    conf.instruments[0].override, conf.instruments[0].override_until = 'bearish', NOW+timedelta(minutes=1)
    control.save(WHO, Change(version=0, configuration=conf, reason='Reviewed override'))
    control.clock = lambda:NOW+timedelta(minutes=2)
    conf.paused = True
    assert control.save(WHO, Change(version=1, configuration=conf, reason='Emergency pause'))['version'] == 2


def test_stale_signal_paused_strategy_out_of_order_and_no_auto_promotion(control):
    conf=configuration()
    control.save(WHO, Change(version=0, configuration=conf, reason='Test review'))
    control.ingest(WHO, regime())
    assert control.ingest(WHO, regime(event_id='old', timestamp=NOW-timedelta(seconds=1)))['status']=='rejected'
    assert control.ingest(WHO, signal(timestamp=NOW-timedelta(seconds=121)))['status']=='rejected'
    conf.strategies[0].enabled=False
    control.save(WHO, Change(version=1, configuration=conf, reason='Pause strategy'))
    assert control.ingest(WHO, signal(event_id='new'))['status']=='rejected'
    with pytest.raises(ValueError):
        Strategy(id='bad', name='Unreviewed', enabled=True)


def test_http_authentication_templates_claims_and_exit_queue(tmp_path):
    db=SQLiteStore(tmp_path/'http.sqlite')
    client=TestClient(create_app(db, {'QE_LOCAL_TOKEN':TOKEN,'QE_RELAY_WEBHOOK_SECRET':TOKEN}))
    assert client.get('/api/core/state').status_code==401
    client.headers['Authorization']='Bearer '+TOKEN
    conf=configuration().model_dump(mode='json')
    assert client.post('/api/core/configuration',json={'version':0,'configuration':conf,'reason':'Test review'}).status_code==200
    template=client.get('/api/core/templates/trend').json()
    assert template['exit']['position_id']=='SAME_UNIQUE_ENTRY_ID'
    assert TOKEN not in str(template)
    assert client.post('/api/core/webhook',json={'passphrase':'wrong'}).status_code==401
    assert client.post('/api/core/webhook',json={'passphrase':TOKEN,'kind':'unknown'}).status_code==422
    now=datetime.now(timezone.utc)
    r=client.post('/api/core/webhook',json=regime(timestamp=now).model_dump(mode='json')|{'passphrase':TOKEN})
    assert r.status_code==200 and r.json()['status']=='accepted'
    event=signal(timestamp=now).model_dump(mode='json')
    assert client.post('/api/core/webhook',json=event|{'passphrase':TOKEN}).json()['status']=='queued'
    worker={'worker_id':'a'*64}
    assert client.post('/api/core/worker/bind',json=worker).status_code==200
    assert client.post('/api/core/worker/bind',json={'worker_id':'b'*64}).status_code==409
    job=client.get('/api/core/worker/pending').json()[0]
    assert client.post('/api/core/worker/claim/'+job['id'],json=worker).json()['assessment']['allowed']
    conf['paused']=True
    client.post('/api/core/configuration',json={'version':1,'configuration':conf,'reason':'Pause'})
    assert not client.post('/api/core/worker/claim/'+job['id'],json=worker).json()['assessment']['allowed']
    exit_event=signal(event_id='exit-1', intent='exit', direction=None, position_id='entry-1').model_dump(mode='json')
    assert client.post('/api/core/webhook',json=exit_event|{'passphrase':TOKEN}).json()['status']=='queued'
    assert client.get('/api/core/worker/pending').json()[0]['payload']['event']['intent']=='exit'
    assert TOKEN not in str(client.get('/api/core/activity').json())
    assert 'Signals. Rules. Control.' in client.get('/').text
    assert client.get('/advanced').status_code==200


def test_registered_owner_session_is_scoped_cached_and_fails_closed():
    calls=[]
    def transport(request):
        calls.append(request)
        return httpx.Response(200,json={'access_token':'test-user-jwt','expires_in':3600,
                                      'user':{'id':'dev-owner','is_anonymous':False}})
    config={'QE_SUPABASE_URL':'https://test.invalid','QE_SUPABASE_PUBLISHABLE_KEY':'public-test-key',
            'QE_RELAY_OWNER_ID':'dev-owner','QE_RELAY_OWNER_EMAIL':'test@example.invalid',
            'QE_RELAY_OWNER_PASSWORD':'disposable-test-password'}
    session=OwnerSession(config,httpx.Client(transport=httpx.MockTransport(transport)))
    assert session.token()==session.token()=='test-user-jwt' and len(calls)==1
    wrong=OwnerSession(config|{'QE_RELAY_OWNER_ID':'different'},session.client)
    with pytest.raises(HTTPException) as exc:
        wrong.token()
    assert exc.value.status_code==503


def test_worker_renews_expired_registered_session():
    calls=[]
    def transport(request):
        calls.append(request)
        if request.url.path=='/api/login':
            return httpx.Response(200,json={'access_token':'renewed'})
        if request.headers.get('Authorization')=='Bearer renewed':
            return httpx.Response(200,json={'version':1})
        return httpx.Response(401,json={'detail':'expired'})
    dashboard=Dashboard('https://test.invalid','expired','a'*64,
        httpx.Client(transport=httpx.MockTransport(transport)),email='test@example.invalid',password='test-password')
    assert dashboard.call('/state')=={'version':1}
    assert len(calls)==3


def test_activity_survives_hosted_rows_that_already_carry_kind(tmp_path):
    # The Supabase REST store returns each row with its own "kind"; the local SQLite store does not.
    db = SQLiteStore(tmp_path/'core.sqlite')
    client = TestClient(create_app(db, {'QE_LOCAL_TOKEN': TOKEN, 'QE_RELAY_WEBHOOK_SECRET': TOKEN}))
    client.headers['Authorization'] = 'Bearer ' + TOKEN
    from quant_engine.terminal.store import TerminalStore
    original = TerminalStore.list
    def hosted(self, owner, token, kind, **kw):
        return [dict(r, kind=kind, owner=owner) for r in original(self, owner, token, kind, **kw)]
    TerminalStore.list = hosted
    try:
        conf = configuration().model_dump(mode='json')
        assert client.post('/api/core/configuration', json={'version': 0, 'configuration': conf, 'reason': 'Test review'}).status_code == 200
        response = client.get('/api/core/activity')
    finally:
        TerminalStore.list = original
    assert response.status_code == 200
    rows = response.json()
    assert rows and all(r['kind'].startswith('core_') for r in rows)
