from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from quant_engine.backtesting.data import ET
from quant_engine.dashboard.app import create_app
from quant_engine.dashboard.store import SQLiteStore, Conflict
from quant_engine.shadow.agents import market_agent
from quant_engine.shadow.cio import summarize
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
    }
    svc = service(db, http, cfg, cio=ai_http)
    report = svc.run(
        ("local-operator", TOKEN), body.model_copy(update={"ai_summary": True})
    )
    assert (
        report["cio"]["status"] == "completed"
        and not report["risk"]["entry_authorized"]
    )
    later = service(db, http, cfg, NOW + timedelta(minutes=5), ai_http)
    assert (
        later.run(
            ("local-operator", TOKEN), body.model_copy(update={"ai_summary": True})
        )["cio"]["status"]
        == "daily_limit"
    )
    assert len(calls) == 1
    assert summarize({}, {}, ai_http)["status"] == "disabled"
    assert len(calls) == 1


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
