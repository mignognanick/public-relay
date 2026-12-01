"""Owner-scoped, bounded shadow cycles. No order submission capability."""

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid5

from pydantic import Field, StrictBool

from quant_engine.gex.service import GexService
from quant_engine.backtesting.engine import TEMPLATES
from quant_engine.backtesting.models import Model, Parameters
from quant_engine.backtesting.store import ResearchStore
from quant_engine.backtesting.symbols import SUPPORTED_RESEARCH_SYMBOL_SET
from quant_engine.dashboard.store import Conflict, Unavailable
from quant_engine.shadow.agents import market_agent, research_agent, risk_agent
from quant_engine.shadow.cio import (
    CioBudgetStore,
    CioQuota,
    configured,
    daily_limit,
    format_allowance,
    summarize,
)
from quant_engine.terminal.models import VisualEvent
from quant_engine.terminal.recommendations import new_proposal
from quant_engine.terminal.store import TerminalStore

logger = logging.getLogger(__name__)


class Cycle(Model):
    run_id: str = Field(min_length=1, max_length=100)
    configuration_version: int = Field(ge=0, strict=True)
    ai_summary: StrictBool = False


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class ShadowService:
    def __init__(
        self, database, config, market_client=None, cio_client=None, clock=None
    ):
        self.db = database
        self.store = TerminalStore(database)
        self.research = ResearchStore(database)
        self.cio_budget = CioBudgetStore(database, config)
        self.config = config
        self.market_client = market_client
        self.cio_client = cio_client
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def status(self, who):
        rows = self.store.list(*who, "shadow_run", limit=10)
        claims = self.store.list(*who, "shadow_claim", limit=1)
        latest = rows[0]["payload"] if rows else None
        now = self.clock()
        state, version = self.db.read(*who)
        fresh = latest and now - datetime.fromisoformat(
            latest["finished_at"]
        ) < timedelta(minutes=10)
        ack = (
            latest
            and latest["status"] == "completed"
            and latest["configuration_version"] == version
        )
        unfinished = claims and not self.store.get(*who, "shadow_run", claims[0]["id"])
        pending = None
        if unfinished:
            age = now - datetime.fromisoformat(claims[0]["created_at"])
            pending = {
                "id": claims[0]["id"],
                "status": "incomplete" if age > timedelta(minutes=2) else "running",
            }
        ai_enabled = configured(self.config)
        ai_quota = (
            self.cio_budget.usage(who, now)
            if ai_enabled
            else CioQuota(
                limit=daily_limit(self.config),
                used=0,
                pending=0,
                remaining=daily_limit(self.config),
            )
        )
        return {
            "mode": "shadow_only",
            "execution_active": False,
            "status": (
                pending["status"]
                if pending
                else (
                    (
                        "recent_cycle"
                        if latest["status"] == "completed"
                        else latest["status"]
                    )
                    if fresh
                    else "not_running"
                )
            ),
            "shadow_acknowledged_version": (
                version if fresh and ack and not pending else None
            ),
            "latest": latest,
            "pending": pending,
            "history": [r["payload"] for r in rows],
            "ai_configured": ai_enabled,
            "ai_daily_limit": ai_quota.limit,
            "ai_attempts_used": ai_quota.used,
            "ai_attempts_remaining": ai_quota.remaining,
            "detail": "A recent cycle is evidence of polling, not proof of a continuously running worker. No execution acknowledgement.",
        }

    def run(self, who, body):
        now = self.clock()
        state, version = self.db.read(*who)
        if version != body.configuration_version:
            raise Conflict()
        trial = self.research.get(*who, "trial", body.run_id)
        result = self.research.get(*who, "result", body.run_id)
        if not trial or not result or result["payload"].get("status") != "completed":
            raise ValueError("Choose a completed research run owned by this account")
        request = trial["payload"]["request"]
        strategy = next(
            (s for s in state.strategies if s.id == request["strategy_id"]), None
        )
        template = request["template"]
        if (
            not strategy
            or strategy.stage == "archived"
            or strategy.portfolio != "day"
            or strategy.name != TEMPLATES.get(template)
        ):
            raise ValueError(
                "Choose a matching, non-archived day-trading ORB/VWAP strategy"
            )
        symbol = trial["payload"]["dataset"]["symbol"]
        if symbol not in SUPPORTED_RESEARCH_SYMBOL_SET:
            raise ValueError(f"Unsupported shadow observation symbol: {symbol}")
        params = Parameters.model_validate(request["parameters"])
        bucket = int(now.timestamp()) // 300
        id = digest([strategy.id, version, bucket])
        fingerprint = digest(body.model_dump(mode="json"))
        old = self.store.get(*who, "shadow_claim", id)
        if old:
            if old["payload"]["fingerprint"] != fingerprint:
                raise ValueError(
                    "A different check is already recorded for this strategy in this five-minute window"
                )
            saved = self.store.get(*who, "shadow_run", id)
            return (
                saved["payload"]
                if saved
                else {"id": id, "status": "incomplete", "execution_active": False}
            )
        self.store.commit(
            *who,
            [
                {
                    "kind": "shadow_claim",
                    "id": id,
                    "parent": strategy.id,
                    "payload": {
                        "fingerprint": fingerprint,
                        "configuration_version": version,
                    },
                }
            ],
            expected=version,
        )
        report = {
            "id": id,
            "run_id": body.run_id,
            "strategy_id": strategy.id,
            "symbol": symbol,
            "template": template,
            "configuration_version": version,
            "strategy_version": trial["payload"]["strategy_version"],
            "started_at": now.isoformat(),
            "status": "completed",
            "execution_active": False,
            "mode": "shadow_only",
            "orders_submitted": 0,
        }
        try:
            market, bars = market_agent(symbol, self.config, now, self.market_client)
            research = research_agent(trial, result, strategy)
            risk = risk_agent(state, strategy, template, params, bars, now, id)
            report.update(market=market, research=research, risk=risk)
            try:
                gex = GexService(self.store.db).context(who, symbol, at=now)
            except (Unavailable, ValueError, KeyError):
                gex = {'status': 'unavailable', 'observational': True}
            report['gex'] = gex
            for observation in (market, research, risk):
                observation['gex_context'] = {k: v for k, v in gex.items() if k != 'snapshot'}
            report["cio"] = {
                "status": "deterministic",
                "text": (
                    f"{symbol} {template}: {market['status']} market evidence; "
                    f"{'signal observed' if risk['signal'] else 'no evaluable entry signal'}. "
                    f"{research['held_out_trades']} held-out trades. "
                    "Orders remain blocked: reconciled account and risk state are not connected. Review evidence; no promotion or orders."
                ),
                "usage": None,
            }
            if body.ai_summary:
                report["cio"] = self.ai_summary(who, report, now)
        except (ValueError, KeyError, TypeError, AttributeError):
            report.update(
                status="failed", error="Evidence invalid; shadow check failed closed"
            )
        report["finished_at"] = self.clock().isoformat()
        rows = []
        if report["status"] == "completed":
            for agent in ("market", "research", "risk"):
                rows.append(
                    {
                        "kind": "heartbeat",
                        "id": id + ":" + agent,
                        "parent": agent,
                        "payload": {
                            "source": "shadow_worker",
                            "run_id": id,
                            "status": report[agent]["status"],
                            "configuration_version": version,
                        },
                    }
                )
            rec = new_proposal(
                "risk",
                f"Shadow review · {symbol} {template}",
                report["cio"]["text"],
                version,
                evidence=[
                    f"Market: {report['market']['detail']}",
                    f"Research: {report['research']['held_out_trades']} held-out trades",
                    *report["research"]["reasons"],
                    *report["risk"]["reasons"],
                ],
                risks=[
                    "Shadow observation is not paper execution authorization",
                    "IEX is venue-limited and may be delayed",
                ],
                affected=[strategy.id],
            )
            rec.update(
                source="shadow_worker",
                expires_at=(now + timedelta(minutes=10)).isoformat(),
                shadow_run_id=id,
            )
            if body.ai_summary:
                ai_quota = (
                    self.cio_budget.usage(who, self.clock())
                    if configured(self.config)
                    else None
                )
                limit = ai_quota.limit if ai_quota else daily_limit(self.config)
                unit = "AI attempt" if limit == 1 else "AI attempts"
                remaining_text = (
                    f" ({format_allowance(ai_quota.remaining, ai_quota.limit)})"
                    if ai_quota
                    else ""
                )
                rec.update(
                    estimated_cost_usd=None,
                    cost_basis=(
                        f"Optional model usage recorded in shadow report; dollar cost not computed. "
                        f"Shared daily limit: {limit} successful {unit} per owner per UTC day{remaining_text}."
                    ),
                )
            rows.append({"kind": "recommendation", "id": rec["id"], "payload": rec})
            if report["risk"]["signal"]:
                bar = bars[-1]
                event = VisualEvent(
                    id=uuid5(NAMESPACE_URL, who[0] + id),
                    source="native_python",
                    symbol=symbol,
                    strategy_id=strategy.id,
                    strategy_version=report["strategy_version"],
                    timestamp=bar.start + timedelta(minutes=5),
                    available_at=now,
                    market_regime=market["regime"],
                    configuration_version=version,
                    data_as_of=bar.start + timedelta(minutes=5),
                    data_kind="delayed",
                    kind="rejected",
                    reasoning="; ".join(report["risk"]["reasons"]),
                    risk_decision="rejected",
                    price=bar.c,
                )
                rows.append(
                    {
                        "kind": "visualization",
                        "id": str(event.id),
                        "parent": symbol,
                        "payload": event.model_dump(mode="json"),
                    }
                )
        rows.append(
            {"kind": "shadow_run", "id": id, "parent": strategy.id, "payload": report}
        )
        try:
            self.store.commit(*who, rows, expected=version)
        except Conflict:
            report.update(
                status="superseded",
                error="Configuration changed during evaluation; refresh and run a new check",
            )
            self.store.commit(
                *who,
                [
                    {
                        "kind": "shadow_run",
                        "id": id,
                        "parent": strategy.id,
                        "payload": report,
                    }
                ],
            )
        return report

    def ai_summary(self, who, report, now):
        if not configured(self.config):
            return {
                "status": "disabled",
                "text": "AI CIO is not enabled; inspect deterministic agent evidence",
                "usage": None,
            }
        reservation = self.cio_budget.reserve(who, "shadow", report["id"], now)
        if not reservation.allowed:
            return {
                "status": "daily_limit",
                "text": (
                    f"Daily AI attempt limit reached ({format_allowance(reservation.remaining, reservation.limit)}); "
                    "inspect deterministic agent evidence"
                ),
                "usage": None,
                "ai_daily_limit": reservation.limit,
                "ai_attempts_used": reservation.used,
                "ai_attempts_remaining": reservation.remaining,
            }
        try:
            result = summarize(
                {
                    k: report.get(k)
                    for k in ("symbol", "template", "market", "research", "risk", "gex")
                },
                self.config,
                self.cio_client,
            )
        except Exception:
            try:
                self.cio_budget.release(who, reservation.attempt_id, self.clock())
            except Unavailable:
                logger.warning(
                    "Failed to release pending AI attempt %s after error; TTL will expire it",
                    reservation.attempt_id,
                )
            raise
        if result.get("status") == "completed":
            self.cio_budget.succeed(who, reservation.attempt_id, self.clock())
        else:
            try:
                self.cio_budget.release(who, reservation.attempt_id, self.clock())
            except Unavailable:
                logger.warning(
                    "Failed to release pending AI attempt %s after failed response; TTL will expire it",
                    reservation.attempt_id,
                )
        return result
