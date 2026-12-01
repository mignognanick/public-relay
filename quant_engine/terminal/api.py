from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query

from quant_engine.gex.service import GexService
from quant_engine.backtesting.data import parse_csv, timestamp
from quant_engine.backtesting.models import RunRequest
from quant_engine.terminal.charts import live_bars, projection, research_events
from quant_engine.paper.telemetry import WorkerReport, execution_status
from quant_engine.terminal.models import AgentMemo, Decision, Intent, VisualEvent
from quant_engine.terminal.recommendations import (
    AGENTS,
    RecommendationService,
    new_proposal,
    plan,
)
from quant_engine.terminal.store import TerminalStore
from quant_engine.dashboard.store import Conflict


def router(database, identity, config, run_research, history_client=None):
    api = APIRouter(prefix="/api/terminal")
    store = TerminalStore(database) if database else None
    service = RecommendationService(store, database) if database else None

    def current(who, id):
        try:
            return service.current(who, id)
        except LookupError:
            raise HTTPException(404, "Recommendation not found") from None

    @api.get("/overview")
    def overview(who=Depends(identity)):
        rows = store.list(*who, "recommendation", limit=100)
        recs = [service.current(who, r["id"]) for r in rows]
        recs.sort(
            key=lambda r: (r["status"] != "pending", r["priority"], r["created_at"])
        )
        now = datetime.now(timezone.utc)
        heartbeats = {}
        for row in store.list(*who, "heartbeat"):
            heartbeats.setdefault(row["parent"], row)
        agents = []
        for name in AGENTS:
            heartbeat = heartbeats.get(name)
            fresh = heartbeat and now - timestamp(heartbeat["created_at"]) < timedelta(
                minutes=10
            )
            agents.append(
                {
                    "id": name,
                    "status": (
                        (
                            heartbeat["payload"].get("status", "cycle_received")
                            if heartbeat["payload"].get("source") == "shadow_worker"
                            else "memo_received"
                        )
                        if fresh
                        else "not_connected"
                    ),
                    "last_seen": heartbeat["created_at"] if heartbeat else None,
                    "detail": (
                        (
                            "Recent order-free shadow cycle; not execution acknowledgement"
                            if heartbeat["payload"].get("source") == "shadow_worker"
                            else "Owner-authenticated memo received; no independent worker heartbeat verification"
                        )
                        if fresh
                        else "No fresh agent memo"
                    ),
                }
            )
        return {
            "recommendations": recs,
            "agents": agents,
            "execution": execution_status(store, who, database.read(*who)[1], now),
            "planner": "deterministic_fallback",
            "model_connected": False,
            "streaming": "polling_available_when_market_provider_connected",
        }

    @api.post("/command")
    def command(body: Intent, who=Depends(identity)):
        state, version = database.read(*who)
        return service.create(who, plan(body, state, version, service.research, who))

    @api.get("/recommendations/{id}")
    def recommendation(id: str, who=Depends(identity)):
        return {
            "recommendation": current(who, id),
            "history": store.list(*who, "decision", parent=id),
        }

    @api.post("/recommendations/{id}/decision")
    def decision(id: str, body: Decision, who=Depends(identity)):
        current(who, id)
        try:
            return service.decide(who, id, body)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @api.post("/recommendations/{id}/run")
    def run(id: str, who=Depends(identity)):
        rec = current(who, id)
        if rec["status"] != "approved" or rec["action"]["type"] != "research":
            raise HTTPException(409, "Approve this research configuration first")
        old = service.research.get(*who, "trial", id)
        if not old and datetime.now(timezone.utc) >= timestamp(rec["expires_at"]):
            raise HTTPException(
                409, "Approved research request expired; propose a new plan"
            )
        return run_research(
            RunRequest.model_validate({"request_id": id, **rec["action"]["request"]}),
            who,
        )

    @api.post("/paper-worker/report")
    def worker_report(body: WorkerReport, who=Depends(identity)):
        now = datetime.now(timezone.utc)
        if body.observed_at.tzinfo is None or not timedelta(0) <= now - body.observed_at <= timedelta(seconds=60):
            raise HTTPException(422, "Worker report must be timestamped within the last minute")
        payload = body.model_dump(mode="json")
        existing = store.get(*who, "heartbeat", str(body.id))
        if existing:
            if existing["parent"] != "paper_execution" or existing["payload"] != payload:
                raise Conflict()
        else:
            store.commit(*who, [{"kind": "heartbeat", "id": str(body.id),
                                "parent": "paper_execution", "payload": payload}])
        return {"received": True, "execution_authorized": False}

    @api.post("/agents/memos")
    def memo(body: AgentMemo, who=Depends(identity)):
        state, version = database.read(*who)
        now = datetime.now(timezone.utc)
        if body.configuration_version != version:
            raise Conflict()
        if (
            body.expires_at.tzinfo is None
            or not now < body.expires_at <= now + timedelta(days=7)
        ):
            raise HTTPException(
                422, "Memo requires a future expiration within seven days"
            )
        if not set(body.affected_strategies) <= {s.id for s in state.strategies}:
            raise HTTPException(422, "Unknown affected strategy")
        rec = new_proposal(
            body.agent,
            body.title,
            body.summary,
            version,
            evidence=body.evidence,
            risks=body.risks,
            affected=body.affected_strategies,
        )
        rec.update(
            source="owner_authenticated_agent_memo",
            expires_at=body.expires_at.isoformat(),
            estimated_cost_usd=(
                str(body.estimated_cost_usd)
                if body.estimated_cost_usd is not None
                else None
            ),
        )
        store.commit(
            *who,
            [
                {"kind": "recommendation", "id": rec["id"], "payload": rec},
                {
                    "kind": "heartbeat",
                    "id": str(uuid4()),
                    "parent": body.agent,
                    "payload": {"source": "memo_received"},
                },
            ],
        )
        return rec

    @api.post("/visualizations")
    def record(body: VisualEvent, who=Depends(identity)):
        state, version = database.read(*who)
        if body.configuration_version > version:
            raise HTTPException(422, "Unknown future configuration version")
        if body.strategy_id not in {s.id for s in state.strategies}:
            raise HTTPException(422, "Unknown strategy")
        payload = body.model_dump(mode="json")
        existing = store.get(*who, "visualization", str(body.id))
        if existing:
            if existing["payload"] != payload:
                raise Conflict()
            return existing
        store.commit(
            *who,
            [
                {
                    "kind": "visualization",
                    "id": str(body.id),
                    "parent": body.symbol,
                    "payload": payload,
                }
            ],
        )
        return store.get(*who, "visualization", str(body.id))

    @api.get("/visualizations")
    def events(symbol: str | None = None, who=Depends(identity)):
        return store.list(*who, "visualization", parent=symbol, limit=500)

    @api.get("/chart")
    def chart(
        dataset_id: str | None = None,
        run_id: str | None = None,
        symbol: str = Query(default="SPY", pattern=r"^[A-Z0-9.\-]{1,16}$"),
        as_of: datetime | None = None,
        live: bool = False,
        gex_scope: str | None = None,
        who=Depends(identity),
    ):
        now = datetime.now(timezone.utc)
        if as_of is not None and (as_of.tzinfo is None or as_of > now):
            raise HTTPException(
                422, "Replay time must be timezone-aware and not in the future"
            )
        cutoff = as_of or now
        events = []
        params = {}
        kind = "historical"
        source = ""
        bars = []
        if run_id:
            trial = service.research.get(*who, "trial", run_id)
            result = service.research.get(*who, "result", run_id)
            if not trial or not result or result["payload"]["status"] != "completed":
                raise HTTPException(404, "Completed owned research run not found")
            dataset_id = trial["payload"]["request"]["dataset_id"]
            params = trial["payload"]["request"]["parameters"]
            events = research_events(result["payload"]["report"], trial["payload"])
        if dataset_id:
            dataset = service.research.get(*who, "dataset", dataset_id)
            if not dataset:
                raise HTTPException(404, "Dataset not found")
            bars = parse_csv(dataset["payload"]["csv"])
            meta = dataset["payload"]["meta"]
            symbol = meta["symbol"]
            source = meta["source"]
            kind = "simulated" if meta["kind"] == "synthetic" else "historical"
        elif live:
            bars, source = live_bars(symbol, config, history_client)
            kind = "delayed"
        else:
            candidates = [
                r
                for r in service.research.list(*who, "dataset")
                if r["payload"]["meta"]["symbol"] == symbol
                and r["payload"]["meta"]["kind"] == "historical"
            ]
            if candidates:
                dataset = service.research.get(*who, "dataset", candidates[0]["id"])
                bars = parse_csv(dataset["payload"]["csv"])
                source = dataset["payload"]["meta"]["source"]
            else:
                source = (
                    "No owned historical data for "
                    + symbol
                    + ". Import data or connect the existing market-data provider."
                )
        events += [
            r["payload"] for r in store.list(*who, "visualization", parent=symbol)
        ]
        gex = GexService(database).context(who, symbol, gex_scope, cutoff) if gex_scope in ('0dte', '0_30d') else None
        if gex and gex['status'] == 'available':
            snapshot = gex['snapshot']
            events.append(dict(id=snapshot['id'], kind='observation', source='gex_research',
                strategy_id='observational', strategy_version=snapshot['methodology'],
                timestamp=snapshot['available_at'], available_at=snapshot['available_at'],
                data_as_of=snapshot['spot_at'], data_kind='delayed', market_regime='unknown',
                risk_decision='not_evaluated', configuration_version=0,
                reasoning='Indicative signed-OI estimate; no dealer inventory or support/resistance inference',
                levels={'gamma_node_'+str(i): n['strike'] for i,n in enumerate(snapshot['selected_nodes'])},
                indicators={}, trendlines={}, broker_result={}))
        projected = projection(
            bars,
            cutoff,
            events,
            params.get("opening_minutes", 15),
            params.get("ema_period", 20),
        )
        return {
            **projected,
            "gex_context": gex,
            "symbol": symbol,
            "data_kind": kind,
            "source": source,
            "status": "available" if projected["candles"] else "unavailable",
            "streaming": bool(live and bars),
            "poll_interval_seconds": 30,
            "provider_verified": False,
            "first_available_at": (
                (bars[0].start + timedelta(minutes=5)).isoformat() if bars else None
            ),
            "last_available_at": (
                (bars[-1].start + timedelta(minutes=5)).isoformat() if bars else None
            ),
            "freshness_seconds": (
                int((now - bars[-1].start - timedelta(minutes=5)).total_seconds())
                if bars
                else None
            ),
        }

    return api
