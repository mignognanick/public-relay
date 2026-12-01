"""Matched original-trade cohorts, not a new execution/backtesting engine."""
from datetime import timedelta
from decimal import Decimal
from quant_engine.gex.model import room, usable, METHOD
from quant_engine.gex.provider import timestamp


def target_replay(trade, node, bars, parameters):
    direction = 1 if trade['direction']=='long' else -1
    stop, entry, target = Decimal(trade['stop']), Decimal(trade['entry']), Decimal(node['strike'])
    rate = (Decimal(str(parameters['spread_bps']))/2+Decimal(str(parameters['slippage_bps'])))/10000
    for bar in bars:
        if not timestamp(trade['entry_time']) <= bar.start <= timestamp(trade['exit_bar_start']):
            continue
        raw = None
        if bar.start == bar.session_close-timedelta(minutes=5):
            raw = bar.o
        elif (direction==1 and bar.o<=stop) or (direction==-1 and bar.o>=stop):
            raw = bar.o
        elif (direction==1 and bar.l<=stop) or (direction==-1 and bar.h>=stop):
            raw = stop
        elif (direction==1 and bar.h>=target) or (direction==-1 and bar.l<=target):
            raw = target
        if raw is not None:
            return direction*(raw*(1-direction*rate)-entry)*Decimal(str(trade['qty']))-Decimal(trade['fees_and_borrow'])
    return Decimal(trade['net_pnl'])


def metrics(pnls):
    equity = peak = drawdown = Decimal(0)
    for pnl in pnls:
        equity += pnl
        peak = max(peak, equity)
        drawdown = max(drawdown, peak-equity)
    return dict(trades=len(pnls), net_pnl=str(equity), expectancy=str(equity/len(pnls)) if pnls else None, max_realized_drawdown_dollars=str(drawdown))


def compare(report, bars, snapshots, scope, truncated=False):
    output = dict(methodology=METHOD, scope=scope, status='completed', paper_qualification=False, comparison_trials=2, splits={}, limitations=['Matched original entries, quantities, stops and costs; no reinvestment or additional entries', 'Realized trade-close drawdown differs from baseline bar-close drawdown', 'Underlying shares only; no 0DTE option P&L', 'Every trade needs a usable snapshot received before its original decision', 'Inspecting holdout results consumes the holdout'])
    synthetic = report['dataset']['kind']=='synthetic'
    for split in ('development', 'holdout'):
        original, skipped, targeted, evidence = [], [], [], []
        missing = winners = losers = 0
        for trade in report[split]['trades']:
            decision = timestamp(trade['signal_time'])
            eligible = [s for s in snapshots if s['symbol']==report['dataset']['symbol'] and s['scope']==scope and timestamp(s['available_at'])<=decision]
            snap = max(eligible, key=lambda s: timestamp(s['available_at'])) if eligible else None
            if not snap or not usable(snap, decision):
                missing += 1
                continue
            assessment = room(snap, trade['entry'], trade['stop'], trade['target'])
            pnl = Decimal(trade['net_pnl'])
            original.append(pnl)
            if assessment['flagged']:
                winners += pnl>0
                losers += pnl<0
                targeted.append(target_replay(trade, assessment['node'], bars, report['parameters']))
            else:
                skipped.append(pnl)
                targeted.append(pnl)
            evidence.append(dict(trade_id=trade['id'], snapshot_id=snap['id'], **assessment))
        sufficient = not synthetic and not truncated and missing==0 and len(original)>=30
        output['splits'][split] = dict(status='available' if sufficient else 'insufficient_data', matched_trades=len(original), missing_snapshots=missing, skipped_winners=winners, skipped_losses=losers, original=metrics(original), skip_flagged=metrics(skipped), target_at_node=metrics(targeted), evidence=evidence)
        if not sufficient:
            output['status']='insufficient_data'
    return output
