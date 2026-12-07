"""Bounded execution pilot: one share, one intent per NY day, dedicated account.

Order submission intent is committed BEFORE the network request. Uncertain writes
are looked up by client ID and never blindly resubmitted. Broker-held brackets
remain in place across entry pauses, expired dashboard sessions and worker stops.
"""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from quant_engine.backtesting.data import ET
from quant_engine.backtesting.engine import TEMPLATES, signals
from quant_engine.backtesting.models import Parameters
from quant_engine.dashboard.domain import State, eligibility
from quant_engine.owner_override import evaluate as owner_override, log as log_override
from quant_engine.paper.auth import TokenRenewalError
from quant_engine.research_queue.service import gates
from quant_engine.risk.config import RiskConfig, to_decimal
from quant_engine.risk.engine import RiskEngine
from quant_engine.risk.models import AccountSnapshot, EntryRequest, ExitRequest
from quant_engine.risk.state import FileStateStore
from quant_engine.shadow.agents import market_agent, research_agent

TERMINAL = {'filled', 'canceled', 'expired', 'rejected'}
ACTIVE = {'new', 'accepted', 'pending_new', 'held', 'partially_filled'}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def number(value):
    return to_decimal(value, 'broker number')


def instant(value):
    value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('Timezone required')
    return value


def week(now):
    year, value, _ = now.astimezone(ET).isocalendar()
    return f'{year}-W{value:02d}'


def qualified(context, now):
    return qualify(context, now)[0]


def qualify(context, now):
    state = State.model_validate(context['state'])
    trial, result = context['trial'], context['result']
    if result['payload'].get('status') != 'completed':
        raise ValueError('Completed research required')
    request = trial['payload']['request']
    strategy = next(s for s in state.strategies if s.id == request['strategy_id'])
    template = request['template']
    symbol = trial['payload']['dataset']['symbol']
    if strategy.portfolio != 'day' or strategy.name != TEMPLATES.get(template) or symbol not in ('SPY', 'QQQ'):
        raise ValueError('Only matching day-portfolio SPY/QQQ ORB/VWAP research is supported')
    evidence = research_agent(trial, result, strategy)
    reasons = evidence['reasons'] + gates(result['payload']['report'])
    waiver = owner_override(symbol, template, result['payload']['report']['holdout']['metrics'], reasons, trial['id'])
    if waiver and waiver['applied']:
        reasons = []
    elif waiver:
        reasons += ['Owner override not applicable: ' + '; '.join(waiver['blocking_reasons'])]
    reasons += eligibility(state, strategy, now)['reasons']
    if reasons:
        raise ValueError('; '.join(reasons))
    return (state, strategy, template, symbol, Parameters.model_validate(request['parameters'])), waiver


class Executor:
    def __init__(self, journal, broker, context, config, clock=None, market=None):
        self.journal, self.broker, self.context, self.config = journal, broker, context, config
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.market = market or market_agent
        self.risk = RiskEngine(RiskConfig(), FileStateStore(journal.directory / 'risk.json'), self.clock)

    def prepare(self, week_start_equity):
        with self.journal.locked():
            context = self.context()
            (_, strategy, template, symbol, _), waiver = qualify(context, self.clock())
            account = self.broker.account()
            if self.broker.positions() or self.broker.orders():
                raise ValueError('Activation requires a dedicated, flat paper account with no open orders')
            baseline = number(week_start_equity)
            if baseline <= 0 or baseline < number(account['equity']):
                raise ValueError('Supply verified week-start equity, at least current equity; deposits require review')
            binding = {'account': account['id'], 'owner': context['owner'], 'credentials_hash': self.broker.identity}
            old = self.journal.meta('binding')
            if old is not None and old != binding:
                raise ValueError('Journal belongs to a different account or dashboard owner')
            if any(r['phase'] != 'closed' for r in self.journal.intents()):
                raise ValueError('Resolve existing execution intents before reactivation')
            if self.risk.store.read().positions:
                raise ValueError('Risk reservations need reconciliation before reactivation')
            plan = {'binding': binding, 'context_hash': digest(context), 'version': context['version'],
                    'run_id': context['trial']['id'], 'strategy_id': strategy.id, 'portfolio': 'day',
                    'template': template, 'symbol': symbol, 'week': week(self.clock()),
                    'week_start_equity': str(baseline), 'max_qty': 1, 'max_entries_per_day': 1,
                    'risk_limits': self.risk.config.public_view()}
            if waiver:
                log_override(waiver, 'paper prepare ' + plan['run_id'])
                plan['owner_override'] = waiver
                self.journal.event('owner_override', waiver)
            self.journal.meta('binding', binding)
            self.journal.meta('plan', plan)
            return {'plan': plan, 'approval_hash': digest(plan)}

    def approve(self, approval_hash, actor):
        with self.journal.locked():
            plan = self.journal.meta('plan')
            if not plan or digest(plan) != approval_hash or not actor.strip():
                raise ValueError('Review the prepared plan and provide its exact hash and your name')
            approval = {'plan': plan, 'actor': actor.strip(), 'at': self.clock().isoformat()}
            self.journal.meta('approval', approval)
            self.journal.event('approval', approval)

    def cycle(self):
        with self.journal.locked():
            result = self._cycle()
            self.journal.event('cycle', result)
            return result

    def _cycle(self):
        approval = self.journal.meta('approval')
        if not approval:
            return {'status': 'not_activated'}
        plan = approval['plan']
        now = self.clock()
        if self.broker.identity != plan['binding']['credentials_hash']:
            return {'status': 'blocked', 'reason': 'Paper credentials changed; review account binding'}
        # Known orders can still be protected if the account summary is unavailable.
        for row in self.journal.intents():
            if row['phase'] != 'closed':
                return self.reconcile(row, now)
        account = self.broker.account()
        if account['id'] != plan['binding']['account']:
            return {'status': 'blocked', 'reason': 'Paper account does not match approval'}
        if self.broker.positions() or self.broker.orders():
            return {'status': 'blocked', 'reason': 'Unmanaged paper positions or orders'}
        if self.risk.store.read().positions:
            return {'status': 'blocked', 'reason': 'Unreconciled risk reservations'}
        if self.journal.meta('stop_entries'):
            return {'status': 'paused', 'reason': 'Local entry pause'}
        try:
            context = self.context()
        except TokenRenewalError as exc:
            return {'status': 'blocked', 'reason': str(exc)}
        if digest(context) != plan['context_hash']:
            return {'status': 'blocked', 'reason': 'Configuration/research changed; review a new activation plan'}
        if week(now) != plan['week']:
            return {'status': 'blocked', 'reason': 'Weekly equity baseline and activation need renewal'}
        _, strategy, template, symbol, params = qualified(context, now)
        day = now.astimezone(ET).date().isoformat()
        if any(r['day'] == day for r in self.journal.intents()):
            return {'status': 'daily_cap', 'reason': 'One attempted entry per NY day'}
        if account.get('status') != 'ACTIVE' or account.get('trading_blocked') is not False or account.get('account_blocked') is not False:
            return {'status': 'blocked', 'reason': 'Account is not explicitly available for trading'}
        market, bars = self.market(symbol, self.config, now)
        if market['status'] != 'ready' or not bars:
            return {'status': 'no_entry', 'reason': market['status']}
        if now >= bars[-1].session_close - timedelta(minutes=30) or not signals(bars, template, params)[-1]:
            return {'status': 'no_signal_or_entry_cutoff'}
        price = bars[-1].c.quantize(Decimal('.01'))
        direction = Decimal(1) if template.endswith('bull') else Decimal(-1)
        stop = (price - direction * price * params.stop_pct / 100).quantize(Decimal('.01'))
        target = (price + direction * abs(price - stop) * params.target_r).quantize(Decimal('.01'))
        if min(price, stop, target) <= 0 or abs(price - stop) < Decimal('.01'):
            return {'status': 'blocked', 'reason': 'Invalid bracket prices'}
        # Refresh authorization and account immediately before reservation/submission.
        try:
            fresh_context = self.context()
        except TokenRenewalError as exc:
            return {'status': 'blocked', 'reason': str(exc)}
        if digest(fresh_context) != plan['context_hash']:
            return {'status': 'blocked', 'reason': 'Configuration changed during evaluation'}
        account = self.broker.account()
        if (account['id'] != plan['binding']['account'] or account.get('status') != 'ACTIVE'
                or account.get('trading_blocked') is not False or account.get('account_blocked') is not False
                or self.broker.positions() or self.broker.orders()):
            return {'status': 'blocked', 'reason': 'Account changed during evaluation'}
        clock = self.broker.clock()
        stamp = instant(clock['timestamp'])
        if clock.get('is_open') is not True or abs((self.clock() - stamp).total_seconds()) > 30:
            return {'status': 'blocked', 'reason': 'Exchange clock closed or stale'}
        if self.clock() >= bars[-1].session_close - timedelta(minutes=30):
            return {'status': 'blocked', 'reason': 'Entry cutoff reached during evaluation'}
        if not 0 <= (self.clock() - instant(market['last_bar_at'])).total_seconds() <= 360:
            return {'status': 'blocked', 'reason': 'Signal data aged during evaluation'}
        qualified(context, self.clock())
        identifier = 'qe-' + digest([plan['binding'], day, plan['strategy_id']])[:40]
        row = {'id': identifier, 'day': day, 'phase': 'reserved', 'symbol': symbol,
               'side': 'buy' if direction > 0 else 'sell', 'price': str(price), 'stop': str(stop),
               'target': str(target), 'created_at': self.clock().isoformat(),
               'session_close': bars[-1].session_close.isoformat(), 'configuration_version': plan['version'],
               'strategy_id': strategy.id, 'data_as_of': market['last_bar_at'], 'source': market['source']}
        self.journal.save(row)
        costs = price * (params.spread_bps + 2 * params.slippage_bps) / 10000 + 2 * params.commission_per_share
        if direction < 0:
            costs += price * params.short_borrow_bps_annual / 10000 / 252
        decision = self.risk.evaluate_entry(EntryRequest(identifier, strategy.id, symbol,
                    'LONG' if direction > 0 else 'SHORT', price, stop, requested_qty=1, cost_per_unit=costs),
                    AccountSnapshot(account['equity'], self.clock(), account['last_equity'], plan['week_start_equity']))
        row['risk_decision'] = decision.as_dict()
        if not decision.approved:
            row['phase'] = 'closed'
            self.journal.save(row)
            return {'status': 'risk_rejected', 'decision': decision.as_dict()}
        row['phase'] = 'submitting'
        self.journal.save(row)
        self.broker.submit({'client_order_id': identifier, 'symbol': symbol, 'qty': '1',
                            'side': row['side'], 'type': 'limit', 'limit_price': str(price),
                            'time_in_force': 'gtc', 'order_class': 'bracket',
                            'take_profit': {'limit_price': str(target)}, 'stop_loss': {'stop_price': str(stop)}})
        return {'status': 'submitted_pending_reconciliation', 'client_order_id': identifier}

    def reconcile(self, row, now):
        if row['phase'] == 'reserved':
            # No network write can have occurred before the durable submitting state.
            self.risk.release_entry(row['id'])
            row['phase'] = 'closed'
            self.journal.save(row)
            return {'status': 'recovered_unsent_intent'}
        order = self.broker.order(row['id'])
        if order is None:
            return {'status': 'uncertain_submission', 'reason': 'No retry: broker has not confirmed the client ID'}
        if (order['client_order_id'] != row['id'] or order['symbol'] != row['symbol']
                or order['side'] != row['side'] or number(order['qty']) != 1 or order.get('order_class') != 'bracket'):
            return {'status': 'blocked', 'reason': 'Broker order does not match recorded intent'}
        filled = number(order['filled_qty'])
        if filled not in (0, 1):
            return {'status': 'manual_review', 'reason': 'Unexpected fractional fill; no further entries'}
        legs = order.get('legs') or []
        known = {order['id'], *(leg['id'] for leg in legs)}
        exit_id = row['id'] + '-x'
        exit_order = self.broker.order(exit_id)
        if exit_order:
            known.add(exit_order['id'])
        opens = [o for o in self.broker.orders() if o.get('symbol') == row['symbol']]
        if any(o['id'] not in known for o in opens):
            return {'status': 'manual_review', 'reason': 'Unmanaged orders; preserve broker protection'}
        positions = [p for p in self.broker.positions() if p['symbol'] == row['symbol']]
        if len(positions) > 1:
            return {'status': 'manual_review', 'reason': 'Ambiguous owned position; preserve broker protection'}
        held = number(positions[0]['qty']) if positions else Decimal(0)
        expected = Decimal(1) if row['side'] == 'buy' else Decimal(-1)
        reversal = (held == -expected and filled == 1 and
                    sum(number(l.get('filled_qty', '0')) for l in legs) == 2)
        if reversal:
            expected = held
        if held not in (0, expected):
            return {'status': 'manual_review', 'reason': 'Position size/side mismatch; no further entries'}
        row['broker_order'] = order
        if exit_order:
            row['exit_order'] = exit_order
        self.journal.save(row)
        status = self.risk.status()
        protective = [leg for leg in legs if leg.get('status') in ACTIVE]
        protected = (len(protective) == 2 and all(number(l['qty']) == 1 and l['side'] != row['side'] and l.get('symbol') == row['symbol'] for l in protective)
                     and any(l.get('stop_price') is not None and number(l['stop_price']) == number(row['stop']) for l in protective)
                     and any(l.get('limit_price') is not None and l.get('stop_price') is None and number(l['limit_price']) == number(row['target']) for l in protective))
        authorization_changed = False
        if filled == 0:
            try:
                authorization_changed = digest(self.context()) != self.journal.meta('approval')['plan']['context_hash']
            except Exception:
                authorization_changed = True
        beyond_stop = filled == 1 and (
            number(order['filled_avg_price']) <= number(row['stop']) if row['side'] == 'buy'
            else number(order['filled_avg_price']) >= number(row['stop']))
        exit_due = (reversal or authorization_changed or beyond_stop or self.journal.meta('stop_entries') or status.get('kill_switch', {}).get('engaged')
                    or now >= instant(row['session_close']) - timedelta(minutes=5)
                    or (held != 0 and not protected)
                    or (filled == 0 and now >= instant(row['created_at']) + timedelta(seconds=60)))
        if (row['phase'] == 'closing' or exit_due) and held and protected:
            exchange = self.broker.clock()
            if exchange.get('is_open') is not True or abs((self.clock() - instant(exchange['timestamp'])).total_seconds()) > 30:
                return {'status': 'awaiting_open_session', 'reason': 'Keep broker protection while the exchange is closed'}
        if row['phase'] == 'closing' or exit_due:
            row['phase'] = 'closing'
            self.journal.save(row)
            for item in opens:
                if not exit_order or item['id'] != exit_order['id']:
                    self.broker.cancel(item['id'])
            # Never submit a market close while a protective order can still fill.
            if any(o.get('symbol') == row['symbol'] for o in self.broker.orders()):
                return {'status': 'closing_waiting_for_order_acknowledgements'}
            if order['status'] not in TERMINAL:
                return {'status': 'closing_waiting_for_parent_terminal'}
            current = [p for p in self.broker.positions() if p['symbol'] == row['symbol']]
            if not current:
                exit_filled = (exit_order and number(exit_order.get('filled_qty', '0')) == 1)
                if filled == 1 and not exit_filled and not any(number(l.get('filled_qty', '0')) == 1 for l in legs):
                    return {'status': 'awaiting_position_or_exit_evidence'}
                return self.close_record(row)
            if len(current) != 1 or current[0]['symbol'] != row['symbol'] or number(current[0]['qty']) != expected:
                return {'status': 'manual_review', 'reason': 'Position changed during cancellation'}
            if exit_order and exit_order['status'] in TERMINAL:
                return {'status': 'manual_review', 'reason': 'Exit finished without a confirmed flat position; inspect broker'}
            if exit_order or row.get('exit_submitting'):
                return {'status': 'exit_pending_or_uncertain', 'reason': 'No blind exit retry'}
            decision = self.risk.evaluate_exit(ExitRequest(row['id'], 1, 'paper protection/session close'))
            if not decision.approved:
                return {'status': 'manual_review', 'reason': 'Malformed protective exit'}
            row['exit_submitting'] = True
            self.journal.save(row)
            self.broker.submit({'client_order_id': exit_id, 'symbol': row['symbol'], 'qty': '1',
                                'side': 'sell' if expected > 0 else 'buy', 'type': 'market', 'time_in_force': 'day'})
            return {'status': 'protective_close_submitted'}
        if held == 0 and not opens and order['status'] in TERMINAL:
            # A filled parent can become visible before its position: require exit evidence.
            if filled == 1 and not any(number(l.get('filled_qty', '0')) == 1 for l in legs):
                return {'status': 'awaiting_position_or_exit_evidence'}
            return self.close_record(row)
        # Keep the full one-share reservation until broker-confirmed flat. This is
        # conservative for delayed/partial exit acknowledgements and crash recovery.
        return {'status': 'protected_position' if protected and held else 'entry_pending',
                'client_order_id': row['id'], 'held_qty': str(held)}

    def close_record(self, row):
        # Set risk from broker-flat observation, not incremental fill deltas, so a
        # restart between risk update and journal commit is idempotent.
        self.risk.record_exit_fill(row['id'], 1)
        row['phase'] = 'closed'
        self.journal.save(row)
        return {'status': 'reconciled_flat', 'client_order_id': row['id']}
