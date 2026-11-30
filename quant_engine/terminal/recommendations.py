"""Evidence-backed planning. Deterministic fallback; no fabricated AI or trading claims."""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from quant_engine.backtesting.data import parse_csv
from quant_engine.backtesting.engine import TEMPLATES
from quant_engine.backtesting.models import Parameters, RunRequest
from quant_engine.backtesting.store import ResearchStore
from quant_engine.dashboard.domain import Command, transition
from quant_engine.dashboard.store import Conflict
from quant_engine.research_queue.planner import extract_symbols

AGENTS = ["market", "research", "investment", "alpha", "tax", "risk"]


def new_proposal(
    agent,
    title,
    summary,
    version,
    action=None,
    evidence=None,
    risks=None,
    affected=None,
    blocked=None,
):
    now = datetime.now(timezone.utc)
    action = action or {"type": "acknowledge"}
    return {
        "id": str(uuid4()),
        "agent": agent,
        "title": title,
        "summary": summary,
        "source": "deterministic_planner",
        "configuration_version": version,
        "revision": 0,
        "status": "pending",
        "created_at": now.isoformat(),
        "expires_at": (now + timedelta(hours=24)).isoformat(),
        "evidence": evidence or [],
        "risks": risks or ["No execution worker is connected."],
        "affected_strategies": affected or [],
        "estimated_cost_usd": "0.00",
        "cost_basis": "No model API, data purchase or brokerage transaction. Existing hosting costs may apply.",
        "approval_level": (
            "configuration_change"
            if action["type"] == "config"
            else "research_run" if action["type"] == "research" else "review_only"
        ),
        "action": action,
        "blocked_reason": blocked,
        "priority": 1 if agent == "risk" else 2,
        "execution_status": "not_requested",
    }


def research_proposal(text, state, version, research_store, who):
    lower = text.lower()
    template = (
        "orb_"
        if "orb" in lower or "opening range" in lower
        else "vwap_" if "vwap" in lower else ""
    )
    if template:
        template += "bear" if any(w in lower for w in ("bear", "short")) else "bull"
    strategy = next(
        (
            s
            for s in state.strategies
            if template
            and s.name == TEMPLATES[template]
            and s.portfolio == "day"
            and s.stage != "archived"
        ),
        None,
    )
    supported_syms, unsupported_syms = extract_symbols(text)
    symbol = supported_syms[0] if len(supported_syms) == 1 and not unsupported_syms else ""
    datasets = (
        [
            d
            for d in research_store.list(*who, "dataset")
            if d["payload"]["meta"]["kind"] == "historical"
            and d["payload"]["meta"]["symbol"] == symbol
        ]
        if symbol
        else []
    )
    blocked = None
    if unsupported_syms:
        blocked = (
            f"Unsupported symbol(s): {', '.join(unsupported_syms)}. "
            "Specify one supported US equity/ETF ticker; no fallback symbol was substituted."
        )
    elif len(supported_syms) > 1:
        blocked = f"Multiple symbols specified ({', '.join(supported_syms)}). Specify one symbol per research proposal."
    elif not symbol:
        blocked = "Specify one supported US equity/ETF symbol (for example SPY, QQQ, IWM, DIA) in your research idea."
    elif not template:
        blocked = "This idea needs an executable specification. Links and code are retained as untrusted research input; they are not fetched or executed."
    elif not strategy:
        blocked = "Register the matching ORB/VWAP day-trading strategy in the advanced research tools first."
    elif not datasets:
        blocked = (
            "Import complete historical "
            + symbol
            + " data in the advanced research workbench first."
        )
    action = {"type": "acknowledge"}
    evidence = [
        "User input: " + text,
        "Planner: explicit ORB/VWAP template matching; no LLM connected.",
    ]
    if not blocked:
        dataset = research_store.get(*who, "dataset", datasets[0]["id"])
        dates = sorted({b.day for b in parse_csv(dataset["payload"]["csv"])})
        split = dates[min(len(dates) - 3, max(1, len(dates) * 2 // 3 - 1))]
        action = {
            "type": "research",
            "request": {
                "dataset_id": dataset["id"],
                "strategy_id": strategy.id,
                "template": template,
                "split_date": split,
                "parameters": Parameters().model_dump(mode="json"),
            },
        }
        evidence += [
            "Dataset " + dataset["id"],
            dataset["payload"]["meta"]["source"],
            "Chronological split proposed from available sessions; verify this period has not already been used for tuning.",
        ]
    result = new_proposal(
        "research",
        "Review your research plan",
        "Test "
        + (TEMPLATES.get(template) or "a new strategy hypothesis")
        + " on "
        + symbol
        + ".",
        version,
        action,
        evidence,
        [
            "Defaults are research assumptions, not an optimized strategy.",
            "No automatic promotion; held-out performance may fail validation.",
        ],
        [strategy.id] if strategy else [],
        blocked,
    )
    result["input"] = text
    return result


def plan(intent, state, version, research_store, who):
    text = intent.text.lower()
    portfolio = next(p for p in state.portfolios if p.id == intent.portfolio)
    if any(
        word in text
        for word in (
            "backtest",
            "strategy",
            "tradingview",
            "paper",
            "http",
            "vwap",
            "orb",
        )
    ) and not any(word in text for word in ("correlated", "exposure")):
        return research_proposal(intent.text, state, version, research_store, who)
    if "bearish" in text or "bullish" in text:
        regime = "bear" if "bearish" in text else "bull"
        return new_proposal(
            "market",
            "Review " + regime + " playbook",
            "Set the " + portfolio.name + " regime preference to " + regime + ".",
            version,
            {
                "type": "config",
                "commands": [
                    {
                        "action": "portfolio",
                        "target": portfolio.id,
                        "values": {"regime": regime},
                    }
                ],
            },
            [
                "Explicit user request: " + intent.text,
                "Current configured regime: " + portfolio.regime,
            ],
            [
                "This is a user-directed preference, not a detected market regime.",
                "Existing overrides can take precedence. Portfolio pauses and protective exits are preserved.",
            ],
            [s.id for s in state.strategies if s.portfolio == portfolio.id],
        )
    if any(word in text for word in ("pause", "reduce correlated", "reduce exposure")):
        return new_proposal(
            "risk",
            "Review pause on new entries",
            "Pause new-entry preferences while exposure is reviewed.",
            version,
            {
                "type": "config",
                "commands": [
                    {"action": "global_pause", "target": "", "values": {"paused": True}}
                ],
            },
            ["User request: " + intent.text],
            [
                "No reliable cross-strategy holdings attribution is available; this is a conservative pause, not a computed rebalance.",
                "Protective exits are unaffected.",
            ],
            [s.id for s in state.strategies if s.enabled],
        )
    if "tax" in text or "harvest" in text:
        return new_proposal(
            "tax",
            "Tax review needs verified lots",
            "Review carryforward and tax-lot evidence before considering sales.",
            version,
            evidence=[
                "Federal carryforward: $"
                + str(state.tax.carryforward)
                + " — user-stated, unverified."
            ],
            risks=[
                "No tax-lot or wash-sale data is connected. No sale recommendations can be supported."
            ],
            blocked="Connect verified lot history and tax inputs before generating harvesting candidates.",
        )
    if "why" in text and ("trade" in text or "entry" in text):
        return new_proposal(
            "risk",
            "Why this workspace cannot execute",
            "No execution worker is connected to this dashboard.",
            version,
            evidence=[
                "Global pause preference: " + str(state.paused),
                str(sum(s.enabled for s in state.strategies))
                + " strategies enabled in saved configuration.",
            ],
            risks=[
                "This does not explain activity in the separate production relay. Inspect recorded signal events for strategy-level reasons."
            ],
        )
    return new_proposal(
        "market",
        "Daily plan awaiting market evidence",
        "No current market-agent assessment is connected. Keep the current plan under review.",
        version,
        evidence=[
            "Saved configuration version " + str(version),
            "Configured "
            + portfolio.name
            + " regime: "
            + portfolio.regime
            + " (not a live observation).",
        ],
        risks=["A daily trading plan requires fresh market data and risk evidence."],
        blocked="No connected market agent or execution worker; no trading plan has been fabricated.",
    )


class RecommendationService:
    def __init__(self, store, database):
        self.store, self.database = store, database
        self.research = ResearchStore(database)

    def create(self, who, proposal):
        self.store.commit(
            *who,
            [
                {
                    "kind": "recommendation",
                    "id": proposal["id"],
                    "parent": "",
                    "payload": proposal,
                }
            ],
        )
        return proposal

    def current(self, who, id):
        row = self.store.get(*who, "recommendation", id)
        if not row:
            raise LookupError("Recommendation not found")
        events = self.store.list(*who, "decision", parent=id)
        latest = max(events, key=lambda e: e["payload"]["revision"]) if events else None
        result = dict(latest["payload"]["recommendation"] if latest else row["payload"])
        now = datetime.now(timezone.utc)
        if (
            result["status"] in ("pending", "snoozed")
            and datetime.fromisoformat(result["expires_at"]) <= now
        ):
            result["status"] = "expired"
        elif (
            result["status"] == "snoozed"
            and datetime.fromisoformat(result["snooze_until"]) <= now
        ):
            result["status"] = "pending"
        if result["action"]["type"] == "research" and result["status"] == "approved":
            run = self.research.get(*who, "result", id)
            trial = self.research.get(*who, "trial", id)
            result["execution_status"] = (
                run["payload"]["status"]
                if run
                else "incomplete" if trial else "ready_for_research"
            )
        return result

    def decide(self, who, id, body):
        fingerprint = hashlib.sha256(
            json.dumps(
                {"id": id, **body.model_dump(mode="json")}, sort_keys=True
            ).encode()
        ).hexdigest()
        receipt = self.store.get(*who, "receipt", str(body.request_id))
        if receipt:
            if receipt["payload"]["fingerprint"] != fingerprint:
                raise Conflict()
            return receipt["payload"]["result"]
        rec = self.current(who, id)
        if body.revision != rec["revision"]:
            raise Conflict()
        if rec["status"] not in ("pending", "snoozed"):
            raise ValueError("Recommendation is " + rec["status"])
        state, version = self.database.read(*who)
        if (
            body.action in ("approve", "adjust")
            and version != rec["configuration_version"]
        ):
            raise Conflict()
        updated = state
        mutate = False
        if body.action == "approve":
            if rec.get("blocked_reason"):
                raise ValueError(rec["blocked_reason"])
            if rec["status"] == "snoozed":
                raise ValueError("Recommendation is snoozed")
            if not body.confirmed:
                raise ValueError("Explicit confirmation is required")
            if rec["action"]["type"] == "config":
                for command in rec["action"]["commands"]:
                    safe_pause = command["action"] == "global_pause" and command.get(
                        "values"
                    ) == {"paused": True}
                    safe_regime = command["action"] == "portfolio" and set(
                        command.get("values", {})
                    ) == {"regime"}
                    if not (safe_pause or safe_regime):
                        raise ValueError(
                            "Recommendation action is outside the approved configuration allowlist"
                        )
                    updated = transition(
                        updated,
                        Command(version=version, reason=body.reason, **command),
                        who[0],
                        datetime.now(timezone.utc),
                    )
                mutate = True
            rec["status"] = "approved"
            rec["execution_status"] = (
                "configuration_saved_worker_disconnected"
                if mutate
                else (
                    "ready_for_research"
                    if rec["action"]["type"] == "research"
                    else "acknowledged"
                )
            )
        elif body.action == "dismiss":
            rec["status"] = "dismissed"
        elif body.action == "snooze":
            now = datetime.now(timezone.utc)
            if (
                not body.snooze_until
                or not now
                < body.snooze_until
                < datetime.fromisoformat(rec["expires_at"])
            ):
                raise ValueError("Snooze must end in the future and before expiration")
            rec["status"] = "snoozed"
            rec["snooze_until"] = body.snooze_until.isoformat()
        else:
            if rec["action"]["type"] == "config":
                command = rec["action"]["commands"][0]
                if command["action"] != "portfolio" or set(command["values"]) != {
                    "regime"
                }:
                    raise ValueError(
                        "Submit a new command to revise this safety control"
                    )
                if not body.adjustments or not set(body.adjustments) <= {
                    "regime",
                    "portfolio",
                }:
                    raise ValueError("Only regime and portfolio can be adjusted")
                target = body.adjustments.get("portfolio", command["target"])
                values = {
                    "regime": body.adjustments.get(
                        "regime", command["values"]["regime"]
                    )
                }
                proposed = {"action": "portfolio", "target": target, "values": values}
                transition(
                    state,
                    Command(version=version, reason=body.reason, **proposed),
                    who[0],
                    datetime.now(timezone.utc),
                )
                rec["action"]["commands"] = [proposed]
                rec["summary"] = (
                    "Set " + target + " regime preference to " + values["regime"] + "."
                )
                rec["affected_strategies"] = [
                    s.id for s in state.strategies if s.portfolio == target
                ]
            elif rec["action"]["type"] == "research":
                if not body.adjustments or not set(body.adjustments) <= {
                    "parameters",
                    "split_date",
                    "dataset_id",
                }:
                    raise ValueError("Unsupported adjustment")
                request = RunRequest.model_validate(
                    {"request_id": id, **rec["action"]["request"], **body.adjustments}
                )
                dataset = self.research.get(*who, "dataset", request.dataset_id)
                if not dataset or dataset["payload"]["meta"]["kind"] != "historical":
                    raise ValueError("Choose an owned historical dataset")
                rec["action"]["request"] = request.model_dump(
                    mode="json", exclude={"request_id"}
                )
            else:
                raise ValueError("Submit a new request to revise this advisory memo")
            rec["status"] = "pending"
        rec["revision"] += 1
        rec["approved_configuration_version"] = (
            version + int(mutate) if body.action == "approve" else None
        )
        result = {
            "recommendation": rec,
            "configuration_version": version + int(mutate),
            "execution_active": False,
        }
        event = {
            "revision": rec["revision"],
            "recommendation": rec,
            "actor": who[0],
            **body.model_dump(mode="json"),
        }
        event["revision"] = rec["revision"]
        rows = [
            {
                "kind": "decision",
                "id": id + ":" + str(rec["revision"]),
                "parent": id,
                "payload": event,
            },
            {
                "kind": "receipt",
                "id": str(body.request_id),
                "parent": id,
                "payload": {"fingerprint": fingerprint, "result": result},
            },
        ]
        try:
            self.store.commit(
                *who,
                rows,
                expected=version if body.action in ("approve", "adjust") else None,
                state=updated if mutate else None,
                reason="Recommendation: " + body.reason,
            )
        except Conflict:
            receipt = self.store.get(*who, "receipt", str(body.request_id))
            if receipt and receipt["payload"]["fingerprint"] == fingerprint:
                return receipt["payload"]["result"]
            raise
        return result
