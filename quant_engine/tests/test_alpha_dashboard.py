"""Tests for Alpha Center dashboard endpoints, Supabase schema validation, real Alpaca IEX data, and isolation."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from quant_engine.backtesting.alpaca import clear_daily_cache
from quant_engine.backtesting.symbols import DEFAULT_ALPHA_UNIVERSE
from quant_engine.dashboard.app import create_app
from quant_engine.dashboard.store import SQLiteStore
from research.feature_store import generate_synthetic_us_equity_dataset

TOKEN = "alpha-center-local-test-token-123456789"
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "supabase" / "migrations"


@dataclass
class TableSchema:
    name: str
    columns: set[str] = field(default_factory=set)
    not_null_no_default: set[str] = field(default_factory=set)
    primary_key: tuple[str, ...] = ()
    foreign_keys: list[tuple[tuple[str, ...], str, tuple[str, ...]]] = field(default_factory=list)


def _split_top_level_commas(body: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    in_quote = False
    buf: list[str] = []
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "'" and not in_quote:
            in_quote = True
            buf.append(ch)
        elif ch == "'" and in_quote:
            if i + 1 < len(body) and body[i + 1] == "'":
                buf.append("''")
                i += 1
            else:
                in_quote = False
                buf.append(ch)
        elif not in_quote and ch == "(":
            depth += 1
            buf.append(ch)
        elif not in_quote and ch == ")":
            depth -= 1
            buf.append(ch)
        elif not in_quote and depth == 0 and ch == ",":
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def parse_supabase_migrations() -> dict[str, TableSchema]:
    """Parse CREATE TABLE and ALTER TABLE statements from quant dashboard migrations."""
    schemas: dict[str, TableSchema] = {}
    migration_files = sorted(MIGRATIONS_DIR.glob("2026*.sql"))
    assert migration_files, "Expected Supabase migration files"

    create_re = re.compile(
        r"create\s+table\s+(?:if\s+not\s+exists\s+)?public\.([a-z0-9_]+)\s*\((.*?)\);",
        re.IGNORECASE | re.DOTALL,
    )
    alter_re = re.compile(
        r"alter\s+table\s+public\.([a-z0-9_]+)\s+(.*?);",
        re.IGNORECASE | re.DOTALL,
    )

    for path in migration_files:
        raw = path.read_text(encoding="utf-8")
        # Strip -- line comments so regexes never match comments
        sql = "\n".join(line.split("--", 1)[0] for line in raw.splitlines())

        for match in create_re.finditer(sql):
            tname = match.group(1).lower()
            table = schemas.setdefault(tname, TableSchema(name=tname))
            for item in _split_top_level_commas(match.group(2)):
                low = " ".join(item.lower().split())
                if low.startswith("primary key"):
                    pk_match = re.search(r"primary\s+key\s*\(([^)]+)\)", low)
                    if pk_match:
                        table.primary_key = tuple(c.strip() for c in pk_match.group(1).split(","))
                elif low.startswith("foreign key"):
                    fk_match = re.search(
                        r"foreign\s+key\s*\(([^)]+)\)\s*references\s+public\.([a-z0-9_]+)\s*\(([^)]+)\)",
                        low,
                    )
                    if fk_match:
                        local_cols = tuple(c.strip() for c in fk_match.group(1).split(","))
                        ref_table = fk_match.group(2).strip()
                        ref_cols = tuple(c.strip() for c in fk_match.group(3).split(","))
                        table.foreign_keys.append((local_cols, ref_table, ref_cols))
                elif low.startswith(("check ", "check(", "unique ", "constraint ")):
                    continue
                else:
                    col_match = re.match(r"^([a-z0-9_]+)\s+", low)
                    if col_match:
                        col = col_match.group(1)
                        table.columns.add(col)
                        if "not null" in low and "default " not in low:
                            table.not_null_no_default.add(col)

        for match in alter_re.finditer(sql):
            tname = match.group(1).lower()
            if tname not in schemas:
                continue
            table = schemas[tname]
            for clause in _split_top_level_commas(match.group(2)):
                low = " ".join(clause.lower().split())
                add_match = re.match(r"^add\s+column\s+(?:if\s+not\s+exists\s+)?([a-z0-9_]+)\s+", low)
                if add_match:
                    col = add_match.group(1)
                    table.columns.add(col)
                    if "not null" in low and "default " not in low:
                        table.not_null_no_default.add(col)
                    continue
                drop_nn = re.match(r"^alter\s+column\s+([a-z0-9_]+)\s+drop\s+not\s+null\b", low)
                if drop_nn:
                    table.not_null_no_default.discard(drop_nn.group(1))

    return schemas


class StrictFakePostgREST:
    """Strict PostgREST simulator enforcing parsed migration columns, NOT NULL, PKs, FKs, and RLS."""

    def __init__(self, schemas: dict[str, TableSchema], users: dict[str, str]) -> None:
        self.schemas = schemas
        self.users = users  # token -> owner uuid
        self.rows: dict[str, list[dict[str, Any]]] = {name: [] for name in schemas}
        self.write_log: list[tuple[str, int]] = []
        self._tick = 0

    def _next_ts(self) -> str:
        self._tick += 1
        return (datetime(2026, 11, 30, 5, 0, tzinfo=timezone.utc) + timedelta(microseconds=self._tick)).isoformat()

    def _auth_owner(self, request: httpx.Request) -> str | None:
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        return self.users.get(auth[7:])

    def _validate_and_insert(self, table_name: str, owner: str, item: dict[str, Any]) -> tuple[int, str | None]:
        schema = self.schemas[table_name]
        unknown = set(item.keys()) - schema.columns
        if unknown:
            return 400, f"PGRST204: unknown column(s) on {table_name}: {sorted(unknown)}"
        if item.get("owner") != owner:
            return 403, f"RLS owner mismatch on {table_name}"
        missing = [
            col for col in schema.not_null_no_default
            if col not in item or item[col] is None
        ]
        if missing:
            return 400, f"NOT NULL violation on {table_name}: {sorted(missing)}"

        # Domain CHECK constraints mirroring the SQL migrations
        if "execution" in item and item["execution"] != "PAPER":
            return 400, f"CHECK violation: execution must be PAPER on {table_name}"
        if table_name == "qe_experiment_results":
            if item.get("alpha_version") is not None and int(item["alpha_version"]) <= 0:
                return 400, "CHECK violation: alpha_version must be > 0"
            if item.get("dataset_kind") not in ("historical", "synthetic"):
                return 400, "CHECK violation: invalid dataset_kind"
            if int(item.get("trial_count", 0)) < 1:
                return 400, "CHECK violation: trial_count >= 1"
        if table_name == "qe_correlation_matrices":
            if int(item.get("window_days", 0)) < 5:
                return 400, "CHECK violation: window_days >= 5"
        if table_name == "qe_alpha_state_snapshots":
            allowed_kinds = {
                "budget",
                "budget_usage",
                "return_matrix",
                "benchmark_returns",
                "regime_by_date",
                "dataset_meta",
            }
            if item.get("kind") not in allowed_kinds:
                return 400, f"CHECK violation: invalid snapshot kind {item.get('kind')!r}"
        if table_name == "qe_research_records":
            if item.get("kind") not in ("dataset", "trial", "result"):
                return 400, f"CHECK violation: invalid qe_research_records kind {item.get('kind')!r}"
        if table_name == "qe_validation_approvals":
            if item.get("paper_approved") and (
                not item.get("approved_by") or int(item.get("held_out_trades", 0)) < 30
            ):
                return 400, "CHECK violation: paper_approved requires approver and >= 30 held_out_trades"

        # Primary key uniqueness check
        if schema.primary_key:
            new_pk = tuple(item.get(col) for col in schema.primary_key)
            for existing in self.rows[table_name]:
                if tuple(existing.get(col) for col in schema.primary_key) == new_pk:
                    return 409, f"Duplicate PK on {table_name}: {new_pk}"

        # Foreign key enforcement (PostgreSQL MATCH SIMPLE: skipped if any FK column is NULL)
        for local_cols, ref_table, ref_cols in schema.foreign_keys:
            local_vals = tuple(item.get(col) for col in local_cols)
            if any(v is None for v in local_vals):
                continue
            parent_rows = self.rows.get(ref_table, [])
            if not any(tuple(p.get(rc) for rc in ref_cols) == local_vals for p in parent_rows):
                return 409, f"FK violation on {table_name}{local_cols} -> {ref_table}{ref_cols}: {local_vals}"

        stored = dict(item)
        if "created_at" in schema.columns:
            stored["created_at"] = self._next_ts()
        self.rows[table_name].append(stored)
        return 201, None

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/v1/user":
            owner = self._auth_owner(request)
            if not owner:
                return httpx.Response(401, json={"message": "Invalid JWT"})
            return httpx.Response(200, json={"id": owner, "is_anonymous": False})

        if not request.url.path.startswith("/rest/v1/"):
            return httpx.Response(404, json={"message": "Not found"})

        owner = self._auth_owner(request)
        if not owner:
            return httpx.Response(401, json={"message": "Unauthorized"})

        table_name = request.url.path[len("/rest/v1/") :].lower()
        if table_name not in self.schemas:
            return httpx.Response(404, json={"message": f"Unknown table: {table_name}"})

        if request.method == "GET":
            matched = [dict(r) for r in self.rows[table_name] if r.get("owner") == owner]
            for key, value in request.url.params.multi_items():
                if key in ("select", "order", "limit"):
                    continue
                if value.startswith("eq."):
                    expected = value[3:]
                    matched = [r for r in matched if str(r.get(key)) == expected]
            order = request.url.params.get("order")
            if order:
                col, _, direction = order.partition(".")
                matched.sort(key=lambda r: str(r.get(col, "")), reverse=(direction == "desc"))
            limit = request.url.params.get("limit")
            if limit is not None:
                matched = matched[: int(limit)]
            return httpx.Response(200, json=matched)

        if request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            items = body if isinstance(body, list) else [body]
            # Validate all rows atomically before committing batch
            snapshot_rows = list(self.rows[table_name])
            for item in items:
                code, err = self._validate_and_insert(table_name, owner, item)
                if code != 201:
                    self.rows[table_name] = snapshot_rows
                    return httpx.Response(code, json={"message": err})
            self.write_log.append((table_name, len(items)))
            return httpx.Response(201, json=[])

        return httpx.Response(405, json={"message": "Method not allowed"})


def _make_alpaca_daily_transport(
    symbols: tuple[str, ...] = DEFAULT_ALPHA_UNIVERSE,
    n_days: int = 160,
    drop_symbols: set[str] | None = None,
    status_code: int = 200,
    error_text: str = "rate limited",
) -> tuple[httpx.Client, list[httpx.Request]]:
    """Build deterministic GET-only mock Alpaca IEX daily bars client."""
    synth = generate_synthetic_us_equity_dataset(
        symbols=symbols,
        n_days=n_days,
        seed=77,
        start_day=date(2025, 1, 2),
    )
    calls: list[httpx.Request] = []
    drop = drop_symbols or set()

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.method == "GET"
        assert request.url.host == "data.alpaca.markets"
        assert request.url.path == "/v2/stocks/bars"
        assert request.url.params["feed"] == "iex"
        assert request.url.params["timeframe"] == "1Day"
        if status_code != 200:
            return httpx.Response(status_code, text=error_text)
        requested_syms = [s.strip().upper() for s in request.url.params["symbols"].split(",") if s.strip()]
        bars_payload: dict[str, list[dict[str, object]]] = {}
        for sym in requested_syms:
            if sym in drop:
                bars_payload[sym] = []
                continue
            src_bars = synth.bars(sym) if sym in synth.symbols else synth.bars(synth.symbols[0])
            bars_payload[sym] = [
                {
                    "t": f"{b.day}T05:00:00Z",
                    "o": str(b.open),
                    "h": str(b.high),
                    "l": str(b.low),
                    "c": str(b.close),
                    "v": int(b.volume),
                }
                for b in src_bars
            ]
        return httpx.Response(200, json={"bars": bars_payload, "next_page_token": None})

    return httpx.Client(transport=httpx.MockTransport(handle)), calls


@pytest.fixture
def client(tmp_path):
    clear_daily_cache()
    store = SQLiteStore(tmp_path / "alpha_dash.sqlite3")
    c = TestClient(create_app(store, {"QE_LOCAL_TOKEN": TOKEN}))
    return c


def test_alpha_endpoints_require_auth(client):
    assert client.get("/api/alpha/overview").status_code == 401
    assert client.post("/api/alpha/run-cycle", json={}).status_code == 401
    assert client.post("/api/alpha/preview-allocation", json={"model": "v1"}).status_code == 401
    assert client.post("/api/alpha/budget", json={}).status_code == 401
    assert client.get("/api/alpha/overview", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_alpha_center_cycle_allocation_and_paper_permissions(client):
    headers = {"Authorization": "Bearer " + TOKEN}

    # Initial overview loads catalog and queued hypotheses cleanly
    ov0 = client.get("/api/alpha/overview", headers=headers)
    assert ov0.status_code == 200
    body0 = ov0.json()
    assert body0["execution"] == "PAPER"
    assert body0["execution_active"] is False
    assert body0["alpaca_configured"] is False
    assert body0["default_dataset_mode"] == "synthetic_demo"
    assert len(body0["catalog"]) == 5
    assert len(body0["queue"]) == 5
    assert body0["selected_model"] == "v1"

    # Run controlled research cycle on synthetic demo
    run_res = client.post(
        "/api/alpha/run-cycle",
        headers=headers,
        json={"max_steps": 5, "max_trials_per_hypothesis": 1, "dataset_mode": "synthetic_demo"},
    )
    assert run_res.status_code == 200, run_res.text
    ov = run_res.json()["overview"]
    assert len(ov["alphas"]) == 5
    assert len(ov["experiments"]) == 5
    assert len(ov["failed_experiments"]) == 5  # Synthetic data is always rejected for paper recommendation
    assert len(ov["correlation"]["alpha_ids"]) == 5
    assert set(ov["ensemble_comparison"].keys()) == {"v1", "v2", "v3"}
    assert ov["ensemble_comparison"]["v3"]["research_only"] is True
    assert ov["strategy_contributions"]
    assert ov["regime_performance"]
    assert ov["dataset"]["kind"] == "synthetic"
    assert "Synthetic" in ov["dataset"]["label"]

    # Preview V2 constrained allocation
    prev = client.post(
        "/api/alpha/preview-allocation",
        headers=headers,
        json={"model": "v2", "max_weight": "0.45", "max_turnover": "0.50", "shrinkage": 0.25, "reason": "Review V2"},
    )
    assert prev.status_code == 200
    assert prev.json()["allocation"]["model"] == "v2"

    # Change allocation model through authenticated /api/commands with audit trail
    st = client.get("/api/state", headers=headers).json()
    ver = st["version"]
    cmd = client.post(
        "/api/commands",
        headers=headers,
        json={
            "version": ver,
            "action": "allocation_model",
            "target": "",
            "reason": "Switch research display to V2",
            "values": {"allocation_model": "v2"},
        },
    )
    assert cmd.status_code == 200
    assert cmd.json()["state"]["allocation_model"] == "v2"
    ver = cmd.json()["version"]

    # Invalid allocation model rejected
    bad_cmd = client.post(
        "/api/commands",
        headers=headers,
        json={
            "version": ver,
            "action": "allocation_model",
            "target": "",
            "reason": "Invalid model",
            "values": {"allocation_model": "v9"},
        },
    )
    assert bad_cmd.status_code == 422

    # Register and advance a strategy to human-approved paper stage, then update permissions from Alpha Center
    r = client.post(
        "/api/commands",
        headers=headers,
        json={
            "version": ver,
            "action": "create_strategy",
            "target": "",
            "reason": "Create test paper strategy",
            "values": {"name": "Approved Swing Alpha", "portfolio": "swing", "thesis": "Validated swing alpha"},
        },
    )
    assert r.status_code == 200
    ver = r.json()["version"]
    sid = r.json()["state"]["strategies"][0]["id"]

    # Permissions change must fail BEFORE paper approval
    denied = client.post(
        "/api/commands",
        headers=headers,
        json={
            "version": ver,
            "action": "strategy_permissions",
            "target": sid,
            "reason": "Try early enable",
            "values": {"enabled": True, "regimes": ["bull"]},
        },
    )
    assert denied.status_code == 422

    # Advance through stages to paper approval
    for step_vals in [
        {"stage": "specified"},
        {"stage": "backtested", "evidence": "historical SPY/QQQ 2020-2025", "trials": 3, "costs_modeled": True},
        {"stage": "validated", "held_out_trades": 35},
        {"stage": "paper", "enabled": False},
    ]:
        r = client.post(
            "/api/commands",
            headers=headers,
            json={"version": ver, "action": "strategy", "target": sid, "reason": "Advance stage", "values": step_vals},
        )
        assert r.status_code == 200
        ver = r.json()["version"]

    # Now authenticated operator CAN update approved paper-strategy permissions
    perm = client.post(
        "/api/commands",
        headers=headers,
        json={
            "version": ver,
            "action": "strategy_permissions",
            "target": sid,
            "reason": "Enable for bull and chop regimes",
            "values": {"enabled": True, "regimes": ["bull", "chop"]},
        },
    )
    assert perm.status_code == 200
    updated_strat = perm.json()["state"]["strategies"][0]
    assert updated_strat["enabled"] is True
    assert updated_strat["regimes"] == ["bull", "chop"]
    assert perm.json()["state"]["execution"] == "PAPER"

    # Verify Tax Center, 3 portfolios, and risk defaults preserved
    state_final = perm.json()
    assert {p["id"] for p in state_final["state"]["portfolios"]} == {"day", "swing", "long_term"}
    assert state_final["state"]["tax"]["carryforward"] == "35000"
    assert state_final["risk_limits"]["max_trade_risk_pct"] == "0.25"
    assert state_final["worker_acknowledged_version"] is None


def test_alpha_cycle_supabase_strict_schema_fks_and_rls():
    """Validate every Alpha Center write against the parsed Supabase migrations via strict fake PostgREST."""
    clear_daily_cache()
    schemas = parse_supabase_migrations()
    expected_tables = {
        "qe_academic_sources",
        "qe_research_hypotheses",
        "qe_alpha_definitions",
        "qe_experiment_results",
        "qe_daily_alpha_returns",
        "qe_correlation_matrices",
        "qe_allocation_history",
        "qe_validation_approvals",
        "qe_alpha_state_snapshots",
    }
    assert expected_tables <= set(schemas)

    owner_a = "00000000-0000-0000-0000-000000000001"
    owner_b = "00000000-0000-0000-0000-000000000002"
    fake = StrictFakePostgREST(schemas, {"jwt-owner-a": owner_a, "jwt-owner-b": owner_b})

    # Meta-check: verify the fake PostgREST rejects unknown columns and missing FKs
    bad_col_status, _ = fake._validate_and_insert(
        "qe_research_hypotheses",
        owner_a,
        {
            "owner": owner_a,
            "hypothesis_id": "hyp-bad",
            "source_id": "ks_8_1_hp_filter",
            "title": "Bad",
            "thesis": "Bad",
            "portfolio": "swing",
            "strategy_key": "hp_trend_filter",
            "status": "queued",
            "nonexistent_column": 123,
        },
    )
    assert bad_col_status == 400
    missing_fk_status, _ = fake._validate_and_insert(
        "qe_research_hypotheses",
        owner_a,
        {
            "owner": owner_a,
            "hypothesis_id": "hyp-no-fk",
            "source_id": "ks_8_1_hp_filter",
            "title": "No FK",
            "thesis": "Missing parent source row",
            "portfolio": "swing",
            "strategy_key": "hp_trend_filter",
            "status": "queued",
        },
    )
    assert missing_fk_status == 409

    supa_client = httpx.Client(transport=httpx.MockTransport(fake.handler))
    alpaca_client, alpaca_calls = _make_alpaca_daily_transport()
    env = {
        "QE_AUTH_MODE": "supabase",
        "QE_SUPABASE_URL": "https://dev-quant.supabase.co",
        "QE_SUPABASE_PUBLISHABLE_KEY": "sb-publishable-test",
        "ALPACA_PAPER_KEY_ID": "paper-key",
        "ALPACA_PAPER_SECRET_KEY": "paper-secret",
    }
    app_client = TestClient(create_app(env=env, client=supa_client, history_client=alpaca_client))
    headers_a = {"Authorization": "Bearer jwt-owner-a"}
    headers_b = {"Authorization": "Bearer jwt-owner-b"}

    # Empty Supabase overview succeeds
    ov0 = app_client.get("/api/alpha/overview", headers=headers_a)
    assert ov0.status_code == 200, ov0.text
    assert ov0.json()["alpaca_configured"] is True
    assert ov0.json()["default_dataset_mode"] == "alpaca_iex"

    # Cycle 1: synthetic_demo on Supabase
    r1 = app_client.post(
        "/api/alpha/run-cycle",
        headers=headers_a,
        json={"max_steps": 5, "max_trials_per_hypothesis": 1, "dataset_mode": "synthetic_demo"},
    )
    assert r1.status_code == 200, r1.text

    # Verify academic sources were inserted BEFORE hypotheses and alpha definitions
    written_tables = [t for t, _ in fake.write_log]
    assert written_tables.index("qe_academic_sources") < written_tables.index("qe_research_hypotheses")
    assert written_tables.index("qe_academic_sources") < written_tables.index("qe_alpha_definitions")
    assert written_tables.index("qe_alpha_definitions") < written_tables.index("qe_experiment_results")
    assert written_tables.index("qe_alpha_definitions") < written_tables.index("qe_daily_alpha_returns")
    assert written_tables.index("qe_experiment_results") < written_tables.index("qe_validation_approvals")
    # Alpha Center must never write into Strategy Lab's qe_research_records table
    assert "qe_research_records" not in written_tables

    assert len(fake.rows["qe_academic_sources"]) == 6
    assert len(fake.rows["qe_research_hypotheses"]) == 5
    assert len(fake.rows["qe_alpha_definitions"]) == 5
    assert all(row["version"] == 1 for row in fake.rows["qe_alpha_definitions"])
    assert len(fake.rows["qe_experiment_results"]) == 5
    assert len(fake.rows["qe_daily_alpha_returns"]) > 500
    assert len(fake.rows["qe_validation_approvals"]) == 5
    assert all(row["paper_approved"] is False and row["execution"] == "PAPER" for row in fake.rows["qe_validation_approvals"])
    assert len(fake.rows["qe_correlation_matrices"]) == 1
    assert len(fake.rows["qe_allocation_history"]) == 1
    assert len(fake.rows["qe_alpha_state_snapshots"]) >= 6

    # Cycle 2: real Alpaca IEX data on Supabase (verifies version increment and zero PK conflicts)
    r2 = app_client.post(
        "/api/alpha/run-cycle",
        headers=headers_a,
        json={"max_steps": 5, "max_trials_per_hypothesis": 1, "dataset_mode": "auto"},
    )
    assert r2.status_code == 200, r2.text
    assert len(alpaca_calls) == 1
    assert len(fake.rows["qe_academic_sources"]) == 6  # Reused without duplicate inserts
    assert len(fake.rows["qe_alpha_definitions"]) == 10
    v2_rows = [row for row in fake.rows["qe_alpha_definitions"] if row["version"] == 2]
    assert len(v2_rows) == 5
    ov2 = r2.json()["overview"]
    assert len(ov2["alphas"]) == 5
    assert all(a["version"] == 2 for a in ov2["alphas"])
    assert ov2["dataset"]["kind"] == "historical"
    assert ov2["dataset"]["dataset_mode"] == "alpaca_iex"

    # Preview allocation and budget update write valid Supabase rows
    prev = app_client.post(
        "/api/alpha/preview-allocation",
        headers=headers_a,
        json={"model": "v2", "max_weight": "0.45", "max_turnover": "0.50", "shrinkage": 0.25, "reason": "V2 preview"},
    )
    assert prev.status_code == 200, prev.text
    assert len(fake.rows["qe_allocation_history"]) == 3

    bud = app_client.post(
        "/api/alpha/budget",
        headers=headers_a,
        json={"max_experiments": 4, "max_trials_per_hypothesis": 2, "max_compute_seconds": 20.0, "max_ai_tokens": 10000, "max_ai_cost_usd": "1.50"},
    )
    assert bud.status_code == 200, bud.text
    ov_after_bud = app_client.get("/api/alpha/overview", headers=headers_a).json()
    assert ov_after_bud["budget"]["max_experiments"] == 4

    # Owner B sees strict RLS isolation (zero alphas/experiments/allocations from Owner A)
    ov_b = app_client.get("/api/alpha/overview", headers=headers_b)
    assert ov_b.status_code == 200
    assert ov_b.json()["alphas"] == []
    assert ov_b.json()["experiments"] == []
    assert ov_b.json()["allocation_history"] == []
    assert ov_b.json()["dataset"] is None


def test_alpha_real_data_default_when_alpaca_configured_and_labels(tmp_path):
    clear_daily_cache()
    store = SQLiteStore(tmp_path / "alpha_real.sqlite3")
    alpaca_http, calls = _make_alpaca_daily_transport(n_days=160)
    env = {
        "QE_LOCAL_TOKEN": TOKEN,
        "ALPACA_PAPER_KEY_ID": "paper-key-id",
        "ALPACA_PAPER_SECRET_KEY": "paper-secret-key",
    }
    c = TestClient(create_app(store, env, history_client=alpaca_http))
    headers = {"Authorization": "Bearer " + TOKEN}

    ov0 = c.get("/api/alpha/overview", headers=headers).json()
    assert ov0["alpaca_configured"] is True
    assert ov0["default_dataset_mode"] == "alpaca_iex"
    assert ov0["default_universe"] == list(DEFAULT_ALPHA_UNIVERSE)
    assert ov0["default_lookback_days"] == 365

    # Default dataset_mode='auto' uses real Alpaca IEX daily bars
    res = c.post(
        "/api/alpha/run-cycle",
        headers=headers,
        json={"max_steps": 5, "max_trials_per_hypothesis": 1, "lookback_days": 240},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert len(calls) == 1
    assert calls[0].url.params["symbols"] == ",".join(DEFAULT_ALPHA_UNIVERSE)
    assert calls[0].url.params["adjustment"] == "split"
    assert calls[0].url.params["feed"] == "iex"

    ds = body["cycle"]["dataset"]
    assert ds["dataset_mode"] == "alpaca_iex"
    assert ds["kind"] == "historical"
    assert ds["fallback_used"] is False
    assert "Alpaca" in ds["label"]
    assert "Alpaca historical IEX daily" in ds["source"]

    ov = body["overview"]
    assert ov["dataset"]["dataset_mode"] == "alpaca_iex"
    assert all(e["dataset_kind"] == "historical" for e in ov["experiments"])
    assert all("Alpaca" in e["dataset_source"] for e in ov["experiments"])
    assert all(a["metadata"]["dataset_kind"] == "historical" for a in ov["alphas"])
    assert all(a["research_only"] is True for a in ov["alphas"])

    # Never auto-promotes or enables any trading strategy
    st = c.get("/api/state", headers=headers).json()
    assert st["state"]["strategies"] == []
    assert st["state"]["paused"] is True
    assert st["state"]["execution"] == "PAPER"


def test_alpha_auto_fallback_and_explicit_alpaca_fail_closed(tmp_path):
    clear_daily_cache()
    store = SQLiteStore(tmp_path / "alpha_fallback.sqlite3")
    c = TestClient(create_app(store, {"QE_LOCAL_TOKEN": TOKEN}))
    headers = {"Authorization": "Bearer " + TOKEN}

    # Default 'auto' without Alpaca keys falls back to synthetic with explicit fallback label
    res = c.post(
        "/api/alpha/run-cycle",
        headers=headers,
        json={"max_steps": 2, "max_trials_per_hypothesis": 1},
    )
    assert res.status_code == 200, res.text
    ds = res.json()["cycle"]["dataset"]
    assert ds["dataset_mode"] == "synthetic_demo"
    assert ds["kind"] == "synthetic"
    assert ds["fallback_used"] is True
    assert "not configured" in ds["fallback_reason"]
    assert "Synthetic" in ds["label"]

    # Explicit 'alpaca_iex' without keys fails closed (never silently fabricates synthetic data)
    denied = c.post(
        "/api/alpha/run-cycle",
        headers=headers,
        json={"max_steps": 2, "max_trials_per_hypothesis": 1, "dataset_mode": "alpaca_iex"},
    )
    assert denied.status_code == 503
    assert "not configured" in denied.json()["detail"]


def test_alpha_alpaca_error_sanitized_and_sparse_symbol_handling(tmp_path):
    clear_daily_cache()
    store = SQLiteStore(tmp_path / "alpha_err.sqlite3")
    env = {
        "QE_LOCAL_TOKEN": TOKEN,
        "ALPACA_PAPER_KEY_ID": "paper-key",
        "ALPACA_PAPER_SECRET_KEY": "super-secret-value",
    }

    # Provider 429 fails closed without leaking provider text or secrets
    err_http, _ = _make_alpaca_daily_transport(status_code=429, error_text="secret-provider-detail")
    c_err = TestClient(create_app(store, env, history_client=err_http))
    headers = {"Authorization": "Bearer " + TOKEN}
    r_err = c_err.post(
        "/api/alpha/run-cycle",
        headers=headers,
        json={"max_steps": 1, "max_trials_per_hypothesis": 1, "dataset_mode": "alpaca_iex"},
    )
    assert r_err.status_code == 503
    assert "secret-provider-detail" not in r_err.text
    assert "super-secret-value" not in r_err.text

    # Sparse secondary symbol is dropped cleanly with warning when >= 2 liquid symbols remain
    sparse_http, calls = _make_alpaca_daily_transport(
        symbols=("SPY", "QQQ", "IWM", "DIA"),
        drop_symbols={"DIA"},
        n_days=140,
    )
    c_sparse = TestClient(create_app(store, env, history_client=sparse_http))
    r_ok = c_sparse.post(
        "/api/alpha/run-cycle",
        headers=headers,
        json={
            "max_steps": 1,
            "max_trials_per_hypothesis": 1,
            "dataset_mode": "alpaca_iex",
            "symbols": ["SPY", "QQQ", "IWM", "DIA"],
            "lookback_days": 200,
        },
    )
    assert r_ok.status_code == 200, r_ok.text
    assert calls[0].url.params["symbols"] == "SPY,QQQ,IWM,DIA"
    ds = r_ok.json()["cycle"]["dataset"]
    assert ds["symbols"] == ["IWM", "QQQ", "SPY"]
    assert any("DIA" in w for w in ds["warnings"])

    # Invalid symbol in universe rejected with 422
    bad_sym = c_sparse.post(
        "/api/alpha/run-cycle",
        headers=headers,
        json={"max_steps": 1, "dataset_mode": "alpaca_iex", "symbols": ["SPY", "BAD$SYM"]},
    )
    assert bad_sym.status_code == 422
