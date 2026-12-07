"""Owner-approved, PAPER-only waivers of selected research gates.

This module is a leaf: it imports nothing from the engine, broker or dashboard, and it is
not part of the research implementation hash. It can only relax the three "evidence size"
checks below for the named symbol + template pairs. Everything else still blocks:
synthetic data, an unverified calendar, a changed research implementation, non-positive
net profit or expectancy, missing human paper approval, pauses, regime permissions and
every risk-engine limit. It never enables live trading; the scope is fixed to PAPER.
"""
from dataclasses import dataclass
from decimal import Decimal
import logging

logger = logging.getLogger(__name__)

SCOPE = 'PAPER'
TRADES = ('At least 30 held-out trades are required', 'Fewer than 30 held-out trades')
DRAWDOWN = ('Held-out bar-close drawdown exceeds the 2% research gate',)
REUSE = ('Held-out period was already reserved or observed; fresh validation evidence is required',)
WAIVABLE = frozenset(TRADES + DRAWDOWN + REUSE)


@dataclass(frozen=True)
class Waiver:
    symbol: str
    template: str
    approved_by: str
    approved_on: str
    min_trades: int
    max_drawdown_pct: Decimal
    note: str


# Nick Mignogna approved these on 2026-12-06 (t178u) for Alpaca PAPER trading only.
# Add a pair only on the owner's explicit word and only for a template the engine can run.
ALLOWLIST = (
    Waiver('SPY', 'orb_bear', 'Nick Mignogna', '2026-12-06', 30, Decimal('3'),
           '180d run: 32 held-out trades, +$212; holdout drawdown above the 2% gate'),
    Waiver('QQQ', 'vwap_bear', 'Nick Mignogna', '2026-12-06', 20, Decimal('2'),
           '180d run: 22 held-out trades, +$460; below the 30-trade minimum'),
)


def find(symbol, template):
    return next((w for w in ALLOWLIST if w.symbol == symbol and w.template == template), None)


def evaluate(symbol, template, metrics, reasons, run_id=None):
    """Return None unless the pair is allowlisted and at least one gate failed.

    Otherwise return an audit record. ``applied`` is true only when every failed gate is a
    waivable one and the held-out numbers stay inside this waiver's own bounds.
    """
    waiver = find(symbol, template)
    reasons = list(reasons)
    if waiver is None or not reasons:
        return None
    blocking = [r for r in reasons if r not in WAIVABLE]
    trades = metrics.get('trades', 0)
    net, expectancy = Decimal(str(metrics['net_pnl'])), metrics.get('expectancy')
    drawdown = Decimal(str(metrics['max_bar_close_drawdown_pct']))
    if trades < waiver.min_trades:
        blocking.append(f'Owner override needs at least {waiver.min_trades} held-out trades')
    if net <= 0:
        blocking.append('Owner override still requires positive held-out net profit')
    if expectancy is None or Decimal(str(expectancy)) <= 0:
        blocking.append('Owner override still requires positive held-out expectancy')
    if drawdown > waiver.max_drawdown_pct:
        blocking.append(f'Owner override allows at most {waiver.max_drawdown_pct}% held-out drawdown')
    record = {
        'applied': not blocking, 'scope': SCOPE, 'symbol': symbol, 'template': template,
        'approved_by': waiver.approved_by, 'approved_on': waiver.approved_on, 'run_id': run_id,
        'gate_failed': True, 'gate_failures': reasons, 'waived': [] if blocking else reasons,
        'blocking_reasons': blocking, 'min_trades': waiver.min_trades,
        'max_drawdown_pct': str(waiver.max_drawdown_pct), 'note': waiver.note,
        'metrics': {k: str(metrics[k]) for k in ('trades', 'net_pnl', 'expectancy', 'max_bar_close_drawdown_pct')
                    if metrics.get(k) is not None},
    }
    return record


def log(record, where):
    """Write the audit line once per decision (called at research completion and paper prepare)."""
    logger.warning('OWNER OVERRIDE %s %s %s %s at %s (approved %s by %s): gate failures=%s blocking=%s',
                   record['scope'], record['symbol'], record['template'],
                   'APPLIED' if record['applied'] else 'NOT applied', where, record['approved_on'],
                   record['approved_by'], record['gate_failures'], record['blocking_reasons'])
