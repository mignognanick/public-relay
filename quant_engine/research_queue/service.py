"""Persistent bounded jobs, recovery leases, automatic evidence and research stages."""

import json
import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, NAMESPACE_URL, uuid4, uuid5

from fastapi import HTTPException
from pydantic import Field, StrictBool, field_validator

from quant_engine.backtesting.alpaca import alpaca_paper_configured, import_alpaca
from quant_engine.backtesting.data import parse_csv
from quant_engine.backtesting.engine import TEMPLATES, implementation_hash
from quant_engine.backtesting.execution import execute_run
from quant_engine.backtesting.models import (
    ALLOWED_RESEARCH_LOOKBACK_DAYS,
    DEFAULT_RESEARCH_LOOKBACK_DAYS,
    MAX_RESEARCH_LOOKBACK_DAYS,
    AlpacaImport,
    Model,
    Parameters,
    RunRequest,
    parse_research_lookback_days,
)
from quant_engine.backtesting.store import ResearchStore
from quant_engine.dashboard.domain import Strategy, Command, State, transition
from quant_engine.dashboard.store import Conflict, Unavailable
from quant_engine.owner_override import evaluate as owner_override, log as log_override
from quant_engine.research_queue.planner import Interpretation, rules, interpret
from quant_engine.shadow.cio import (
    CioBudgetStore,
    CioQuota,
    configured,
    daily_limit,
    format_allowance,
)
from quant_engine.terminal.recommendations import new_proposal
from quant_engine.terminal.store import TerminalStore

logger = logging.getLogger(__name__)

LEASE_SECONDS = 300
MAX_ATTEMPTS = 3
DAILY_JOBS = 12


class Idea(Model):
    request_id: UUID
    text: str = Field(min_length=3, max_length=4000)
    dataset_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    use_ai: StrictBool = False
    allow_import: StrictBool = True
    lookback_days: int = DEFAULT_RESEARCH_LOOKBACK_DAYS

    @field_validator("lookback_days", mode="before")
    @classmethod
    def check_lookback_days(cls, value: object) -> int:
        return parse_research_lookback_days(value)


def gates(report, reused=False):
    metrics = report["holdout"]["metrics"]
    reasons = []
    if report["dataset"]["kind"] != "historical":
        reasons.append("Synthetic data is not research qualification evidence")
    if not report["dataset"].get("calendar_verified"):
        reasons.append("Session calendar is not independently verified")
    if metrics["trades"] < 30:
        reasons.append("At least 30 held-out trades are required")
    if Decimal(metrics["net_pnl"]) <= 0:
        reasons.append("Held-out net profit after modeled costs must be positive")
    if metrics["expectancy"] is None or Decimal(metrics["expectancy"]) <= 0:
        reasons.append("Held-out expectancy must be positive")
    if Decimal(metrics["max_bar_close_drawdown_pct"]) > Decimal("2"):
        reasons.append("Held-out bar-close drawdown exceeds the 2% research gate")
    if reused:
        reasons.append(
            "Held-out period was already reserved or observed; fresh validation evidence is required"
        )
    return reasons


class QueueService:
    def __init__(
        self, database, config, history_client=None, ai_client=None, clock=None
    ):
        self.db = database
        self.store = TerminalStore(database)
        self.research = ResearchStore(database)
        self.cio_budget = CioBudgetStore(database, config)
        self.config = config
        self.history_client = history_client
        self.ai_client = ai_client
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def pending(self, who):
        if self.store.local:
            with self.db.connect() as conn:
                rows = conn.execute(
                    "SELECT j.id,j.payload,j.created_at FROM qe_terminal_records j WHERE j.owner=? AND j.kind='research_job' AND NOT EXISTS (SELECT 1 FROM qe_terminal_records r WHERE r.owner=j.owner AND r.kind='research_job_result' AND r.id=j.id) ORDER BY j.created_at LIMIT 50",
                    (who[0],),
                ).fetchall()
            return [
                {"id": r[0], "payload": json.loads(r[1]), "created_at": r[2]}
                for r in rows
            ]
        return self.db.request(
            "POST", "/rest/v1/rpc/qe_research_pending", who[1], json={}
        ).json()

    def get(self, who, id):
        job = self.store.get(*who, "research_job", id)
        if not job:
            raise LookupError("Research job not found")
        result = self.store.get(*who, "research_job_result", id)
        plan = self.store.get(*who, "research_job_plan", id)
        claims = self.store.list(*who, "research_job_claim", parent=id)
        status = "queued"
        if claims:
            status = (
                "running"
                if datetime.fromisoformat(claims[0]["payload"]["lease_until"])
                > self.clock()
                else "recoverable"
            )
        ai_receipt = self.store.get(*who, "receipt", "research-interpretation:" + id)
        return {
            "ai_interpretation": ai_receipt["payload"] if ai_receipt else None,
            "id": id,
            "created_at": job["created_at"],
            "input": job["payload"]["text"],
            "lookback_days": job["payload"].get(
                "lookback_days", DEFAULT_RESEARCH_LOOKBACK_DAYS
            ),
            "status": result["payload"]["status"] if result else status,
            "plan": plan["payload"] if plan else None,
            "result": result["payload"] if result else None,
            "phase": (
                "finished"
                if result
                else "backtesting" if plan else "planning" if claims else "queued"
            ),
            "attempts": len(claims),
            "execution_active": False,
        }

    def overview(self, who):
        recent = self.store.list(*who, "research_job", limit=50)
        ids = list(
            dict.fromkeys(
                [r["id"] for r in self.pending(who)] + [r["id"] for r in recent]
            )
        )
        heart = self.store.list(*who, "heartbeat", parent="research_worker", limit=1)
        seen = heart[0]["created_at"] if heart else None
        ai_enabled = configured(self.config)
        ai_quota = (
            self.cio_budget.usage(who, self.clock())
            if ai_enabled
            else CioQuota(
                limit=daily_limit(self.config),
                used=0,
                pending=0,
                remaining=daily_limit(self.config),
            )
        )
        return {
            "jobs": [self.get(who, id) for id in ids],
            "datasets": [
                {"id": r["id"], **r["payload"]["meta"]}
                for r in self.research.list(*who, "dataset")
            ],
            "ai_configured": ai_enabled,
            "ai_daily_limit": ai_quota.limit,
            "ai_attempts_used": ai_quota.used,
            "ai_attempts_remaining": ai_quota.remaining,
            "worker_last_seen": seen,
            "worker_status": (
                "recent_poll"
                if seen
                and self.clock() - datetime.fromisoformat(seen) < timedelta(minutes=2)
                else "not_observed"
            ),
            "daily_job_limit": DAILY_JOBS,
            "max_attempts": MAX_ATTEMPTS,
            "trial_units_per_job": 1,
            "default_lookback_days": DEFAULT_RESEARCH_LOOKBACK_DAYS,
            "allowed_lookback_days": list(ALLOWED_RESEARCH_LOOKBACK_DAYS),
            "max_lookback_days": MAX_RESEARCH_LOOKBACK_DAYS,
            "execution_active": False,
        }

    def enqueue(self, who, body):
        id = str(body.request_id)
        payload = body.model_dump(mode="json")
        old = self.store.get(*who, "research_job", id)
        if old:
            if Idea.model_validate(old["payload"]).model_dump(mode="json") != payload:
                raise ValueError("Request ID already belongs to another idea")
            return self.get(who, id)
        if body.use_ai and not configured(self.config):
            raise ValueError("AI interpretation is not configured")
        day = self.clock().astimezone(timezone.utc).date().isoformat()
        for slot in range(DAILY_JOBS):
            quota = "research-budget:" + day + ":" + str(slot)
            try:
                self.store.commit(
                    *who,
                    [
                        {
                            "kind": "receipt",
                            "id": quota,
                            "parent": "research_budget",
                            "payload": {"job_id": id},
                        },
                        {"kind": "research_job", "id": id, "payload": payload},
                    ],
                )
                return self.get(who, id)
            except Conflict:
                old = self.store.get(*who, "research_job", id)
                if old:
                    if (
                        Idea.model_validate(old["payload"]).model_dump(mode="json")
                        != payload
                    ):
                        raise ValueError("Request ID already belongs to another idea")
                    return self.get(who, id)
        raise ValueError(
            "Daily research limit reached: 12 single-trial jobs per UTC day"
        )

    def heartbeat(self, who):
        id = "research-worker:" + str(int(self.clock().timestamp()) // 60)
        try:
            self.store.commit(
                *who,
                [
                    {
                        "kind": "heartbeat",
                        "id": id,
                        "parent": "research_worker",
                        "payload": {
                            "source": "research_queue",
                            "execution_active": False,
                        },
                    }
                ],
            )
        except Conflict:
            pass

    def next(self, who):
        self.heartbeat(who)
        for row in self.pending(who):
            item = self.get(who, row["id"])
            if item["status"] != "running":
                return self.process(who, row["id"])
        return {"status": "idle", "execution_active": False}

    def process(self, who, id):
        item = self.get(who, id)
        if item["result"] or item["status"] == "running":
            return item
        self.heartbeat(who)
        attempt = item["attempts"] + 1
        if attempt > MAX_ATTEMPTS:
            return self.finish(
                who,
                id,
                {
                    "status": "failed",
                    "reason": "Recovery attempt limit reached; inspect evidence before submitting another job",
                },
            )
        try:
            self.store.commit(
                *who,
                [
                    {
                        "kind": "research_job_claim",
                        "id": id + ":" + str(attempt),
                        "parent": id,
                        "payload": {
                            "attempt": attempt,
                            "lease_until": (
                                self.clock() + timedelta(seconds=LEASE_SECONDS)
                            ).isoformat(),
                        },
                    }
                ],
            )
        except Conflict:
            return self.get(who, id)
        try:
            plan = self.store.get(*who, "research_job_plan", id)
            plan = plan["payload"] if plan else self.prepare(who, id)
            result = execute_run(
                self.db,
                self.research,
                RunRequest.model_validate(plan["request"]),
                who,
                resume=True,
            )
            if result["payload"]["status"] != "completed":
                raise ValueError("Backtest failed; inspect the saved trial")
            report = result["payload"]["report"]
            return self.complete(who, id, plan, report)
        except (ValueError, HTTPException) as exc:
            reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
            return self.finish(who, id, {"status": "blocked", "reason": reason[:1500]})
        # Storage/process interruptions retain the lease for bounded recovery; no new trial is created.

    def prepare(self, who, id):
        body = Idea.model_validate(self.store.get(*who, "research_job", id)["payload"])
        if any(
            token in body.text.lower()
            for token in (
                "http://",
                "https://",
                "```",
                "\ndef ",
                "strategy(",
                "//@version",
            )
        ):
            raise ValueError(
                "Links and strategy code need a separately reviewed implementation; they are not fetched or executed"
            )
        interpretation = rules(body.text)
        usage = None
        if body.use_ai:
            interpretation, usage = self.ai_interpretation(who, id, body.text)
        if interpretation.template == "unsupported" or not interpretation.symbol:
            raise ValueError(interpretation.explanation)
        dataset = self.select_dataset(who, body, interpretation.symbol)
        dates = sorted({b.day for b in parse_csv(dataset["payload"]["csv"])})
        split = dates[min(len(dates) - 3, max(1, len(dates) * 2 // 3 - 1))]
        holdout = [d for d in dates if d > split]
        sid = str(uuid5(NAMESPACE_URL, "research-job:" + who[0] + id))
        request = RunRequest(
            request_id=UUID(id),
            dataset_id=dataset["id"],
            strategy_id=sid,
            template=interpretation.template,
            split_date=split,
            parameters=Parameters(),
        ).model_dump(mode="json")
        trials = self.research.list(*who, "trial")
        observed = len(trials) >= 100 or any(
            t["id"] != id
            and t["payload"]["dataset"]["symbol"] == interpretation.symbol
            and t["payload"]["request"]["template"] == interpretation.template
            and t["payload"]["request"]["split_date"] < holdout[-1]
            and t["payload"]["dataset"]["end"] >= holdout[0]
            for t in trials
        )
        for _ in range(4):
            existing = self.store.get(*who, "research_job_plan", id)
            if existing:
                return existing["payload"]
            state, version = self.db.read(*who)
            if len(state.strategies) >= 200:
                raise ValueError("Strategy registry limit reached")
            reservations = (
                [
                    (
                        "research-holdout:"
                        + interpretation.symbol
                        + ":"
                        + interpretation.template
                        + ":"
                        + month
                    )
                    for month in sorted({d[:7] for d in holdout})
                ]
                if dataset["payload"]["meta"]["kind"] == "historical"
                else []
            )
            reused = observed or any(
                self.store.get(*who, "receipt", key) is not None for key in reservations
            )
            rows = (
                []
                if reused
                else [
                    {
                        "kind": "receipt",
                        "id": key,
                        "parent": "research_holdout",
                        "payload": {"job_id": id},
                    }
                    for key in reservations
                ]
            )
            state.strategies.append(
                Strategy(
                    id=sid,
                    name=TEMPLATES[interpretation.template],
                    portfolio="day",
                    thesis=body.text,
                    stage="specified",
                )
            )
            plan = {
                "request": request,
                "strategy_id": sid,
                "interpretation": interpretation.model_dump(),
                "ai_usage": usage,
                "source": (
                    "AI template mapping"
                    if body.use_ai
                    else "rule-based template mapping"
                ),
                "lookback_days": body.lookback_days,
                "holdout_reused": reused,
                "implementation_sha256": implementation_hash(),
                "trial_units": 1,
                "parameters_policy": "fixed defaults; no parameter search",
                "dataset": dataset["payload"]["meta"],
                "cost_estimate_usd": None if body.use_ai else "0.00",
            }
            rows.append({"kind": "research_job_plan", "id": id, "payload": plan})
            try:
                self.store.commit(
                    *who,
                    rows,
                    expected=version,
                    state=state,
                    reason="Automatic research specification "
                    + id
                    + "; no paper promotion or activation",
                )
                return plan
            except Conflict:
                continue
        raise Unavailable()

    def ai_interpretation(self, who, id, text):
        key = "research-interpretation:" + id
        saved = self.store.get(*who, "receipt", key)
        if saved:
            return (
                Interpretation.model_validate(saved["payload"]["interpretation"]),
                saved["payload"]["usage"],
            )
        reservation = self.cio_budget.reserve(who, "research", id, self.clock())
        if not reservation.allowed:
            raise ValueError(
                f"Daily AI attempt limit reached ({format_allowance(reservation.remaining, reservation.limit)}); "
                "resubmit with rule-based interpretation"
            )
        try:
            interpretation, usage = interpret(text, self.config, self.ai_client)
        except Exception:
            try:
                self.cio_budget.release(who, reservation.attempt_id, self.clock())
            except Unavailable:
                logger.warning(
                    "Failed to release pending AI attempt %s after error; TTL will expire it",
                    reservation.attempt_id,
                )
            raise
        self.cio_budget.succeed(who, reservation.attempt_id, self.clock())
        self.store.commit(
            *who,
            [
                {
                    "kind": "receipt",
                    "id": key,
                    "parent": id,
                    "payload": {
                        "interpretation": interpretation.model_dump(),
                        "usage": usage,
                        "model": self.config.get("QE_CIO_MODEL"),
                        "cost_usd": None,
                    },
                }
            ],
        )
        return interpretation, usage

    def _dataset_span_days(self, meta) -> int:
        return (
            date.fromisoformat(meta["end"]) - date.fromisoformat(meta["start"])
        ).days

    def select_dataset(self, who, body, symbol):
        if body.dataset_id:
            data = self.research.get(*who, "dataset", body.dataset_id)
            if not data or data["payload"]["meta"]["symbol"] != symbol:
                raise ValueError("Choose an owned dataset matching the idea symbol")
            return data
        lookback = min(
            parse_research_lookback_days(body.lookback_days),
            MAX_RESEARCH_LOOKBACK_DAYS,
        )
        candidates = [
            r
            for r in self.research.list(*who, "dataset")
            if r["payload"]["meta"]["kind"] == "historical"
            and r["payload"]["meta"]["symbol"] == symbol
        ]
        # Weekends and market holidays can trim up to ~8 calendar days from both ends;
        # adjacent allowed lookback tiers are at least 30 calendar days apart.
        min_span = max(1, lookback - 10)
        covering = [
            r
            for r in candidates
            if self._dataset_span_days(r["payload"]["meta"]) >= min_span
        ]
        if covering:
            return self.research.get(*who, "dataset", covering[0]["id"])
        can_import = body.allow_import and (
            alpaca_paper_configured(self.config) or self.history_client is not None
        )
        if not can_import and candidates:
            return self.research.get(*who, "dataset", candidates[0]["id"])
        if not body.allow_import:
            raise ValueError(
                "No owned historical data; allow existing IEX import or supply a dataset"
            )
        id, payload = import_alpaca(
            AlpacaImport(symbol=symbol, lookback_days=lookback),
            self.config,
            self.history_client,
            clock=self.clock,
        )
        try:
            self.research.append(*who, "dataset", id, payload)
        except Conflict:
            pass
        return self.research.get(*who, "dataset", id)

    def finish(self, who, id, result):
        payload = {
            **result,
            "finished_at": self.clock().isoformat(),
            "execution_active": False,
            "paper_approved": False,
        }
        try:
            self.store.commit(
                *who, [{"kind": "research_job_result", "id": id, "payload": payload}]
            )
        except Conflict:
            pass
        return self.get(who, id)

    def complete(self, who, id, plan, report):
        reasons = gates(report, plan["holdout_reused"])
        historical = report["dataset"]["kind"] == "historical"
        waiver = (
            owner_override(
                report["dataset"].get("symbol"),
                plan["request"]["template"],
                report["holdout"]["metrics"],
                reasons,
                id,
            )
            if historical
            else None
        )
        target = (
            "validated" if not reasons else "backtested" if historical else "specified"
        )
        for _ in range(4):
            old = self.store.get(*who, "research_job_result", id)
            if old:
                return self.get(who, id)
            state, version = self.db.read(*who)
            strategy = next(
                (s for s in state.strategies if s.id == plan["strategy_id"]), None
            )
            if not strategy or strategy.stage not in ("specified", "backtested"):
                return self.finish(
                    who,
                    id,
                    {
                        "status": "completed",
                        "run_id": id,
                        "stage_updated": False,
                        "reason": "Strategy changed manually; automatic stage changes skipped",
                        "validation_reasons": reasons,
                    },
                )
            if plan["implementation_sha256"] != implementation_hash():
                return self.finish(
                    who,
                    id,
                    {
                        "status": "blocked",
                        "run_id": id,
                        "reason": "Implementation changed; create a new research job",
                    },
                )
            evidence = json.dumps(
                {
                    "run_id": id,
                    "implementation_sha256": report["implementation_sha256"],
                    "dataset_sha256": report["dataset"]["sha256"],
                    "holdout": report["holdout"]["metrics"],
                    "validation_reasons": reasons,
                    "trial_units": 1,
                },
                sort_keys=True,
            )
            updated = state
            if historical:
                values = {
                    "stage": "backtested",
                    "evidence": evidence,
                    "held_out_trades": report["holdout"]["metrics"]["trades"],
                    "costs_modeled": True,
                    "trials": 1,
                }
                updated = transition(
                    updated,
                    Command(
                        version=version,
                        action="strategy",
                        target=strategy.id,
                        reason="Recorded engine-generated research evidence",
                        values=values,
                    ),
                    who[0],
                    self.clock(),
                )
                if target == "validated":
                    updated = transition(
                        updated,
                        Command(
                            version=version,
                            action="strategy",
                            target=strategy.id,
                            reason="Passed automatic research gates",
                            values={"stage": "validated"},
                        ),
                        who[0],
                        self.clock(),
                    )
            if waiver:
                log_override(waiver, "research completion " + id)
            if waiver and waiver["applied"]:
                # Audit record only: the stage stays "backtested". Promotion, enabling and
                # approval remain separate human actions and the other gates are unchanged.
                index = next(i for i, s in enumerate(updated.strategies) if s.id == strategy.id)
                record = {
                    k: waiver[k]
                    for k in (
                        "scope", "symbol", "template", "approved_by", "approved_on", "run_id",
                        "gate_failures", "waived", "min_trades", "max_drawdown_pct", "metrics", "note",
                    )
                }
                updated.strategies[index] = Strategy.model_validate(
                    updated.strategies[index].model_dump() | {"owner_override": record}
                )
                updated = State.model_validate(updated.model_dump())
            result = {
                "status": "completed",
                "run_id": id,
                "stage": target,
                "stage_updated": historical,
                "validation_reasons": reasons,
                "owner_override": waiver,
                "metrics": {
                    key: report[key]["metrics"] for key in ("development", "holdout")
                },
                "finished_at": self.clock().isoformat(),
                "execution_active": False,
                "paper_approved": False,
                "trial_units": 1,
            }
            rec = new_proposal(
                "research",
                "Research completed · " + TEMPLATES[plan["request"]["template"]],
                "Evidence recorded automatically. "
                + (
                    "Ready for human paper review; no approval or activation performed."
                    if not reasons
                    else "Validation is incomplete: " + "; ".join(reasons)
                )
                + (
                    f" Owner override on file ({waiver['scope']} only, approved {waiver['approved_by']} {waiver['approved_on']}): gate failed, waived for paper review; promotion and approval still required."
                    if waiver and waiver["applied"]
                    else ""
                ),
                version + (1 if historical else 0),
                evidence=[
                    "Research run " + id,
                    "One recorded trial; fixed parameters; costs modeled",
                ],
                risks=[
                    "Historical validation does not guarantee future results",
                    "Paper promotion and activation require separate human approvals",
                ],
                affected=[strategy.id],
            )
            rec["research_run_id"] = id
            rec["source"] = "automated_research"
            if plan["source"] == "AI template mapping":
                rec["estimated_cost_usd"] = None
                rec["cost_basis"] = (
                    "Optional AI interpretation was requested. Token usage is recorded in the job plan; dollar cost is not computed."
                )
            rows = [
                {"kind": "research_job_result", "id": id, "payload": result},
                {"kind": "recommendation", "id": rec["id"], "payload": rec},
            ]
            try:
                self.store.commit(
                    *who,
                    rows,
                    expected=version,
                    state=updated if historical else None,
                    reason="Automatic research evidence and stages "
                    + id
                    + "; paper approval unchanged",
                )
                return self.get(who, id)
            except Conflict:
                continue
        raise Unavailable()
