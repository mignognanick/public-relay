"""Shared idempotent research execution, used by manual and queued jobs."""

import hashlib
import json
from fastapi import HTTPException
from pydantic import ValidationError
from quant_engine.backtesting.engine import (
    ENGINE_VERSION,
    RULES,
    TEMPLATES,
    implementation_hash,
    run_backtest,
)
from quant_engine.dashboard.store import Conflict


def execute_run(database, store, body, who, resume=False):
    record_id = str(body.request_id)
    request_json = body.model_dump(mode="json")
    old = store.get(*who, "trial", record_id)
    if old:
        if old["payload"]["request"] != request_json:
            raise HTTPException(409, "This request ID belongs to different inputs")
        saved = store.get(*who, "result", record_id)
        if saved:
            return saved
        if not resume:
            raise HTTPException(
                409,
                "Trial already recorded but not completed; refresh history before starting a new trial",
            )
        if old["payload"]["implementation_sha256"] != implementation_hash():
            raise HTTPException(
                409, "Research implementation changed; create a new trial"
            )
    try:
        state, version = database.read(*who)
    except ValidationError:
        raise HTTPException(503, "Stored registry is invalid") from None
    strategy = next((s for s in state.strategies if s.id == body.strategy_id), None)
    if strategy is None or strategy.stage == "archived":
        raise HTTPException(422, "Choose an existing, non-archived strategy")
    if strategy.portfolio != "day":
        raise HTTPException(
            422, "These templates are intraday only; choose a day-trading strategy"
        )
    if strategy.name != TEMPLATES[body.template]:
        raise HTTPException(
            422,
            "The selected template must match its registered ORB/VWAP strategy name",
        )
    dataset = store.get(*who, "dataset", body.dataset_id)
    if dataset is None:
        raise HTTPException(404, "Dataset not found")
    snapshot = strategy.model_dump(mode="json")
    spec = {
        "template": body.template,
        "parameters": request_json["parameters"],
        "rules": RULES,
        "engine_version": ENGINE_VERSION,
    }
    spec_hash = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
    trial = {
        "request": request_json,
        "strategy_snapshot": snapshot,
        "configuration_version": version,
        "strategy_version": spec_hash,
        "implementation_sha256": implementation_hash(),
        "dataset": dataset["payload"]["meta"],
        "actor": who[0],
        "specification": spec,
        "trial_units": 1,
        "reason": "User-requested underlying-share research; no promotion or orders",
    }
    if not old:
        store.append(*who, "trial", record_id, trial)
    try:
        report = run_backtest(dataset["payload"], body)
    except ValueError as exc:
        failed = {"status": "failed", "error": str(exc), "trial_id": record_id}
        store.append(*who, "result", record_id, failed)
        raise HTTPException(422, str(exc)) from None
    completed = {
        "status": "completed",
        "trial_id": record_id,
        "report": report,
        "metrics": {p: report[p]["metrics"] for p in ("development", "holdout")},
    }
    try:
        store.append(*who, "result", record_id, completed)
    except Conflict:
        if not store.get(*who, "result", record_id):
            raise
    return store.get(*who, "result", record_id)
