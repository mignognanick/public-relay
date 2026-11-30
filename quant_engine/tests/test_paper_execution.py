"""All broker operations are fakes. No credentials or network required."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4
import multiprocessing
import queue

import httpx
import pytest
from fastapi.testclient import TestClient

from quant_engine.backtesting.data import ET
from quant_engine.backtesting.engine import implementation_hash
from quant_engine.dashboard.app import create_app
from quant_engine.dashboard.domain import Strategy, initial_state
from quant_engine.dashboard.store import SQLiteStore
from quant_engine.paper import service
from quant_engine.paper.telemetry import execution_status
from quant_engine.terminal.store import TerminalStore
from quant_engine.paper.broker import BrokerError, PaperBroker
from quant_engine.paper.journal import Journal
from quant_engine.paper.service import Executor
from quant_engine.paper.worker import origin

NOW = datetime(2026, 11, 27, 10, 10, 30, tzinfo=ET)


def context():
    state = initial_state()
    state.paused = False
    state.portfolios[0].paused = False
    state.strategies = [Strategy(id='test-strategy', name='Bullish Opening Range Breakout (ORB)',
        portfolio='day', thesis='Isolated test fixture', stage='paper', enabled=True,
        evidence='manufactured test evidence', held_out_trades=40, trials=1, costs_modeled=True, approved_by='tester')]
    return {'owner': 'test-owner', 'version': 7, 'state': state.model_dump(mode='json'),
        'trial': {'id': 'test-run', 'payload': {'request': {'strategy_id': 'test-strategy', 'template': 'orb_bull',
            'parameters': {}}, 'dataset': {'kind': 'historical', 'symbol': 'SPY'}, 'implementation_sha256': implementation_hash()}},
        'result': {'id': 'test-run', 'payload': {'status': 'completed', 'report': {
            'dataset': {'kind': 'historical', 'calendar_verified': True},
            'holdout': {'metrics': {'trades': 40, 'net_pnl': '10', 'expectancy': '.25', 'max_bar_close_drawdown_pct': '1'}}}}}}


class Broker:
    identity = 'fake-credential-fingerprint'
    def __init__(self):
        self.account_data = {'id': 'fake-paper-account', 'equity': '10000', 'last_equity': '10000',
                             'status': 'ACTIVE', 'account_blocked': False, 'trading_blocked': False}
        self.position_rows = []
        self.rows = {}
        self.writes = []
        self.cancel_calls = []
        self.fail_after_write = False
        self.now = NOW

    def account(self):
        return deepcopy(self.account_data)

    def positions(self):
        return deepcopy(self.position_rows)

    def orders(self):
        return [deepcopy(r) for r in self.rows.values() if r['status'] not in ('filled', 'canceled', 'rejected')]

    def clock(self):
        return {'is_open': True, 'timestamp': self.now.isoformat()}

    def order(self, id):
        row = next((r for r in self.rows.values() if r.get('client_order_id') == id), None)
        if not row:
            return None
        row = deepcopy(row)
        if row.get('order_class') == 'bracket':
            row['legs'] = [deepcopy(self.rows[k]) for k in ('stop', 'target') if k in self.rows]
        return row

    def submit(self, body):
        self.writes.append(deepcopy(body))
        id = body['client_order_id']
        row = deepcopy(body) | {'id': id, 'status': 'new', 'filled_qty': '0', 'filled_avg_price': None}
        self.rows[id] = row
        if self.fail_after_write:
            raise BrokerError('simulated timeout after acceptance')
        return row

    def cancel(self, id):
        self.cancel_calls.append(id)
        self.rows[id]['status'] = 'canceled'

    def fill_entry(self):
        parent = next(r for r in self.rows.values() if r.get('order_class') == 'bracket')
        parent.update(status='filled', filled_qty='1', filled_avg_price=parent['limit_price'])
        self.position_rows = [{'symbol': 'SPY', 'qty': '1'}]
        for name, fields in [('stop', {'stop_price': parent['stop_loss']['stop_price']}),
                             ('target', {'limit_price': parent['take_profit']['limit_price']})]:
            self.rows[name] = {'id': name, 'client_order_id': name, 'symbol': 'SPY', 'qty': '1',
                              'side': 'sell', 'status': 'new', 'filled_qty': '0', **fields}

    def fill_exit(self, name='target'):
        self.rows[name].update(status='filled', filled_qty='1')
        for row in self.rows.values():
            if row['status'] == 'new':
                row['status'] = 'canceled'
        self.position_rows = []


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    c, b, j = context(), Broker(), Journal(tmp_path)
    market = {'status': 'ready', 'source': 'fake IEX fixture', 'last_bar_at': NOW.isoformat()}
    bar = SimpleNamespace(c=Decimal('100'), session_close=NOW.replace(hour=13, minute=0, second=0))
    executor = Executor(j, b, lambda: deepcopy(c), {}, clock=lambda: b.now,
                        market=lambda *args: (market, [bar]))
    monkeypatch.setattr('quant_engine.paper.service.signals', lambda *args: [True])
    plan = executor.prepare('10000')
    executor.approve(plan['approval_hash'], 'Test operator')
    return executor, b, j, c


def test_complete_lifecycle_and_daily_cap(pilot):
    e, b, j, _ = pilot
    assert e.cycle()['status'] == 'submitted_pending_reconciliation'
    assert len(b.writes) == 1 and b.writes[0]['order_class'] == 'bracket'
    assert b.writes[0]['qty'] == '1'
    assert e.risk.store.read().open_risk > 0
    b.fill_entry()
    assert e.cycle()['status'] == 'protected_position'
    b.fill_exit()
    assert e.cycle()['status'] == 'reconciled_flat'
    assert e.risk.store.read().open_risk == 0
    assert e.cycle()['status'] == 'daily_cap'
    assert j.intents()[0]['broker_order']['legs'][1]['filled_qty'] == '1'


def test_timeout_after_acceptance_is_reconciled_without_resubmission(pilot):
    e, b, j, c = pilot
    b.fail_after_write = True
    with pytest.raises(BrokerError):
        e.cycle()
    b.fail_after_write = False
    restarted = Executor(Journal(j.directory), b, lambda: deepcopy(c), {}, clock=lambda: b.now)
    assert restarted.cycle()['status'] == 'entry_pending'
    assert len(b.writes) == 1
    b.rows.clear()
    assert restarted.cycle()['status'] == 'uncertain_submission'
    assert len(b.writes) == 1 and e.risk.store.read().open_risk > 0


def test_concurrent_workers_share_durable_claim(pilot):
    e, b, j, c = pilot
    other = Executor(Journal(j.directory), b, lambda: deepcopy(c), {}, clock=lambda: b.now, market=e.market)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda worker: worker.cycle(), [e, other]))
    assert len(b.writes) == 1
    assert {r['status'] for r in results} == {'submitted_pending_reconciliation', 'entry_pending'}


@pytest.mark.parametrize('change', ['pause', 'version', 'owner', 'week', 'broker_block', 'external_position', 'account'])
def test_entry_gates_fail_closed(pilot, change):
    e, b, _, c = pilot
    if change == 'pause': c['state']['paused'] = True
    if change == 'version': c['version'] += 1
    if change == 'owner': c['owner'] = 'another-owner'
    if change == 'week': b.now += timedelta(days=7)
    if change == 'broker_block': b.account_data['trading_blocked'] = True
    if change == 'external_position': b.position_rows = [{'symbol': 'QQQ', 'qty': '2'}]
    if change == 'account': b.account_data['id'] = 'another-account'
    assert e.cycle()['status'] == 'blocked'
    assert not b.writes


def test_risk_loss_blocks_entry(pilot):
    e, b, j, _ = pilot
    b.account_data['equity'] = '9900'
    assert e.cycle()['status'] == 'risk_rejected'
    assert not b.writes and j.intents()[0]['phase'] == 'closed'


@pytest.mark.parametrize('cause', ['kill', 'stop', 'session', 'missing_protection', 'risk_unavailable'])
def test_protective_close_ignores_entry_gates(pilot, cause):
    e, b, j, c = pilot
    e.cycle()
    b.fill_entry()
    c['state']['paused'] = True
    if cause == 'kill': e.risk.engage_kill_switch('Test kill switch', 'tester')
    if cause == 'stop': j.meta('stop_entries', True)
    if cause == 'session': b.now = NOW.replace(hour=12, minute=56)
    if cause == 'missing_protection': b.rows['stop']['status'] = 'rejected'
    if cause == 'risk_unavailable':
        e.risk.store.path.write_text('corrupt')
        j.meta('stop_entries', True)
    assert e.cycle()['status'] == 'protective_close_submitted'
    assert len(b.writes) == 2 and b.writes[1]['side'] == 'sell' and b.writes[1]['qty'] == '1'
    assert e.cycle()['status'] == 'closing_waiting_for_order_acknowledgements'
    assert len(b.writes) == 2


def test_pending_entry_canceled_on_configuration_change(pilot):
    e, b, _, c = pilot
    e.cycle()
    c['state']['paused'] = True
    assert e.cycle()['status'] == 'closing_waiting_for_parent_terminal'
    assert e.cycle()['status'] == 'reconciled_flat'
    assert len(b.writes) == 1


def test_cancel_fill_race_cannot_submit_duplicate_close(pilot):
    e, b, j, _ = pilot
    e.cycle()
    b.fill_entry()
    j.meta('stop_entries', True)
    original = b.cancel
    def cancel(id):
        original(id)
        b.fill_exit('target')
    b.cancel = cancel
    # Snapshot precedes cancellation: first poll waits for refreshed fill evidence.
    assert e.cycle()['status'] == 'awaiting_position_or_exit_evidence'
    assert e.cycle()['status'] == 'reconciled_flat'
    assert len(b.writes) == 1


def test_dashboard_outage_preserves_protection_and_allows_session_exit(pilot):
    e, b, _, _ = pilot
    e.cycle()
    b.fill_entry()
    e.context = lambda: (_ for _ in ()).throw(ConnectionError())
    assert e.cycle()['status'] == 'protected_position'
    b.now = NOW.replace(hour=12, minute=56)
    assert e.cycle()['status'] == 'protective_close_submitted'


def test_flat_position_lag_does_not_release_risk(pilot):
    e, b, _, _ = pilot
    e.cycle()
    b.fill_entry()
    b.position_rows = []
    b.rows['stop']['status'] = 'canceled'
    b.rows['target']['status'] = 'canceled'
    assert e.cycle()['status'] == 'awaiting_position_or_exit_evidence'
    assert e.risk.store.read().open_risk > 0


def test_prepare_rejects_insufficient_evidence_and_wrong_hash(pilot):
    e, _, _, c = pilot
    with pytest.raises(ValueError): e.approve('wrong', 'tester')
    c['trial']['payload']['dataset']['kind'] = 'synthetic'
    with pytest.raises(ValueError): e.prepare('10000')


def test_broker_adapter_pins_host_disables_writes_and_never_follows_redirects():
    requests = []
    def handle(request):
        requests.append(request)
        return httpx.Response(302, headers={'location': 'https://api.alpaca.markets/v2/account'})
    broker = PaperBroker('fake', 'fake', client=httpx.Client(transport=httpx.MockTransport(handle)))
    with pytest.raises(BrokerError): broker.submit({'qty': '1'})
    assert not requests
    with pytest.raises(BrokerError): broker.account()
    assert len(requests) == 1 and requests[0].url.host == 'paper-api.alpaca.markets'


def test_lookup_only_treats_404_as_absent():
    for status in (401, 403, 429, 500):
        broker = PaperBroker('fake', 'fake', client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(status))))
        with pytest.raises(BrokerError): broker.order('test')
    broker = PaperBroker('fake', 'fake', client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404))))
    assert broker.order('test') is None


def test_context_endpoint_authentication(tmp_path):
    client = TestClient(create_app(SQLiteStore(tmp_path / 'dashboard.sqlite'), {'QE_LOCAL_TOKEN': 'x' * 40}))
    assert client.get('/api/research/runs/missing/paper-context').status_code == 401
    client.headers['Authorization'] = 'Bearer ' + 'x' * 40
    assert client.get('/api/research/runs/missing/paper-context').status_code == 404


@pytest.mark.parametrize('url', ['http://example.com', 'https://user:secret@example.com', 'https://example.com/path', 'https://example.com?token=x'])
def test_worker_origin_rejects_unsafe_targets(url):
    with pytest.raises(ValueError): origin(url)


def test_account_summary_outage_does_not_block_exit(pilot):
    e, b, j, _ = pilot
    e.cycle()
    b.fill_entry()
    j.meta('stop_entries', True)
    b.account = lambda: (_ for _ in ()).throw(BrokerError('fake account outage'))
    assert e.cycle()['status'] == 'protective_close_submitted'


def test_both_bracket_legs_fill_reversal_is_closed(pilot):
    e, b, _, _ = pilot
    e.cycle()
    b.fill_entry()
    b.rows['stop'].update(status='filled', filled_qty='1')
    b.rows['target'].update(status='filled', filled_qty='1')
    b.position_rows = [{'symbol': 'SPY', 'qty': '-1'}]
    assert e.cycle()['status'] == 'protective_close_submitted'
    assert b.writes[-1]['side'] == 'buy' and b.writes[-1]['qty'] == '1'


def test_credential_rotation_requires_review(pilot):
    e, b, _, _ = pilot
    b.identity = 'another-credential-fingerprint'
    assert e.cycle()['status'] == 'blocked'
    assert not b.writes


def test_report_authentication_idempotency_staleness_and_scope(tmp_path):
    db = SQLiteStore(tmp_path / 'dashboard.sqlite')
    client = TestClient(create_app(db, {'QE_LOCAL_TOKEN': 'x' * 40}))
    payload = {'id': str(uuid4()), 'configuration_version': 0, 'status': 'protected_position',
               'detail': 'Fake paper test report', 'observed_at': datetime.now(timezone.utc).isoformat()}
    path = '/api/terminal/paper-worker/report'
    assert client.post(path, json=payload).status_code == 401
    client.headers['Authorization'] = 'Bearer ' + 'x' * 40
    assert client.post(path, json=payload).json()['execution_authorized'] is False
    assert client.post(path, json=payload).status_code == 200
    assert client.post(path, json={**payload, 'status': 'paused'}).status_code == 409
    status = client.get('/api/terminal/overview').json()['execution']
    assert status['status'] == 'worker_report_received' and status['acknowledged_version'] == 0
    store = TerminalStore(db)
    assert execution_status(store, ('other-owner', ''), 0)['status'] == 'disconnected'
    assert execution_status(store, ('local-operator', ''), 0, datetime.now(timezone.utc) + timedelta(minutes=2))['status'] == 'worker_report_stale'
    assert execution_status(store, ('local-operator', ''), 1)['acknowledged_version'] is None
    assert client.post(path, json={**payload, 'id': str(uuid4()), 'observed_at': NOW.isoformat()}).status_code == 422


def process_cycle(directory, output):
    b = Broker()
    original = b.submit
    def submit(body):
        output.put(body['client_order_id'])
        return original(body)
    b.submit = submit
    service.signals = lambda *args: [True]
    bar = SimpleNamespace(c=Decimal('100'), session_close=NOW.replace(hour=13, minute=0))
    e = Executor(Journal(directory), b, context, {}, clock=lambda: NOW,
                 market=lambda *args: ({'status': 'ready', 'source': 'fake', 'last_bar_at': NOW.isoformat()}, [bar]))
    e.cycle()


def test_separate_processes_do_not_duplicate_submission(pilot):
    e, b, j, _ = pilot
    ctx = multiprocessing.get_context('fork')
    output = ctx.Queue()
    processes = [ctx.Process(target=process_cycle, args=(str(j.directory), output)) for _ in range(3)]
    for process in processes: process.start()
    for process in processes:
        process.join(10)
        assert process.exitcode == 0
    assert output.get(timeout=2).startswith('qe-')
    with pytest.raises(queue.Empty): output.get(timeout=.1)
    assert len(j.intents()) == 1


def test_short_entry_bracket_and_buy_to_cover(pilot):
    e, b, j, c = pilot
    c['state']['strategies'][0]['name'] = 'Bearish Opening Range Breakdown (ORB)'
    c['trial']['payload']['request']['template'] = 'orb_bear'
    # Use the catalog name rather than assuming a human-facing label.
    c['state']['strategies'][0]['name'] = service.TEMPLATES['orb_bear']
    plan = e.prepare('10000')
    e.approve(plan['approval_hash'], 'Test operator')
    e.cycle()
    assert b.writes[0]['side'] == 'sell'
    assert Decimal(b.writes[0]['stop_loss']['stop_price']) > Decimal(b.writes[0]['limit_price'])
    b.fill_entry()
    b.position_rows[0]['qty'] = '-1'
    for key in ('stop', 'target'): b.rows[key]['side'] = 'buy'
    assert e.cycle()['status'] == 'protected_position'
    j.meta('stop_entries', True)
    assert e.cycle()['status'] == 'protective_close_submitted'
    assert b.writes[-1]['side'] == 'buy'


def test_rejected_exit_is_visible_and_never_retried(pilot):
    e, b, j, _ = pilot
    e.cycle()
    b.fill_entry()
    j.meta('stop_entries', True)
    e.cycle()
    b.rows[b.writes[-1]['client_order_id']]['status'] = 'rejected'
    assert e.cycle()['status'] == 'manual_review'
    assert len(b.writes) == 2


def test_exit_reconciliation_is_idempotent_after_journal_failure(pilot):
    e, b, j, _ = pilot
    e.cycle()
    b.fill_entry()
    b.fill_exit()
    original = j.save
    def fail(row):
        if row['phase'] == 'closed': raise OSError('simulated disk error')
        original(row)
    j.save = fail
    with pytest.raises(OSError): e.cycle()
    assert not e.risk.store.read().positions
    j.save = original
    assert e.cycle()['status'] == 'reconciled_flat'
    assert not e.risk.store.read().positions and len(b.writes) == 1


def test_no_network_write_when_journal_fails_before_submission(pilot):
    e, b, j, _ = pilot
    original = j.save
    def fail(row):
        if row['phase'] == 'submitting': raise OSError('simulated disk error')
        original(row)
    j.save = fail
    with pytest.raises(OSError): e.cycle()
    assert not b.writes
    j.save = original
    assert e.cycle()['status'] == 'recovered_unsent_intent'
    assert not e.risk.store.read().positions


@pytest.mark.parametrize('stale', [False, True])
def test_closed_exchange_keeps_broker_protection(pilot, stale):
    e, b, j, _ = pilot
    e.cycle()
    b.fill_entry()
    j.meta('stop_entries', True)
    b.clock = lambda: {'is_open': stale, 'timestamp': (NOW - timedelta(minutes=2) if stale else NOW).isoformat()}
    assert e.cycle()['status'] == 'awaiting_open_session'
    assert not b.cancel_calls and len(b.writes) == 1


def test_altered_bracket_is_not_reported_as_protected(pilot):
    e, b, _, _ = pilot
    e.cycle()
    b.fill_entry()
    b.rows['stop']['stop_price'] = '1'
    assert e.cycle()['status'] == 'protective_close_submitted'


def test_position_before_parent_fill_ack_requests_protection(pilot):
    e, b, _, _ = pilot
    e.cycle()
    b.position_rows = [{'symbol': 'SPY', 'qty': '1'}]
    assert e.cycle()['status'] == 'closing_waiting_for_parent_terminal'
    assert b.cancel_calls
