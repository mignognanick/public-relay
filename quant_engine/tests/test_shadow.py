from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import logging
import threading
import time
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from quant_engine.backtesting.data import ET
from quant_engine.dashboard.app import create_app
from quant_engine.dashboard.store import SQLiteStore, SupabaseStore, Conflict
from quant_engine.shadow.agents import market_agent
from quant_engine.shadow.cio import (
    CioBudgetStore,
    DEFAULT_DAILY_LIMIT,
    daily_limit,
    format_allowance,
    summarize,
)
from quant_engine.shadow.service import Cycle, ShadowService
from quant_engine.shadow.worker import run
from quant_engine.terminal.charts import projection

TOKEN = "shadow-test-only-token-at-least-32-characters"
NOW = datetime(2026, 11, 27, 10, 10, 30, tzinfo=ET)
CONFIG = {
    "QE_LOCAL_TOKEN": TOKEN,
    "ALPACA_PAPER_KEY_ID": "fake",
    "ALPACA_PAPER_SECRET_KEY": "fake",
}


def bars():
    opened = NOW.replace(hour=9, minute=30, second=0)
    return [
        {
            "t": (opened + timedelta(minutes=5 * i)).isoformat(),
            "o": 100,
            "h": 103 if i == 7 else 101,
            "l": 99,
            "c": 102 if i == 7 else 100,
            "v": 1000,
        }
        for i in range(8)
    ]


def provider(rows=None, calendar=None):
    calls = []

    def handle(request):
        calls.append(request)
        assert request.method == "GET"
        if request.url.host == "data.alpaca.markets":
            assert request.url.path == "/v2/stocks/bars"
            assert request.url.params["feed"] == "iex"
            return httpx.Response(
                200, json={"bars": {"SPY": rows if rows is not None else bars()}}
            )
        assert request.url.host == "paper-api.alpaca.markets"
        assert request.url.path == "/v2/calendar"
        return httpx.Response(
            200,
            json=(
                calendar
                if calendar is not None
                else [{"date": "2026-11-27", "open": "09:30", "close": "13:00"}]
            ),
        )

    return httpx.Client(transport=httpx.MockTransport(handle)), calls


@pytest.fixture
def setup(tmp_path):
    db = SQLiteStore(tmp_path / "shadow.sqlite")
    client = TestClient(create_app(db, {"QE_LOCAL_TOKEN": TOKEN}))
    client.headers["Authorization"] = "Bearer " + TOKEN
    result = client.post(
        "/api/commands",
        json={
            "version": 0,
            "action": "create_strategy",
            "reason": "Test shadow registry",
            "values": {
                "name": "Bullish Opening Range Breakout (ORB)",
                "portfolio": "day",
                "thesis": "Test causal breakout",
            },
        },
    )
    assert result.status_code == 200
    sid = result.json()["state"]["strategies"][0]["id"]
    dataset = client.post("/api/research/demo", json={}).json()["id"]
    rid = str(uuid4())
    result = client.post(
        "/api/research/runs",
        json={
            "request_id": rid,
            "dataset_id": dataset,
            "strategy_id": sid,
            "template": "orb_bull",
            "split_date": "2024-02-12",
        },
    )
    assert result.status_code == 200, result.text
    return client, db, Cycle(run_id=rid, configuration_version=1), sid


def service(db, transport=None, config=None, now=NOW, cio=None):
    return ShadowService(
        db, CONFIG if config is None else config, transport, cio, clock=lambda: now
    )


def test_auth_disconnected_and_missing_owned_run(setup):
    client, db, body, sid = setup
    assert (
        client.get(
            "/api/shadow/status", headers={"Authorization": "Bearer wrong"}
        ).status_code
        == 401
    )
    assert client.get("/api/shadow/status").json()["status"] == "not_running"
    report = client.post("/api/shadow/cycles", json=body.model_dump()).json()
    assert report["market"]["status"] == "unavailable"
    assert report["orders_submitted"] == 0 and not report["risk"]["entry_authorized"]
    assert "Synthetic" in " ".join(report["research"]["reasons"])
    assert db.read("local-operator", TOKEN)[1] == 1
    assert (
        client.get("/api/terminal/overview").json()["execution"]["status"]
        == "disconnected"
    )
    with pytest.raises(ValueError, match="owned"):
        service(db).run(
            ("other-owner", TOKEN), body.model_copy(update={"configuration_version": 0})
        )
    assert (
        client.post(
            "/api/shadow/cycles", json={**body.model_dump(), "mode": "LIVE"}
        ).status_code
        == 422
    )


def test_real_data_shadow_signal_rejected_and_duplicate_safe(setup):
    _, db, body, sid = setup
    http, calls = provider()
    svc = service(db, http)
    report = svc.run(("local-operator", TOKEN), body)
    assert report["market"]["status"] == "ready"
    assert report["market"]["regime"] == "bull"
    assert report["risk"]["signal"]
    assert report["risk"]["independent_risk_decision"]["reasons"] == [
        "INVALID_SNAPSHOT"
    ]
    assert not report["risk"]["entry_authorized"]
    event = svc.store.list("local-operator", TOKEN, "visualization")[0]["payload"]
    assert event["kind"] == "rejected" and event["risk_decision"] == "rejected"
    assert not event["broker_result"] and event["strategy_id"] == sid
    assert projection([], NOW - timedelta(seconds=1), [event])["events"] == []
    assert svc.run(("local-operator", TOKEN), body) == report
    assert len(calls) == 2
    assert svc.status(("local-operator", TOKEN))["shadow_acknowledged_version"] == 1
    assert svc.status(("local-operator", TOKEN))["execution_active"] is False
    assert len(svc.store.list("local-operator", TOKEN, "recommendation")) == 1


@pytest.mark.parametrize(
    "rows,now,calendar,expected",
    [
        (None, NOW + timedelta(minutes=10), None, "stale"),
        (bars()[1:], NOW, None, "incomplete"),
        (bars()[:2] + bars()[3:], NOW, None, "incomplete"),
        (None, NOW, [], "closed"),
        (None, NOW.replace(hour=13, minute=1), None, "closed"),
        (
            None,
            NOW,
            [{"date": "2026-11-26", "open": "09:30", "close": "16:00"}],
            "unavailable",
        ),
    ],
)
def test_market_fail_closed(rows, now, calendar, expected):
    http, _ = provider(rows, calendar)
    result, actual = market_agent("SPY", CONFIG, now, http)
    assert result["status"] == expected
    assert actual == []


def test_calendar_daylight_saving_and_future_bars():
    now = datetime(2026, 7, 6, 10, 10, 30, tzinfo=ET)
    rows = [
        {
            **b,
            "t": (
                now.replace(hour=9, minute=30, second=0) + timedelta(minutes=5 * i)
            ).isoformat(),
        }
        for i, b in enumerate(bars())
    ]
    rows.append({**rows[-1], "t": now.replace(second=0).isoformat()})
    http, _ = provider(
        rows, [{"date": "2026-07-06", "open": "09:30", "close": "16:00"}]
    )
    result, actual = market_agent("SPY", CONFIG, now, http)
    assert result["status"] == "ready" and len(actual) == 8
    assert actual[0].start.hour == 9 and actual[0].start.minute == 30


def test_stale_config_and_concurrent_claims(setup):
    _, db, body, _ = setup
    http, _ = provider()
    svc = service(db, http)
    who = ("local-operator", TOKEN)
    with pytest.raises(Conflict):
        svc.run(who, body.model_copy(update={"configuration_version": 0}))

    def call(_):
        try:
            return svc.run(who, body)["status"]
        except Conflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=4) as pool:
        statuses = list(pool.map(call, range(4)))
    assert "completed" in statuses
    assert len(svc.store.list(*who, "shadow_run")) == 1
    assert len(svc.store.list(*who, "visualization")) == 1
    assert len(svc.store.list(*who, "recommendation")) == 1


def test_config_changed_during_check_cannot_acknowledge(setup, monkeypatch):
    _, db, body, _ = setup
    who = ("local-operator", TOKEN)

    def change(*args):
        state, v = db.read(*who)
        db.save(*who, v, state, "Concurrent configuration review")
        return {"status": "unavailable", "detail": "Test missing provider"}, []

    monkeypatch.setattr("quant_engine.shadow.service.market_agent", change)
    svc = service(db)
    result = svc.run(who, body)
    assert result["status"] == "superseded"
    assert svc.status(who)["shadow_acknowledged_version"] is None
    assert svc.store.list(*who, "heartbeat") == []
    assert svc.store.list(*who, "recommendation") == []


def test_ai_opt_in_daily_claim_and_no_tools(setup):
    _, db, body, _ = setup
    http, _ = provider()
    calls = []

    def ai(request):
        calls.append(request)
        assert request.url == "https://api.openai.com/v1/responses"
        assert b'"store":false' in request.content
        assert b'"tools"' not in request.content
        assert TOKEN.encode() not in request.content
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Account reconciliation is missing. No orders are authorized.",
                            }
                        ],
                    }
                ],
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "total_tokens": 120,
                },
            },
        )

    ai_http = httpx.Client(transport=httpx.MockTransport(ai))
    cfg = {
        **CONFIG,
        "QE_CIO_ENABLED": "true",
        "QE_CIO_API_KEY": "test-only",
        "QE_CIO_MODEL": "test-model",
        "QE_CIO_DAILY_LIMIT": "2",
    }
    who = ("local-operator", TOKEN)
    svc = service(db, http, cfg, NOW, cio=ai_http)
    assert svc.status(who)["ai_daily_limit"] == 2
    assert svc.status(who)["ai_attempts_remaining"] == 2
    report1 = svc.run(who, body.model_copy(update={"ai_summary": True}))
    assert (
        report1["cio"]["status"] == "completed"
        and not report1["risk"]["entry_authorized"]
    )
    assert svc.status(who)["ai_attempts_used"] == 1
    assert svc.status(who)["ai_attempts_remaining"] == 1

    svc2 = service(db, http, cfg, NOW + timedelta(minutes=5), ai_http)
    report2 = svc2.run(who, body.model_copy(update={"ai_summary": True}))
    assert report2["cio"]["status"] == "completed"
    assert svc2.status(who)["ai_attempts_used"] == 2
    assert svc2.status(who)["ai_attempts_remaining"] == 0

    svc3 = service(db, http, cfg, NOW + timedelta(minutes=10), ai_http)
    report3 = svc3.run(who, body.model_copy(update={"ai_summary": True}))
    assert report3["cio"]["status"] == "daily_limit"
    assert "0 of 2 AI attempts left today" in report3["cio"]["text"]
    assert len(calls) == 2

    # Next UTC day resets the allowance
    next_utc_day = (NOW + timedelta(days=1)).astimezone(timezone.utc)
    svc_next = service(db, http, cfg, next_utc_day, ai_http)
    assert svc_next.status(who)["ai_attempts_used"] == 0
    assert svc_next.status(who)["ai_attempts_remaining"] == 2
    assert (
        svc_next.run(who, body.model_copy(update={"ai_summary": True}))["cio"]["status"]
        == "completed"
    )
    assert len(calls) == 3

    assert summarize({}, {}, ai_http)["status"] == "disabled"
    assert len(calls) == 3


def test_cio_daily_limit_env_parsing_and_default(caplog, tmp_path, monkeypatch):
    assert daily_limit({}) == DEFAULT_DAILY_LIMIT == 5
    assert daily_limit({"QE_CIO_DAILY_LIMIT": ""}) == 5
    assert daily_limit({"QE_CIO_DAILY_LIMIT": "   "}) == 5
    assert daily_limit({"QE_CIO_DAILY_LIMIT": "1"}) == 1
    assert daily_limit({"QE_CIO_DAILY_LIMIT": " 7 "}) == 7
    assert daily_limit({"QE_CIO_DAILY_LIMIT": 12}) == 12
    assert format_allowance(2, 5) == "2 of 5 AI attempts left today"
    assert format_allowance(1, 1) == "1 of 1 AI attempt left today"

    for bad in ("0", "-3", "abc", "2.5", "1_0", 0, -1, True, False):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="quant_engine.shadow.cio"):
            assert daily_limit({"QE_CIO_DAILY_LIMIT": bad}) == 5
        assert any("QE_CIO_DAILY_LIMIT" in rec.message for rec in caplog.records), bad

    # Verify create_app picks up QE_CIO_DAILY_LIMIT from os.environ
    monkeypatch.setenv("QE_LOCAL_TOKEN", TOKEN)
    monkeypatch.setenv("QE_SQLITE_PATH", str(tmp_path / "env.sqlite"))
    monkeypatch.setenv("QE_CIO_ENABLED", "true")
    monkeypatch.setenv("QE_CIO_API_KEY", "fake")
    monkeypatch.setenv("QE_CIO_MODEL", "test-model")
    monkeypatch.setenv("QE_CIO_DAILY_LIMIT", "3")
    client = TestClient(create_app())
    client.headers["Authorization"] = "Bearer " + TOKEN
    shadow_status = client.get("/api/shadow/status").json()
    assert shadow_status["ai_daily_limit"] == 3
    assert shadow_status["ai_attempts_used"] == 0
    assert shadow_status["ai_attempts_remaining"] == 3
    queue_status = client.get("/api/research-queue/jobs").json()
    assert queue_status["ai_daily_limit"] == 3
    assert queue_status["ai_attempts_used"] == 0
    assert queue_status["ai_attempts_remaining"] == 3


def test_ai_default_limit_five_and_failures_do_not_consume_attempt(setup):
    _, db, body, _ = setup
    http, _ = provider()
    who = ("local-operator", TOKEN)
    cfg = {
        **CONFIG,
        "QE_CIO_ENABLED": "true",
        "QE_CIO_API_KEY": "test-only",
        "QE_CIO_MODEL": "test-model",
    }

    # Failing responses (HTTP 500, timeout, incomplete) must NOT consume daily attempts
    def fail_500(r):
        return httpx.Response(500, text="upstream error")

    def fail_timeout(r):
        raise httpx.ReadTimeout("timed out", request=r)

    def fail_incomplete(r):
        return httpx.Response(200, json={"status": "incomplete", "output": []})

    for idx, handler in enumerate((fail_500, fail_timeout, fail_incomplete)):
        failing_http = httpx.Client(transport=httpx.MockTransport(handler))
        svc = service(db, http, cfg, NOW + timedelta(minutes=5 * idx), failing_http)
        rep = svc.run(who, body.model_copy(update={"ai_summary": True}))
        assert rep["cio"]["status"] == "failed"
        status = svc.status(who)
        assert status["ai_daily_limit"] == 5
        assert status["ai_attempts_used"] == 0
        assert status["ai_attempts_remaining"] == 5

    # Now 5 successful calls should all succeed and the 6th should hit daily_limit
    ok_calls = []

    def ok_ai(r):
        ok_calls.append(r)
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "Summary OK."}],
                    }
                ],
                "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            },
        )

    ok_http = httpx.Client(transport=httpx.MockTransport(ok_ai))
    for i in range(5):
        svc = service(
            db, http, cfg, NOW + timedelta(minutes=5 * (i + 3)), ok_http
        )
        rep = svc.run(who, body.model_copy(update={"ai_summary": True}))
        assert rep["cio"]["status"] == "completed"
        status = svc.status(who)
        assert status["ai_attempts_used"] == i + 1
        assert status["ai_attempts_remaining"] == 5 - (i + 1)

    svc_sixth = service(db, http, cfg, NOW + timedelta(minutes=5 * 8), ok_http)
    rep_sixth = svc_sixth.run(who, body.model_copy(update={"ai_summary": True}))
    assert rep_sixth["cio"]["status"] == "daily_limit"
    assert "0 of 5 AI attempts left today" in rep_sixth["cio"]["text"]
    assert len(ok_calls) == 5


def test_cio_budget_concurrent_reservations_ttl_and_owner_isolation(tmp_path):
    db = SQLiteStore(tmp_path / "budget.sqlite")
    cfg = {"QE_CIO_DAILY_LIMIT": "3"}
    budget = CioBudgetStore(db, cfg, ttl_seconds=60)
    owner_a = ("owner-a", TOKEN)
    owner_b = ("owner-b", TOKEN)
    now = datetime(2026, 11, 27, 15, 0, 0, tzinfo=timezone.utc)

    # Concurrent reservations cannot exceed configured limit N=3
    barrier = threading.Barrier(10)

    def attempt(i):
        barrier.wait()
        return budget.reserve(owner_a, "shadow", f"run-{i}", now)

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(attempt, range(10)))

    allowed = [r for r in results if r.allowed]
    denied = [r for r in results if not r.allowed]
    assert len(allowed) == 3
    assert len(denied) == 7
    assert budget.usage(owner_a, now).remaining == 0
    assert budget.usage(owner_a, now).pending == 3

    # Owner B is completely isolated from Owner A
    assert budget.usage(owner_b, now).remaining == 3
    res_b = budget.reserve(owner_b, "research", "job-b", now)
    assert res_b.allowed and res_b.remaining == 2

    # Releasing one failed reservation immediately restores 1 slot
    budget.release(owner_a, allowed[0].attempt_id, now + timedelta(seconds=2))
    assert budget.usage(owner_a, now + timedelta(seconds=2)).remaining == 1

    # Succeeding one reservation permanently counts toward today's used count
    budget.succeed(owner_a, allowed[1].attempt_id, now + timedelta(seconds=3))
    mid = budget.usage(owner_a, now + timedelta(seconds=3))
    assert mid.used == 1 and mid.pending == 1 and mid.remaining == 1

    # Leave allowed[2] stuck in pending (simulating a worker crash): ignored after TTL
    after_ttl = now + timedelta(seconds=61)
    reclaimed = budget.usage(owner_a, after_ttl)
    assert reclaimed.used == 1 and reclaimed.pending == 0 and reclaimed.remaining == 2

    # Next UTC day resets succeeded count
    next_day = now + timedelta(days=1)
    fresh = budget.usage(owner_a, next_day)
    assert fresh.used == 0 and fresh.pending == 0 and fresh.remaining == 3


def test_cio_budget_supabase_rpc_adapter():
    seen = []

    def handle(request):
        seen.append((request.url.path, request.content.decode()))
        if request.url.path == "/rest/v1/rpc/qe_cio_usage":
            return httpx.Response(
                200,
                json={"limit": 4, "used": 1, "pending": 0, "remaining": 3},
            )
        if request.url.path == "/rest/v1/rpc/qe_cio_reserve":
            return httpx.Response(
                200,
                json={
                    "allowed": True,
                    "attempt_id": "att-1",
                    "limit": 4,
                    "used": 1,
                    "pending": 1,
                    "remaining": 2,
                },
            )
        if request.url.path == "/rest/v1/rpc/qe_cio_complete":
            return httpx.Response(
                200, json={"attempt_id": "att-1", "status": "succeeded", "updated": True}
            )
        raise AssertionError(f"Unexpected path {request.url.path}")

    supa = SupabaseStore(
        "https://dev.supabase.co",
        "pub-key",
        httpx.Client(transport=httpx.MockTransport(handle)),
    )
    budget = CioBudgetStore(supa, {"QE_CIO_DAILY_LIMIT": "4"})
    who = ("user-1", "jwt-token")
    now = datetime(2026, 11, 27, 15, 0, 0, tzinfo=timezone.utc)
    q = budget.usage(who, now)
    assert q.limit == 4 and q.used == 1 and q.remaining == 3
    r = budget.reserve(who, "shadow", "run-1", now)
    assert r.allowed and r.attempt_id == "att-1" and r.remaining == 2
    budget.succeed(who, "att-1", now)
    budget.release(who, "att-2", now)
    assert [p for p, _ in seen] == [
        "/rest/v1/rpc/qe_cio_usage",
        "/rest/v1/rpc/qe_cio_reserve",
        "/rest/v1/rpc/qe_cio_complete",
        "/rest/v1/rpc/qe_cio_complete",
    ]
    assert '"p_status": "succeeded"' in seen[2][1] or '"p_status":"succeeded"' in seen[2][1]
    assert '"p_status": "failed"' in seen[3][1] or '"p_status":"failed"' in seen[3][1]


def test_shadow_concurrent_ai_requests_never_exceed_limit(tmp_path):
    db = SQLiteStore(tmp_path / "concurrent_shadow.sqlite")
    client = TestClient(create_app(db, {"QE_LOCAL_TOKEN": TOKEN}))
    client.headers["Authorization"] = "Bearer " + TOKEN
    dataset = client.post("/api/research/demo", json={}).json()["id"]
    run_ids = []
    for v in range(6):
        res = client.post(
            "/api/commands",
            json={
                "version": v,
                "action": "create_strategy",
                "reason": f"Test strategy {v}",
                "values": {
                    "name": "Bullish Opening Range Breakout (ORB)",
                    "portfolio": "day",
                    "thesis": f"Concurrent shadow test {v}",
                },
            },
        )
        assert res.status_code == 200
        sid = res.json()["state"]["strategies"][-1]["id"]
        rid = str(uuid4())
        run_res = client.post(
            "/api/research/runs",
            json={
                "request_id": rid,
                "dataset_id": dataset,
                "strategy_id": sid,
                "template": "orb_bull",
                "split_date": "2024-02-12",
            },
        )
        assert run_res.status_code == 200
        run_ids.append(rid)

    http, _ = provider()
    who = ("local-operator", TOKEN)
    calls = []
    lock = threading.Lock()

    def slow_ai(request):
        time.sleep(0.05)
        with lock:
            calls.append(request)
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "Concurrent OK."}],
                    }
                ],
                "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            },
        )

    ai_http = httpx.Client(transport=httpx.MockTransport(slow_ai))
    cfg = {
        **CONFIG,
        "QE_CIO_ENABLED": "true",
        "QE_CIO_API_KEY": "test-only",
        "QE_CIO_MODEL": "test-model",
        "QE_CIO_DAILY_LIMIT": "2",
    }

    barrier = threading.Barrier(6)

    def run_cycle(rid):
        svc = service(db, http, cfg, NOW, ai_http)
        cycle = Cycle(run_id=rid, configuration_version=6, ai_summary=True)
        barrier.wait()
        return svc.run(who, cycle)["cio"]["status"]

    with ThreadPoolExecutor(max_workers=6) as pool:
        statuses = list(pool.map(run_cycle, run_ids))

    assert statuses.count("completed") == 2
    assert statuses.count("daily_limit") == 4
    assert len(calls) == 2
    final_status = service(db, http, cfg, NOW, ai_http).status(who)
    assert final_status["ai_attempts_used"] == 2
    assert final_status["ai_attempts_remaining"] == 0


def test_ai_failure_sanitized():
    http = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(401, text="secret-in-error")
        )
    )
    result = summarize(
        {},
        {"QE_CIO_ENABLED": "true", "QE_CIO_API_KEY": "fake", "QE_CIO_MODEL": "test"},
        http,
    )
    assert result["status"] == "failed" and "secret" not in str(result)


def test_worker_is_dashboard_only_and_stops_on_auth_failure():
    calls = []

    def handle(r):
        calls.append(r)
        if r.url.path == "/api/state":
            return httpx.Response(200, json={"version": 2})
        assert r.url.path == "/api/shadow/cycles"
        assert b'"ai_summary":false' in r.content
        return httpx.Response(200, json={"status": "completed"})

    client = httpx.Client(transport=httpx.MockTransport(handle))
    assert (
        run("http://127.0.0.1:8765", TOKEN, "test-run", True, client)["status"]
        == "completed"
    )
    assert len(calls) == 2
    for base in [
        "http://example.com",
        "https://user:pass@example.com",
        "https://example.com/path",
        "file:///tmp",
    ]:
        with pytest.raises(ValueError):
            run(base, TOKEN, "test-run", True, client)
    rejected = httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(401))
    )
    with pytest.raises(httpx.HTTPStatusError):
        run("https://example.com", TOKEN, "test", True, rejected)


def test_failed_check_and_stale_health_are_not_execution(setup, monkeypatch):
    _, db, body, _ = setup

    def broken(*args):
        raise ValueError("untrusted provider text containing secrets")

    monkeypatch.setattr("quant_engine.shadow.service.market_agent", broken)
    svc = service(db)
    result = svc.run(("local-operator", TOKEN), body)
    assert result["status"] == "failed"
    assert "secrets" not in str(result)
    assert svc.status(("local-operator", TOKEN))["shadow_acknowledged_version"] is None
    later = service(db, now=NOW + timedelta(minutes=11))
    assert later.status(("local-operator", TOKEN))["status"] == "not_running"
    assert svc.store.list("local-operator", TOKEN, "heartbeat") == []
