"""Authenticated Alpha Center API for research queue, correlation, allocation, and ensembles.

Strictly paper-only and research-only:
- Never places brokerage orders or modifies production credentials.
- Never auto-promotes or enables strategies; paper permissions change only through /api/commands.
- Preserves independent RiskEngine defaults, manual regime overrides, portfolios, and Tax Center.
"""
from __future__ import annotations

import math
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal, Mapping
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from alpha.allocator import AllocationConstraints, AllocationModel, AllocationResult, compute_allocation
from alpha.correlation import CorrelationReport, compute_correlation_report
from alpha.ensemble import compare_allocation_models, evaluate_ensemble
from alpha.registry import AlphaDefinition, AlphaRegistry, DailyAlphaReturn
from quant_engine.backtesting.alpaca import (
    DEFAULT_ALPHA_LOOKBACK_DAYS,
    DataUnavailable,
    alpaca_paper_configured,
    fetch_alpaca_daily_feature_store,
)
from quant_engine.backtesting.symbols import DEFAULT_ALPHA_UNIVERSE, validate_alpha_universe_symbol
from quant_engine.dashboard.alpha_store import AlphaStore
from research.experiment_runner import ExperimentRecord
from research.feature_store import (
    FeatureStore,
    generate_synthetic_us_equity_dataset,
    parse_daily_ohlcv_csv,
)
from research.library import ACADEMIC_SOURCES, AcademicSource, ZERO, _never, dec_str
from research.orchestrator import (
    ResearchBudget,
    ResearchHypothesis,
    ResearchOrchestrator,
    default_seed_hypotheses,
)
from research.strategy_catalog import STRATEGY_CATALOG, list_catalog
from research.validator import _compute_benchmark_and_regimes

DatasetMode = Literal["auto", "alpaca_iex", "synthetic_demo", "csv"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class RunCycleRequest(StrictModel):
    max_steps: int = Field(default=5, ge=1, le=5, strict=True)
    max_trials_per_hypothesis: int = Field(default=2, ge=1, le=10, strict=True)
    max_compute_seconds: float = Field(default=25.0, gt=0.5, le=120.0)
    max_ai_tokens: int = Field(default=50000, ge=0, le=500000, strict=True)
    max_ai_cost_usd: Decimal = Field(default=Decimal("2.00"), ge=0, le=Decimal("100.00"), decimal_places=2)
    dataset_mode: DatasetMode = "auto"
    lookback_days: int = Field(default=DEFAULT_ALPHA_LOOKBACK_DAYS, ge=90, le=730, strict=True)
    symbols: list[str] | None = Field(default=None, min_length=2, max_length=12)
    csv: str = Field(default="", max_length=3_000_000)
    csv_source: str = Field(default="User-supplied daily OHLCV CSV", max_length=300)
    csv_kind: Literal["historical", "synthetic"] = "historical"


class AllocationPreviewRequest(StrictModel):
    model: AllocationModel
    max_weight: Decimal = Field(default=Decimal("0.50"), gt=0, le=1, decimal_places=2)
    max_turnover: Decimal = Field(default=Decimal("0.50"), gt=0, le=2, decimal_places=2)
    shrinkage: float = Field(default=0.25, ge=0.0, le=1.0)
    reason: str = Field(default="Research allocation preview", min_length=3, max_length=500)


class BudgetUpdateRequest(StrictModel):
    max_experiments: int = Field(default=5, ge=1, le=50, strict=True)
    max_trials_per_hypothesis: int = Field(default=3, ge=1, le=20, strict=True)
    max_compute_seconds: float = Field(default=30.0, gt=1.0, le=300.0)
    max_ai_tokens: int = Field(default=50000, ge=0, le=1_000_000, strict=True)
    max_ai_cost_usd: Decimal = Field(default=Decimal("2.00"), ge=0, le=Decimal("250.00"), decimal_places=2)


def _source_row(src: AcademicSource) -> dict[str, Any]:
    return {
        "source_id": src.source_id,
        "title": src.title,
        "authors": list(src.authors),
        "publication_year": int(src.year),
        "primary_url": src.primary_url,
        "secondary_url": src.secondary_url or None,
        "section": src.section,
        "equation_numbers": list(src.equation_numbers),
        "formula_summary": src.formula_summary,
        "verified_notes": src.verified_notes,
        "adaptations": list(src.adaptations_for_us_equities),
    }


def _hypothesis_row(hyp: ResearchHypothesis, budget_used: Mapping[str, object]) -> dict[str, Any]:
    return {
        "hypothesis_id": hyp.hypothesis_id,
        "source_id": hyp.source_id,
        "title": hyp.title,
        "thesis": hyp.thesis,
        "portfolio": hyp.portfolio,
        "strategy_key": hyp.strategy_key,
        "status": hyp.status,
        "budget_used": dict(budget_used),
        "rejection_reasons": list(hyp.rejection_reasons),
        "param_grid": list(hyp.param_grid),
        "formula_verified": bool(hyp.formula_verified),
        "causality_verified": bool(hyp.causality_verified),
        "experiment_id": hyp.experiment_id,
        "step_log": list(hyp.step_log),
    }


def _alpha_row(defn: AlphaDefinition) -> dict[str, Any]:
    return {
        "alpha_id": defn.alpha_id,
        "version": int(defn.version),
        "name": defn.name,
        "strategy_key": defn.strategy_key,
        "source_id": defn.source_id,
        "portfolio": defn.portfolio,
        "execution": "PAPER",
        "deployment_status": defn.deployment_status,
        "research_only": bool(defn.research_only),
        "allow_inversion": bool(defn.allow_inversion),
        "spec_hash": defn.spec_hash,
        "parameters": dict(defn.parameters),
        "metadata": dict(defn.metadata),
        "approved_by": defn.approved_by,
    }


def _experiment_row(exp: ExperimentRecord, dataset_source: str) -> dict[str, Any]:
    verdict_dict = exp.verdict.to_dict() if exp.verdict else None
    holdout_dict = verdict_dict.get("holdout", {}) if isinstance(verdict_dict, dict) else {}
    metrics_dict = holdout_dict.get("metrics", {}) if isinstance(holdout_dict, dict) else {}
    regime_perf = holdout_dict.get("regime_performance", {}) if isinstance(holdout_dict, dict) else {}
    tax_impact = holdout_dict.get("tax_impact", {}) if isinstance(holdout_dict, dict) else {}
    walk_forward = (
        {
            "folds": verdict_dict.get("walk_forward_folds", []),
            "mean_sharpe": verdict_dict.get("walk_forward_mean_sharpe"),
        }
        if isinstance(verdict_dict, dict)
        else {}
    )
    max_corr = (
        round(float(exp.max_corr_with_registry), 6)
        if exp.max_corr_with_registry is not None and math.isfinite(exp.max_corr_with_registry)
        else None
    )
    return {
        "experiment_id": exp.experiment_id,
        "hypothesis_id": exp.hypothesis_id,
        "alpha_id": exp.alpha_id,
        "alpha_version": int(exp.alpha_version) if exp.alpha_version > 0 else None,
        "strategy_key": exp.strategy_key,
        "source_id": exp.source_id,
        "dataset_id": exp.dataset_id,
        "dataset_kind": exp.dataset_kind,
        "dataset_source": dataset_source,
        "status": exp.status,
        "trial_count": max(1, int(exp.trial_count)),
        "causality_passed": bool(exp.verdict.causality_passed) if exp.verdict else False,
        "costs_modeled": True,
        "held_out_trades": max(0, int(exp.verdict.held_out_trades)) if exp.verdict else 0,
        "metrics": metrics_dict if isinstance(metrics_dict, dict) else {},
        "walk_forward": walk_forward,
        "holdout": holdout_dict if isinstance(holdout_dict, dict) else {},
        "regime_performance": regime_perf if isinstance(regime_perf, dict) else {},
        "tax_impact": tax_impact if isinstance(tax_impact, dict) else {},
        "budget_cost": {
            "compute_seconds": round(max(0.0, float(exp.compute_seconds)), 4),
            "trials": max(1, int(exp.trial_count)),
        },
        "rejection_reasons": (
            list(exp.verdict.rejection_reasons)
            if exp.verdict
            else ([exp.error] if exp.error else [])
        ),
        "selected_params": dict(exp.selected_params),
        "trials_tested": list(exp.trials_tested),
        "verdict": verdict_dict,
        "max_corr_with_registry": max_corr,
        "compute_seconds": round(max(0.0, float(exp.compute_seconds)), 4),
        "error": exp.error,
    }


def _daily_return_row(row: DailyAlphaReturn) -> dict[str, Any]:
    return {
        "alpha_id": row.alpha_id,
        "alpha_version": int(row.version),
        "trade_date": row.trade_date,
        "gross_return": dec_str(row.gross_return),
        "net_return": dec_str(row.net_return),
        "turnover": dec_str(max(ZERO, row.turnover)),
        "regime": row.regime,
        "is_synthetic": bool(row.is_synthetic),
    }


def _approval_row(exp: ExperimentRecord) -> dict[str, Any]:
    recommended = bool(exp.verdict and exp.verdict.recommended_for_paper)
    return {
        "approval_id": f"appr-{exp.experiment_id}",
        "alpha_id": exp.alpha_id,
        "alpha_version": int(exp.alpha_version),
        "experiment_id": exp.experiment_id,
        "execution": "PAPER",
        "validation_status": "recommended_for_paper" if recommended else "rejected",
        "paper_approved": False,
        "approved_by": None,
        "held_out_trades": max(0, int(exp.verdict.held_out_trades)) if exp.verdict else 0,
        "trial_count": max(1, int(exp.trial_count)),
        "rejection_reasons": (
            list(exp.verdict.rejection_reasons)
            if exp.verdict
            else ([exp.error] if exp.error else [])
        ),
        "reason": "Automated controlled research validation; human review required before paper approval.",
    }


def _correlation_row(matrix_id: str, as_of_date: str, corr: CorrelationReport) -> dict[str, Any]:
    corr_dict = corr.to_dict()
    cond = corr.condition_number
    if cond is not None and (not math.isfinite(cond) or abs(cond) >= 1e17):
        cond = None
    return {
        "matrix_id": matrix_id,
        "as_of_date": as_of_date,
        "window_days": max(5, len(corr.dates_covered)),
        "alpha_ids": list(corr.alpha_ids),
        "correlation_matrix": [[round(float(v), 6) for v in row] for row in corr.correlation_matrix],
        "covariance_matrix": [[round(float(v), 10) for v in row] for row in corr.regularized_covariance],
        "shrinkage": round(float(corr.shrinkage), 6),
        "condition_number": round(float(cond), 4) if cond is not None else None,
        "diagnostics": {
            "dates_covered": list(corr.dates_covered),
            "observations": len(corr.dates_covered),
            "daily_volatilities": corr_dict["daily_volatilities"],
            "annualized_volatilities": corr_dict["annualized_volatilities"],
            "zero_variance_alphas": list(corr.zero_variance_alphas),
            "insufficient_overlap_pairs": [list(p) for p in corr.insufficient_overlap_pairs],
            "is_singular": bool(corr.is_singular),
            "effective_independent_alphas": round(float(corr.effective_independent_alphas), 4),
            "avg_abs_pairwise_correlation": round(float(corr.avg_abs_pairwise_correlation), 4),
        },
    }


def _allocation_row(
    allocation_id: str,
    as_of_date: str,
    alloc: AllocationResult,
    reason: str,
    *,
    constraints: AllocationConstraints | None = None,
    previous_weights: Mapping[str, Decimal] | None = None,
) -> dict[str, Any]:
    alloc_dict = alloc.to_dict()
    constraints_applied = (
        {
            "max_weight": str(constraints.max_weight),
            "max_turnover": str(constraints.max_turnover),
            "shrinkage": float(constraints.shrinkage),
            "min_observations": int(constraints.min_observations),
        }
        if constraints is not None
        else {}
    )
    return {
        "allocation_id": allocation_id,
        "model": alloc.model,
        "execution": "PAPER",
        "research_only": bool(alloc.research_only),
        "as_of_date": as_of_date,
        "weights": alloc_dict["weights"],
        "previous_weights": {k: dec_str(v) for k, v in previous_weights.items()} if previous_weights else {},
        "turnover": alloc_dict["turnover"],
        "constraints_applied": constraints_applied,
        "diagnostics": {
            **(alloc_dict["diagnostics"] if isinstance(alloc_dict["diagnostics"], dict) else {}),
            "raw_weights": alloc_dict["raw_weights"],
            "excluded_alphas": alloc_dict["excluded_alphas"],
            "inversion_blocked_alphas": alloc_dict["inversion_blocked_alphas"],
            "warnings": alloc_dict["warnings"],
        },
        "reason": reason[:600],
    }


def _dedupe_latest_hypotheses(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_strategy: dict[str, dict[str, Any]] = {}
    extras: list[dict[str, Any]] = []
    for rec in records:
        payload = rec["payload"]
        key = str(payload.get("strategy_key", ""))
        if not key:
            extras.append(payload)
            continue
        if key not in by_strategy:
            by_strategy[key] = payload
    ordered = [by_strategy[k] for k in STRATEGY_CATALOG if k in by_strategy]
    for k, payload in by_strategy.items():
        if k not in STRATEGY_CATALOG:
            ordered.append(payload)
    ordered.extend(extras)
    return ordered


def _dedupe_latest_alphas(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for rec in records:
        payload = dict(rec["payload"])
        aid = str(payload.get("alpha_id", ""))
        if not aid:
            continue
        if not payload.get("name"):
            payload["name"] = aid
        ver = int(payload.get("version", 0))
        prev = by_id.get(aid)
        if prev is None or ver > int(prev.get("version", 0)):
            by_id[aid] = payload
    return [by_id[k] for k in sorted(by_id)]


def _normalize_allocation_payload(payload: dict[str, Any]) -> dict[str, Any]:
    out = dict(payload)
    diag = out.get("diagnostics")
    if isinstance(diag, dict) and "warnings" not in out:
        out["warnings"] = list(diag.get("warnings", []))
    return out


def _load_bundle_state(alpha_store: AlphaStore, who: tuple[str, str]) -> dict[str, object]:
    """Assemble persisted Alpha Center state for `who`."""
    saved_budget = alpha_store.get_latest_snapshot(*who, "budget")
    budget = saved_budget["payload"] if saved_budget else ResearchBudget().to_dict()
    saved_usage = alpha_store.get_latest_snapshot(*who, "budget_usage")
    usage = (
        saved_usage["payload"]
        if saved_usage
        else {
            "experiments_run": 0,
            "trials_run": 0,
            "compute_seconds": 0.0,
            "ai_tokens_used": 0,
            "ai_cost_usd": "0.000000",
        }
    )
    saved_dataset = alpha_store.get_latest_snapshot(*who, "dataset_meta")
    dataset_meta = saved_dataset["payload"] if saved_dataset else None

    hyp_records = alpha_store.list(*who, "hypothesis", limit=100)
    if hyp_records:
        queue = _dedupe_latest_hypotheses(hyp_records)
    else:
        queue = [h.to_dict() for h in default_seed_hypotheses()]

    alpha_records = _dedupe_latest_alphas(alpha_store.list(*who, "alpha", limit=200))
    experiments = [r["payload"] for r in alpha_store.list(*who, "experiment", limit=100)]
    allocations = [_normalize_allocation_payload(r["payload"]) for r in alpha_store.list(*who, "allocation", limit=50)]
    returns_blob = alpha_store.get_latest_snapshot(*who, "return_matrix")
    benchmark_blob = alpha_store.get_latest_snapshot(*who, "benchmark_returns")
    regime_blob = alpha_store.get_latest_snapshot(*who, "regime_by_date")

    raw_returns: dict[str, dict[str, Decimal]] = {}
    if returns_blob:
        for aid, series in returns_blob["payload"].items():
            raw_returns[aid] = {d: Decimal(str(v)) for d, v in series.items()}

    bench_returns: dict[str, Decimal] | None = None
    if benchmark_blob:
        bench_returns = {d: Decimal(str(v)) for d, v in benchmark_blob["payload"].items()}

    regime_by_date: dict[str, str] | None = None
    if regime_blob:
        regime_by_date = dict(regime_blob["payload"])

    return {
        "budget": budget,
        "usage": usage,
        "dataset": dataset_meta,
        "queue": queue,
        "alphas": alpha_records,
        "experiments": experiments,
        "allocations": allocations,
        "raw_returns": raw_returns,
        "benchmark_returns": bench_returns,
        "regime_by_date": regime_by_date,
    }


def _build_overview_payload(
    database,
    alpha_store: AlphaStore,
    who: tuple[str, str],
    config: Mapping[str, str],
) -> dict[str, object]:
    try:
        state, version = database.read(*who)
    except ValidationError:
        raise HTTPException(503, "Stored configuration is invalid") from None

    bundle = _load_bundle_state(alpha_store, who)
    raw_returns: dict[str, dict[str, Decimal]] = bundle["raw_returns"]  # type: ignore[assignment]
    bench_returns: dict[str, Decimal] | None = bundle["benchmark_returns"]  # type: ignore[assignment]
    regime_by_date: dict[str, str] | None = bundle["regime_by_date"]  # type: ignore[assignment]
    experiments: list[dict[str, object]] = bundle["experiments"]  # type: ignore[assignment]
    allocations: list[dict[str, object]] = bundle["allocations"]  # type: ignore[assignment]
    alpaca_ready = alpaca_paper_configured(config)

    selected_model: AllocationModel = state.allocation_model
    corr_report = compute_correlation_report(raw_returns) if raw_returns else compute_correlation_report({})

    ensemble_comparison = (
        compare_allocation_models(
            raw_returns,
            lookback_days=30,
            rebalance_every=5,
            benchmark_returns=bench_returns,
            regime_by_date=regime_by_date,
        )
        if raw_returns
        else {}
    )

    active_ensemble = ensemble_comparison.get(selected_model)
    proposed_allocations = {m: rep["latest_allocation"] for m, rep in ensemble_comparison.items()}
    current_allocation = (
        allocations[0]
        if allocations
        else (proposed_allocations.get(selected_model) if proposed_allocations else None)
    )

    # Aggregate latest regime performance across registered alphas and selected ensemble
    regime_matrix: dict[str, dict[str, object]] = {}
    for exp in experiments:
        aid = str(exp.get("alpha_id") or exp.get("strategy_key") or "")
        if not aid or aid in regime_matrix:
            continue
        reg_perf = exp.get("regime_performance")
        if not isinstance(reg_perf, dict) or not reg_perf:
            verdict = exp.get("verdict")
            if isinstance(verdict, dict):
                holdout = verdict.get("holdout", {})
                reg_perf = holdout.get("regime_performance", {}) if isinstance(holdout, dict) else {}
        if isinstance(reg_perf, dict) and reg_perf:
            regime_matrix[aid] = reg_perf
    if active_ensemble and active_ensemble.get("regime_performance"):
        regime_matrix[f"ensemble_{selected_model}"] = active_ensemble["regime_performance"]

    failed_or_rejected = [
        {
            "experiment_id": e.get("experiment_id"),
            "alpha_id": e.get("alpha_id"),
            "strategy_key": e.get("strategy_key"),
            "status": e.get("status"),
            "dataset_kind": e.get("dataset_kind"),
            "dataset_source": e.get("dataset_source", ""),
            "trial_count": e.get("trial_count"),
            "rejection_reasons": e.get("rejection_reasons", []),
            "created_at": e.get("created_at"),
        }
        for e in experiments
        if e.get("status") in ("failed", "rejected")
    ]

    paper_strategies = [
        {
            "id": s.id,
            "name": s.name,
            "portfolio": s.portfolio,
            "stage": s.stage,
            "enabled": s.enabled,
            "regimes": list(s.regimes),
            "approved_by": s.approved_by,
        }
        for s in state.strategies
        if s.stage == "paper" and s.approved_by
    ]

    return {
        "execution": "PAPER",
        "execution_active": False,
        "configuration_version": version,
        "selected_model": selected_model,
        "alpaca_configured": alpaca_ready,
        "default_dataset_mode": "alpaca_iex" if alpaca_ready else "synthetic_demo",
        "default_universe": list(DEFAULT_ALPHA_UNIVERSE),
        "default_lookback_days": DEFAULT_ALPHA_LOOKBACK_DAYS,
        "dataset": bundle["dataset"],
        "catalog": list_catalog(),
        "academic_sources": [s.to_dict() for s in ACADEMIC_SOURCES.values()],
        "alphas": bundle["alphas"],
        "queue": bundle["queue"],
        "experiments": experiments,
        "failed_experiments": failed_or_rejected,
        "correlation": corr_report.to_dict(),
        "ensemble_comparison": ensemble_comparison,
        "selected_ensemble": active_ensemble,
        "current_allocation": current_allocation,
        "proposed_allocations": proposed_allocations,
        "allocation_history": allocations,
        "strategy_contributions": (active_ensemble.get("strategy_contributions", {}) if active_ensemble else {}),
        "regime_performance": regime_matrix,
        "budget": bundle["budget"],
        "usage": bundle["usage"],
        "paper_strategies": paper_strategies,
        "notice": (
            "Research & paper-only Alpha Center. No live execution, no automatic promotion. "
            "V3 Kakushadze-Yu is strictly research-only."
        ),
    }


def _resolve_cycle_dataset(
    body: RunCycleRequest,
    config: Mapping[str, str],
    history_client,
) -> tuple[FeatureStore, dict[str, Any]]:
    alpaca_ready = alpaca_paper_configured(config)
    fallback_used = False
    fallback_reason: str | None = None
    extra_warnings: list[str] = []

    match body.dataset_mode:
        case "csv":
            if not body.csv.strip():
                raise HTTPException(422, "Provide CSV content when dataset_mode is 'csv'")
            try:
                bars_by_sym = parse_daily_ohlcv_csv(body.csv)
                store = FeatureStore.from_bars(
                    bars_by_sym,
                    kind=body.csv_kind,
                    source=body.csv_source,
                )
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            effective_mode = "csv"
            label = "Historical CSV" if body.csv_kind == "historical" else "Synthetic CSV (not market evidence)"
        case "synthetic_demo":
            store = generate_synthetic_us_equity_dataset(n_days=220, seed=42)
            effective_mode = "synthetic_demo"
            label = "Synthetic demo (not market evidence)"
        case "alpaca_iex":
            universe = tuple(body.symbols) if body.symbols else DEFAULT_ALPHA_UNIVERSE
            try:
                universe = tuple(validate_alpha_universe_symbol(s) for s in universe)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            try:
                store, extra_warnings = fetch_alpaca_daily_feature_store(
                    config,
                    symbols=universe,
                    lookback_days=body.lookback_days,
                    client=history_client,
                )
            except DataUnavailable as exc:
                raise HTTPException(503, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            effective_mode = "alpaca_iex"
            label = f"Real data · Alpaca IEX daily ({len(store.symbols)} symbols, {len(store.dates)} sessions)"
        case "auto":
            if alpaca_ready:
                universe = tuple(body.symbols) if body.symbols else DEFAULT_ALPHA_UNIVERSE
                try:
                    universe = tuple(validate_alpha_universe_symbol(s) for s in universe)
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from None
                try:
                    store, extra_warnings = fetch_alpaca_daily_feature_store(
                        config,
                        symbols=universe,
                        lookback_days=body.lookback_days,
                        client=history_client,
                    )
                except DataUnavailable as exc:
                    raise HTTPException(503, str(exc)) from None
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from None
                effective_mode = "alpaca_iex"
                label = f"Real data · Alpaca IEX daily ({len(store.symbols)} symbols, {len(store.dates)} sessions)"
            else:
                store = generate_synthetic_us_equity_dataset(n_days=220, seed=42)
                effective_mode = "synthetic_demo"
                fallback_used = True
                fallback_reason = (
                    "Alpaca paper data keys are not configured; fell back to deterministic synthetic demo "
                    "(not market evidence)."
                )
                label = "Synthetic demo fallback (Alpaca keys not configured)"
        case _ as unreachable:
            _never(unreachable)

    meta = store.bundle.meta()
    dataset_meta: dict[str, Any] = {
        **meta,
        "dataset_mode": effective_mode,
        "requested_mode": body.dataset_mode,
        "label": label,
        "fallback_used": fallback_used,
        "fallback_reason": fallback_reason,
        "warnings": list(meta.get("warnings", [])) + extra_warnings,
    }
    return store, dataset_meta


def _ensure_academic_sources(
    alpha_store: AlphaStore,
    who: tuple[str, str],
    source_ids: set[str],
) -> None:
    existing_ids = {
        str(r["payload"].get("source_id", ""))
        for r in alpha_store.list(*who, "source", limit=200)
    }
    missing = [
        (sid, _source_row(ACADEMIC_SOURCES[sid]))
        for sid in sorted(source_ids)
        if sid in ACADEMIC_SOURCES and sid not in existing_ids
    ]
    if missing:
        alpha_store.append_many(*who, "source", missing)


def router(database, identity, config: Mapping[str, str] | None = None, history_client=None):
    api = APIRouter(prefix="/api/alpha")
    alpha_store = AlphaStore(database) if database is not None else None
    cfg: Mapping[str, str] = dict(config or {})

    @api.get("/overview")
    def overview(who=Depends(identity)):
        if alpha_store is None:
            raise HTTPException(503, "Alpha storage unavailable")
        return _build_overview_payload(database, alpha_store, who, cfg)

    @api.post("/budget")
    def update_budget(body: BudgetUpdateRequest, who=Depends(identity)):
        if alpha_store is None:
            raise HTTPException(503, "Alpha storage unavailable")
        budget = ResearchBudget(
            max_experiments=body.max_experiments,
            max_trials_per_hypothesis=body.max_trials_per_hypothesis,
            max_compute_seconds=body.max_compute_seconds,
            max_ai_tokens=body.max_ai_tokens,
            max_ai_cost_usd=body.max_ai_cost_usd,
        )
        alpha_store.save_snapshot(*who, "budget", budget.to_dict())
        return {"budget": budget.to_dict()}

    @api.post("/run-cycle")
    def run_cycle(body: RunCycleRequest, who=Depends(identity)):
        if alpha_store is None:
            raise HTTPException(503, "Alpha storage unavailable")
        try:
            state, _ = database.read(*who)
        except ValidationError:
            raise HTTPException(503, "Stored configuration is invalid") from None

        store, dataset_meta = _resolve_cycle_dataset(body, cfg, history_client)

        budget = ResearchBudget(
            max_experiments=body.max_steps,
            max_trials_per_hypothesis=body.max_trials_per_hypothesis,
            max_compute_seconds=body.max_compute_seconds,
            max_ai_tokens=body.max_ai_tokens,
            max_ai_cost_usd=body.max_ai_cost_usd,
        )

        # Continue immutable version numbering across cycles so Supabase PKs never collide.
        existing_versions: dict[str, int] = {}
        for rec in alpha_store.list(*who, "alpha", limit=200):
            payload = rec["payload"]
            aid = str(payload.get("alpha_id", ""))
            ver = int(payload.get("version", 0))
            if aid and ver > existing_versions.get(aid, 0):
                existing_versions[aid] = ver

        cycle_tag = uuid4().hex[:8]
        seed_hypotheses = [
            replace(h, hypothesis_id=f"{h.hypothesis_id}-{cycle_tag}")
            for h in default_seed_hypotheses()
        ]
        registry = AlphaRegistry(initial_versions=existing_versions)
        orch = ResearchOrchestrator(registry=registry, budget=budget, hypotheses=seed_hypotheses)
        cycle = orch.run_cycle(store, max_steps=body.max_steps, tax_profile=state.tax)

        # 1. Upsert referenced academic sources FIRST (required FK parent for hypotheses & alphas).
        referenced_sources = set(ACADEMIC_SOURCES.keys())
        referenced_sources.update(h.source_id for h in orch.queue)
        referenced_sources.update(a.source_id for a in registry.list_latest())
        _ensure_academic_sources(alpha_store, who, referenced_sources)

        # 2. Persist hypotheses matching qe_research_hypotheses schema.
        alpha_store.append_many(
            *who,
            "hypothesis",
            [(hyp.hypothesis_id, _hypothesis_row(hyp, cycle["usage"])) for hyp in orch.queue],
        )

        # 3. Persist versioned alpha definitions matching qe_alpha_definitions schema.
        registered_alphas = registry.list_latest()
        alpha_store.append_many(
            *who,
            "alpha",
            [
                (f"{alpha_def.alpha_id}:v{alpha_def.version}", _alpha_row(alpha_def))
                for alpha_def in registered_alphas
            ],
        )

        # 4. Persist experiments matching qe_experiment_results schema (after alphas exist for FK).
        dataset_source = str(dataset_meta.get("source", store.bundle.source))
        alpha_store.append_many(
            *who,
            "experiment",
            [
                (exp.experiment_id, _experiment_row(exp, dataset_source))
                for exp in orch.runner.experiments
            ],
        )

        # 5. Persist daily alpha returns matching qe_daily_alpha_returns schema (batched).
        daily_return_records: list[tuple[str, dict[str, Any]]] = []
        for alpha_def in registered_alphas:
            for row in registry.daily_return_rows(alpha_def.alpha_id, alpha_def.version):
                rec_id = f"{row.alpha_id}:v{row.version}:{row.trade_date}"
                daily_return_records.append((rec_id, _daily_return_row(row)))
        alpha_store.append_many(*who, "daily_return", daily_return_records)

        # 6. Persist validation audit rows matching qe_validation_approvals schema (always paper_approved=False).
        approval_records = [
            (f"appr-{exp.experiment_id}", _approval_row(exp))
            for exp in orch.runner.experiments
            if exp.alpha_version > 0
        ]
        alpha_store.append_many(*who, "approval", approval_records)

        all_returns = registry.all_latest_returns()
        serialized_returns = {
            aid: {d: dec_str(v) for d, v in series.items()}
            for aid, series in all_returns.items()
            if series
        }
        alpha_store.save_snapshot(*who, "return_matrix", serialized_returns)

        first_verdict_exp = next((e for e in orch.runner.experiments if e.verdict is not None), None)
        if first_verdict_exp and first_verdict_exp.verdict is not None:
            full_bench, full_regimes = _compute_benchmark_and_regimes(store)
            alpha_store.save_snapshot(
                *who,
                "benchmark_returns",
                {d: dec_str(v) for d, v in full_bench.items()},
            )
            alpha_store.save_snapshot(*who, "regime_by_date", full_regimes)

        # 7 & 8. Persist correlation matrix and allocation history matching exact table schemas.
        if all_returns:
            corr = compute_correlation_report(all_returns)
            matrix_id = f"corr-{uuid4().hex[:10]}"
            alpha_store.upsert_local_or_append(
                *who,
                "correlation",
                matrix_id,
                _correlation_row(matrix_id, store.dates[-1], corr),
            )
            alloc = compute_allocation(state.allocation_model, all_returns)
            alloc_id = f"alloc-{uuid4().hex[:10]}"
            alpha_store.upsert_local_or_append(
                *who,
                "allocation",
                alloc_id,
                _allocation_row(
                    alloc_id,
                    store.dates[-1],
                    alloc,
                    f"Research cycle allocation ({state.allocation_model}; {dataset_meta['label']})",
                ),
            )

        # 9. Persist operational snapshots (dataset provenance, budget, usage).
        alpha_store.save_snapshot(*who, "dataset_meta", dataset_meta)
        alpha_store.save_snapshot(*who, "budget", budget.to_dict())
        alpha_store.save_snapshot(*who, "budget_usage", cycle["usage"])
        return {
            "cycle": {
                "stop_reason": cycle["stop_reason"],
                "processed": cycle["processed"],
                "usage": cycle["usage"],
                "dataset": dataset_meta,
            },
            "overview": _build_overview_payload(database, alpha_store, who, cfg),
        }

    @api.post("/preview-allocation")
    def preview_allocation(body: AllocationPreviewRequest, who=Depends(identity)):
        if alpha_store is None:
            raise HTTPException(503, "Alpha storage unavailable")
        bundle = _load_bundle_state(alpha_store, who)
        raw_returns: dict[str, dict[str, Decimal]] = bundle["raw_returns"]  # type: ignore[assignment]
        if not raw_returns:
            raise HTTPException(422, "Run at least one research cycle before previewing alpha allocations")

        prev_allocs = bundle["allocations"]
        prev_weights = None
        if prev_allocs and isinstance(prev_allocs[0], dict) and isinstance(prev_allocs[0].get("weights"), dict):
            prev_weights = {k: Decimal(str(v)) for k, v in prev_allocs[0]["weights"].items()}

        constraints = AllocationConstraints(
            max_weight=body.max_weight,
            max_turnover=body.max_turnover,
            shrinkage=body.shrinkage,
        )
        result = compute_allocation(
            body.model,
            raw_returns,
            constraints=constraints,
            previous_weights=prev_weights,
        )
        alloc_id = f"alloc-{uuid4().hex[:10]}"
        as_of_date = datetime.now(timezone.utc).date().isoformat()
        row = _allocation_row(
            alloc_id,
            as_of_date,
            result,
            body.reason,
            constraints=constraints,
            previous_weights=prev_weights,
        )
        alpha_store.upsert_local_or_append(*who, "allocation", alloc_id, row)
        snapshot = _normalize_allocation_payload(row)
        return {
            "allocation": snapshot,
            "ensemble": evaluate_ensemble(
                body.model,
                raw_returns,
                constraints=constraints,
                lookback_days=30,
                rebalance_every=5,
                benchmark_returns=bundle["benchmark_returns"],  # type: ignore[arg-type]
                regime_by_date=bundle["regime_by_date"],  # type: ignore[arg-type]
            ).to_dict(),
        }

    return api
