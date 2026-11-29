"""Deterministic evidence agents. Signals reuse the research implementation."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import httpx

from quant_engine.backtesting.data import ET
from quant_engine.backtesting.engine import signals, implementation_hash
from quant_engine.brokers.readonly import GetOnlyClient, PAPER_ALPACA_URL
from quant_engine.dashboard.domain import eligibility
from quant_engine.risk.config import RiskConfig
from quant_engine.risk.engine import RiskEngine
from quant_engine.risk.models import AccountSnapshot, EntryRequest, Mode
from quant_engine.risk.state import InMemoryStateStore
from quant_engine.terminal.charts import live_bars


def market_agent(symbol, config, now, client=None):
    bars, source = live_bars(symbol, config, client)
    result = {
        "status": "unavailable",
        "source": source,
        "symbol": symbol,
        "data_kind": "delayed",
        "last_bar_at": None,
        "freshness_seconds": None,
        "regime": None,
        "detail": source,
    }
    if not bars:
        return result, []
    key, secret = config.get("ALPACA_PAPER_KEY_ID"), config.get(
        "ALPACA_PAPER_SECRET_KEY"
    )
    owned = client is None
    transport = client or httpx.Client(timeout=10, follow_redirects=False)
    try:
        day = now.astimezone(ET).date().isoformat()
        response = GetOnlyClient(transport, PAPER_ALPACA_URL).get(
            "/v2/calendar",
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret},
            params={"start": day, "end": day},
        )
        response.raise_for_status()
        calendar = response.json()
        if not calendar:
            result.update(
                status="closed", detail="Exchange calendar reports no session today"
            )
            return result, []
        if len(calendar) != 1 or calendar[0]["date"] != day:
            raise ValueError("Calendar mismatch")
        # Calendar hours are exchange-local, including daylight saving time.
        from_open = calendar[0]["open"].split(":")
        from_close = calendar[0]["close"].split(":")
        opened = now.astimezone(ET).replace(
            hour=int(from_open[0]), minute=int(from_open[1]), second=0, microsecond=0
        )
        closed = opened.replace(hour=int(from_close[0]), minute=int(from_close[1]))
        if opened.hour != 9 or opened.minute != 30 or closed <= opened:
            raise ValueError("Unsupported session")
        if not opened + timedelta(minutes=5) <= now < closed:
            result.update(
                status="closed", detail="Outside completed-bar regular session"
            )
            return result, []
        regular = [
            b
            for b in bars
            if opened <= b.start < closed and b.start + timedelta(minutes=5) <= now
        ]
        if not regular:
            result.update(detail="No completed regular-session bars")
            return result, []
        end = regular[-1].start + timedelta(minutes=5)
        age = int((now - end).total_seconds())
        result.update(last_bar_at=end.isoformat(), freshness_seconds=age)
        if age < 0 or age > 360:
            result.update(
                status="stale",
                detail="Latest completed bar is more than six minutes old",
            )
            return result, []
        if any(
            b.start != opened + timedelta(minutes=5 * i) for i, b in enumerate(regular)
        ):
            result.update(
                status="incomplete",
                detail="Regular-session bars contain gaps; no signal evaluated",
            )
            return result, []
        if sum(b.volume for b in regular) <= 0:
            raise ValueError("No session volume")
        change = (regular[-1].c / regular[0].o - 1) * 100
        regime = (
            "bull"
            if change > Decimal(".25")
            else "bear" if change < Decimal("-.25") else "chop"
        )
        result.update(
            status="ready",
            regime=regime,
            detail="Session-return heuristic, not a validated classifier; configured regime is unchanged",
            session_close=closed.isoformat(),
            session_return_pct=str(change),
        )
        return result, [replace(b, session_close=closed) for b in regular]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
        result.update(
            status="unavailable",
            detail="Exchange calendar or market data unavailable/invalid",
        )
        return result, []
    finally:
        if owned:
            transport.close()


def research_agent(trial, result, strategy):
    report = result["payload"].get("report", {})
    holdout = report.get("holdout", {}).get("metrics", {})
    source = trial["payload"].get("dataset", {})
    count = holdout.get("trades", 0)
    reasons = []
    if source.get("kind") != "historical":
        reasons.append("Synthetic results are not qualification evidence")
    if count < 30:
        reasons.append("Fewer than 30 held-out trades")
    if trial["payload"].get("implementation_sha256") != implementation_hash():
        reasons.append("Research implementation changed; rerun backtest")
    if strategy.stage != "paper" or not strategy.approved_by:
        reasons.append("Human paper approval has not been recorded")
    return {
        "status": "review_required" if reasons else "minimum_evidence_met",
        "run_id": trial["id"],
        "held_out_trades": count,
        "metrics": holdout,
        "dataset_kind": source.get("kind"),
        "reasons": reasons,
        "detail": "Minimum count is not proof of profitability. No promotion is performed.",
    }


def risk_agent(state, strategy, template, params, bars, now, request_id):
    permission = eligibility(state, strategy, now)
    signal = bool(bars and signals(bars, template, params)[-1])
    reasons = list(permission["reasons"])
    decision = None
    if bars and now >= bars[-1].session_close - timedelta(minutes=30):
        reasons.append("Session entry cutoff; final 30 minutes")
    if signal:
        direction = Decimal(1) if template.endswith("bull") else Decimal(-1)
        price = bars[-1].c
        stop = price - direction * price * params.stop_pct / 100
        # This milestone has no reconciled account/exposure ledger. Never substitute
        # backtest starting equity or an empty broker portfolio for a real snapshot.
        decision = (
            RiskEngine(RiskConfig(), InMemoryStateStore(), clock=lambda: now)
            .evaluate_entry(
                EntryRequest(
                    request_id,
                    template,
                    "UNDERLYING",
                    "LONG" if direction > 0 else "SHORT",
                    price,
                    stop,
                    mode=Mode.PREFLIGHT,
                ),
                AccountSnapshot(None, None),
            )
            .as_dict()
        )
        reasons.extend(decision["reasons"])
    reasons.append("Reconciled account and portfolio risk state not connected")
    return {
        "status": "blocked" if signal else "no_signal",
        "signal": signal,
        "entry_authorized": False,
        "execution_active": False,
        "configuration_eligibility": permission,
        "independent_risk_decision": decision,
        "reasons": reasons,
        "detail": "Observation only; no reservation, fill or broker order is created",
    }
