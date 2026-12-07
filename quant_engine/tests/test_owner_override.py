"""Owner-approved PAPER-only gate override: allowlist, bounds, audit trail, and unchanged gates."""
import ast
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
import logging
import inspect
from uuid import uuid4

import pytest

from quant_engine import owner_override
from quant_engine.backtesting.data import Bar, ET, csv_text, dataset_payload
from quant_engine.dashboard.domain import Command, State, Strategy, initial_state, transition
from quant_engine.dashboard.store import SQLiteStore
from quant_engine.owner_override import ALLOWLIST, Waiver, evaluate
from quant_engine.paper import broker as paper_broker
from quant_engine.paper.journal import Journal
from quant_engine.paper.service import Executor, qualified
from quant_engine.research_queue.service import Idea, QueueService, gates
from quant_engine.tests import test_paper_execution as pilot_fixtures
from quant_engine.tests.test_research_queue import WHO

NOW = pilot_fixtures.NOW
SPY_BEAR = {'trades': 32, 'net_pnl': '212.337543', 'expectancy': '6.635548', 'max_bar_close_drawdown_pct': '2.333148'}
QQQ_BEAR = {'trades': 22, 'net_pnl': '459.856938', 'expectancy': '20.902588', 'max_bar_close_drawdown_pct': '1.655098'}
DRAWDOWN = 'Held-out bar-close drawdown exceeds the 2% research gate'
FEW = 'At least 30 held-out trades are required'
REUSED = 'Held-out period was already reserved or observed; fresh validation evidence is required'


def pilot_context(symbol, template, metrics, name):
    c = pilot_fixtures.context()
    c['state']['strategies'][0]['name'] = name
    c['trial']['payload']['request']['template'] = template
    c['trial']['payload']['dataset']['symbol'] = symbol
    c['result']['payload']['report']['holdout']['metrics'] = deepcopy(metrics)
    c['state']['strategies'][0]['held_out_trades'] = metrics['trades']
    return c


def test_allowlist_is_exactly_the_two_named_pairs_and_paper_only():
    assert [(w.symbol, w.template) for w in ALLOWLIST] == [('SPY', 'orb_bear'), ('QQQ', 'vwap_bear')]
    assert owner_override.SCOPE == 'PAPER'
    assert all(w.approved_by == 'Nick Mignogna' and w.approved_on == '2026-12-06' for w in ALLOWLIST)


def test_override_module_cannot_reach_a_broker_or_enable_live_trading():
    tree = ast.parse(inspect.getsource(owner_override))
    imported = {n.module if isinstance(n, ast.ImportFrom) else a.name for n in ast.walk(tree)
                if isinstance(n, (ast.Import, ast.ImportFrom)) for a in getattr(n, 'names', [None])}
    assert imported <= {'dataclasses', 'decimal', 'logging'}
    assert paper_broker.PAPER_ALPACA_URL == 'https://paper-api.alpaca.markets'
    assert State.model_fields['execution'].annotation.__args__ == ('PAPER',)


def test_spy_orb_bear_and_qqq_vwap_bear_pass_with_audit_record():
    spy = evaluate('SPY', 'orb_bear', SPY_BEAR, [DRAWDOWN, REUSED], 'run-1')
    assert spy['applied'] and spy['scope'] == 'PAPER' and spy['gate_failed']
    assert spy['gate_failures'] == [DRAWDOWN, REUSED] and spy['approved_on'] == '2026-12-06'
    qqq = evaluate('QQQ', 'vwap_bear', QQQ_BEAR, [FEW, 'Fewer than 30 held-out trades', REUSED])
    assert qqq['applied'] and qqq['waived'] == qqq['gate_failures']


@pytest.mark.parametrize('symbol,template', [
    ('SPY', 'orb_bull'), ('SPY', 'vwap_bear'), ('QQQ', 'orb_bear'), ('QQQ', 'vwap_bull'), ('IWM', 'orb_bear'), ('SPY', 'wick_orb')])
def test_everything_else_is_untouched(symbol, template):
    assert evaluate(symbol, template, SPY_BEAR, [DRAWDOWN]) is None


def test_no_failed_gate_means_no_override_record():
    assert evaluate('SPY', 'orb_bear', SPY_BEAR, []) is None


@pytest.mark.parametrize('reason', [
    'Synthetic data is not research qualification evidence', 'Session calendar is not independently verified',
    'Held-out net profit after modeled costs must be positive', 'Held-out expectancy must be positive',
    'Research implementation changed; rerun backtest', 'Human paper approval has not been recorded'])
def test_non_waivable_failures_still_block(reason):
    record = evaluate('SPY', 'orb_bear', SPY_BEAR, [DRAWDOWN, reason])
    assert not record['applied'] and reason in record['blocking_reasons'] and record['waived'] == []


def test_bounds_cannot_be_exceeded():
    assert not evaluate('SPY', 'orb_bear', SPY_BEAR | {'max_bar_close_drawdown_pct': '3.01'}, [DRAWDOWN])['applied']
    assert not evaluate('QQQ', 'vwap_bear', QQQ_BEAR | {'trades': 19}, [FEW])['applied']
    assert not evaluate('QQQ', 'vwap_bear', QQQ_BEAR | {'max_bar_close_drawdown_pct': '2.01'}, [FEW])['applied']
    assert not evaluate('SPY', 'orb_bear', SPY_BEAR | {'net_pnl': '0'}, [DRAWDOWN])['applied']
    assert not evaluate('SPY', 'orb_bear', SPY_BEAR | {'expectancy': None}, [DRAWDOWN])['applied']
    assert not evaluate('SPY', 'orb_bear', SPY_BEAR | {'trades': 29}, [DRAWDOWN])['applied']


def test_research_gate_function_itself_is_unchanged_for_the_waived_pairs():
    report = {'dataset': {'kind': 'historical', 'calendar_verified': True}, 'holdout': {'metrics': SPY_BEAR}}
    assert gates(report) == [DRAWDOWN]
    report['holdout']['metrics'] = QQQ_BEAR
    assert gates(report) == [FEW]
    assert gates(report, True)[-1] == REUSED


def test_paper_pilot_prepare_accepts_allowlisted_pair_and_records_override(tmp_path, caplog):
    c = pilot_context('SPY', 'orb_bear', SPY_BEAR, 'Bearish Opening Range Breakout (ORB)')
    with pytest.raises(ValueError):
        qualified(pilot_context('SPY', 'orb_bull', SPY_BEAR, 'Bullish Opening Range Breakout (ORB)'), NOW)
    broker, journal = pilot_fixtures.Broker(), Journal(tmp_path)
    executor = Executor(journal, broker, lambda: deepcopy(c), {}, clock=lambda: broker.now)
    with caplog.at_level(logging.WARNING, logger='quant_engine.owner_override'):
        plan = executor.prepare('10000')
    assert plan['plan']['owner_override']['applied'] and plan['plan']['owner_override']['scope'] == 'PAPER'
    assert plan['plan']['max_qty'] == 1 and plan['plan']['max_entries_per_day'] == 1
    assert any('OWNER OVERRIDE PAPER SPY orb_bear APPLIED' in r.message for r in caplog.records)
    with journal.connect() as db:
        assert ('owner_override',) in db.execute('SELECT kind FROM events').fetchall()
    assert broker.writes == []


def test_paper_pilot_still_requires_promotion_enable_and_switches(tmp_path):
    c = pilot_context('QQQ', 'vwap_bear', QQQ_BEAR, 'Bearish VWAP Pullback')
    broker = pilot_fixtures.Broker()
    for field, value in [('stage', 'validated'), ('enabled', False)]:
        d = deepcopy(c)
        d['state']['strategies'][0][field] = value
        with pytest.raises(ValueError):
            Executor(Journal(tmp_path / field), broker, lambda d=d: deepcopy(d), {}, clock=lambda: broker.now).prepare('10000')
    d = deepcopy(c)
    d['state']['paused'] = True
    with pytest.raises(ValueError, match='paused'):
        Executor(Journal(tmp_path / 'p'), broker, lambda: deepcopy(d), {}, clock=lambda: broker.now).prepare('10000')
    d = deepcopy(c)
    d['trial']['payload']['implementation_sha256'] = 'changed'
    with pytest.raises(ValueError, match='implementation changed'):
        Executor(Journal(tmp_path / 'i'), broker, lambda: deepcopy(d), {}, clock=lambda: broker.now).prepare('10000')


def test_non_allowlisted_pair_with_the_same_numbers_is_still_refused(tmp_path):
    c = pilot_context('QQQ', 'orb_bear', QQQ_BEAR, 'Bearish Opening Range Breakout (ORB)')
    broker = pilot_fixtures.Broker()
    with pytest.raises(ValueError, match='30 held-out'):
        Executor(Journal(tmp_path), broker, lambda: deepcopy(c), {}, clock=lambda: broker.now).prepare('10000')


def test_dashboard_stage_rule_follows_the_override_and_cannot_be_set_by_command():
    state = initial_state()
    override = {'scope': 'PAPER', 'symbol': 'QQQ', 'template': 'vwap_bear', 'approved_by': 'Nick Mignogna',
                'approved_on': '2026-12-06', 'run_id': 'r', 'gate_failures': [FEW], 'waived': [FEW], 'min_trades': 20,
                'max_drawdown_pct': '2', 'metrics': {'trades': '22'}, 'note': ''}
    state.strategies = [Strategy(id='a', name='Bearish VWAP Pullback', portfolio='day', thesis='t', stage='backtested',
                                 evidence='e', trials=1, costs_modeled=True, held_out_trades=22, owner_override=override),
                        Strategy(id='b', name='Bearish VWAP Pullback', portfolio='day', thesis='t', stage='backtested',
                                 evidence='e', trials=1, costs_modeled=True, held_out_trades=22)]
    now = datetime(2026, 12, 7, 9, 0, tzinfo=ET)
    ok = transition(state, Command(version=0, action='strategy', target='a', reason='reviewed',
                                   values={'stage': 'validated'}), 'Nick', now)
    assert ok.strategies[0].stage == 'validated' and ok.strategies[0].owner_override.scope == 'PAPER'
    with pytest.raises(ValueError, match='At least 30'):
        transition(state, Command(version=0, action='strategy', target='b', reason='reviewed',
                                  values={'stage': 'validated'}), 'Nick', now)
    with pytest.raises(ValueError):
        transition(state, Command(version=0, action='strategy', target='b', reason='sneak',
                                  values={'owner_override': override}), 'Nick', now)
    with pytest.raises(ValueError):
        transition(ok, Command(version=0, action='strategy', target='a', reason='short',
                               values={'stage': 'paper', 'held_out_trades': 19}), 'Nick', now)


def trending_dataset(svc):
    bars, day = [], datetime(2024, 1, 2, 9, 30, tzinfo=ET)
    for _ in range(100):
        while day.weekday() > 4:
            day += timedelta(days=1)
        for i in range(78):
            p = Decimal('100') + Decimal(i) * Decimal('.1')
            bars.append(Bar(day + timedelta(minutes=5 * i), p, p + Decimal('.12'), p - Decimal('.02'), p + Decimal('.1'),
                            Decimal(10000), day.replace(hour=16, minute=0)))
        day += timedelta(days=1)
    id, payload = dataset_payload(csv_text(bars), 'SPY', 'Test-only provider fixture', 'historical', calendar_verified=True)
    svc.research.append(*WHO, 'dataset', id, payload)


def test_research_completion_records_override_but_never_promotes(tmp_path, monkeypatch, caplog):
    db = SQLiteStore(tmp_path / 'q.sqlite')
    svc = QueueService(db, {})
    trending_dataset(svc)
    svc.enqueue(WHO, Idea(request_id=uuid4(), text='Bullish SPY opening range breakout'))
    first = svc.next(WHO)
    assert first['result']['owner_override'] is None and first['result']['stage'] == 'validated'
    # Same pair again: the held-out period is now reused, so the gate fails. Allowlist the fixture pair.
    monkeypatch.setattr(owner_override, 'ALLOWLIST', (Waiver('SPY', 'orb_bull', 'Nick Mignogna', '2026-12-06', 30, Decimal('2'), 'fixture'),))
    svc.enqueue(WHO, Idea(request_id=uuid4(), text='Bullish SPY opening range breakout'))
    with caplog.at_level(logging.WARNING, logger='quant_engine.owner_override'):
        second = svc.next(WHO)
    result = second['result']
    assert result['stage'] == 'backtested'
    assert result['owner_override']['applied'] and result['validation_reasons']
    assert result['paper_approved'] is False
    state, _ = db.read(*WHO)
    held = [s for s in state.strategies if s.owner_override]
    assert len(held) == 1 and held[0].stage == 'backtested' and not held[0].enabled and held[0].approved_by is None
    assert held[0].owner_override.gate_failures == result['validation_reasons'] and state.paused
    assert any('OWNER OVERRIDE PAPER SPY orb_bull APPLIED' in r.message for r in caplog.records)
