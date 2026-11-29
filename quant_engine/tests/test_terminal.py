from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from quant_engine.backtesting.data import demo_csv, parse_csv
from quant_engine.dashboard.app import create_app
from quant_engine.dashboard.store import SQLiteStore, Conflict
from quant_engine.terminal.charts import projection
from quant_engine.terminal.adapters import native_event, tradingview_event
from quant_engine.terminal.store import TerminalStore

TOKEN = "terminal-local-test-token-at-least-32-characters"


@pytest.fixture
def api(tmp_path):
    store = SQLiteStore(tmp_path / "state.sqlite")
    client = TestClient(create_app(store, {"QE_LOCAL_TOKEN": TOKEN}))
    client.headers["Authorization"] = "Bearer " + TOKEN
    return client, store


def propose(client, text="Switch to a bearish playbook"):
    response = client.post("/api/terminal/command", json={"text": text})
    assert response.status_code == 200, response.text
    return response.json()


def decision(client, rec, action="approve", **changes):
    body = {
        "request_id": str(uuid4()),
        "revision": rec["revision"],
        "action": action,
        "reason": "Reviewed test evidence",
        "confirmed": True,
        **changes,
    }
    return (
        client.post(
            "/api/terminal/recommendations/" + rec["id"] + "/decision", json=body
        ),
        body,
    )


def test_no_fabricated_agents_auth_and_unknown_intent(api):
    client, _ = api
    assert (
        client.get(
            "/api/terminal/overview", headers={"Authorization": "Bearer bad"}
        ).status_code
        == 401
    )
    overview = client.get("/api/terminal/overview").json()
    assert overview["execution"]["acknowledged_version"] is None
    assert not overview["model_connected"] and all(
        a["status"] == "not_connected" for a in overview["agents"]
    )
    plan = propose(client, "Recommend today’s trading plan")
    assert plan["blocked_reason"] and plan["source"] == "deterministic_planner"
    assert decision(client, plan)[0].status_code == 422
    unknown = propose(client, "Backtest https://tradingview.com/script/unknown")
    assert unknown["blocked_reason"] and unknown["action"]["type"] == "acknowledge"
    assert decision(client, unknown)[0].status_code == 422


def test_approval_atomic_idempotent_and_portfolio_separation(api):
    client, store = api
    before = client.get("/api/state").json()
    rec = propose(client)
    response, body = decision(client, rec)
    assert response.status_code == 200, response.text
    repeat = client.post(
        "/api/terminal/recommendations/" + rec["id"] + "/decision", json=body
    )
    assert response.json() == repeat.json()
    after = client.get("/api/state").json()
    assert after["version"] == before["version"] + 1
    assert after["state"]["portfolios"][0]["regime"] == "bear"
    assert after["state"]["portfolios"][1:] == before["state"]["portfolios"][1:]
    assert after["state"]["paused"] == before["state"]["paused"]
    assert (
        len(client.get("/api/terminal/recommendations/" + rec["id"]).json()["history"])
        == 1
    )
    other = TerminalStore(SQLiteStore(store.path))
    assert other.list("other-owner", "", "recommendation") == []
    assert other.get("local-operator", "", "receipt", body["request_id"])
    changed = body | {"reason": "Different request"}
    assert (
        client.post(
            "/api/terminal/recommendations/" + rec["id"] + "/decision", json=changed
        ).status_code
        == 409
    )


def test_confirmation_and_stale_config(api):
    client, _ = api
    rec = propose(client)
    assert decision(client, rec, confirmed=False)[0].status_code == 422
    assert (
        client.post(
            "/api/commands",
            json={
                "version": 0,
                "action": "global_pause",
                "values": {"paused": True},
                "reason": "Another session change",
            },
        ).status_code
        == 200
    )
    assert decision(client, rec)[0].status_code == 409
    assert client.get("/api/state").json()["version"] == 1


def test_concurrent_approval_one_config_write(api):
    client, _ = api
    rec = propose(client)
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(lambda _: decision(client, rec)[0], range(4)))
    assert [r.status_code for r in responses].count(200) == 1
    assert all(r.status_code in (200, 409, 422) for r in responses)
    assert client.get("/api/state").json()["version"] == 1
    assert (
        len(client.get("/api/terminal/recommendations/" + rec["id"]).json()["history"])
        == 1
    )


def test_snooze_dismiss_expiration(api):
    client, db = api
    rec = propose(client)
    response, _ = decision(
        client,
        rec,
        "snooze",
        snooze_until=(datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(),
    )
    assert response.status_code == 200
    rec = response.json()["recommendation"]
    assert decision(client, rec)[0].status_code == 422
    response, _ = decision(client, rec, "dismiss")
    assert (
        response.status_code == 200
        and response.json()["recommendation"]["status"] == "dismissed"
    )
    expired = propose(client)
    # Seed an expired immutable proposal, without editing application records.
    expired["id"] = str(uuid4())
    expired["expires_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=1)
    ).isoformat()
    TerminalStore(db).commit(
        "local-operator",
        "",
        [{"kind": "recommendation", "id": expired["id"], "payload": expired}],
    )
    assert (
        client.get("/api/terminal/recommendations/" + expired["id"]).json()[
            "recommendation"
        ]["status"]
        == "expired"
    )
    assert decision(client, expired)[0].status_code == 422


def seed_research(client):
    state = client.get("/api/state").json()
    client.post(
        "/api/commands",
        json={
            "version": state["version"],
            "action": "create_strategy",
            "reason": "Test setup",
            "values": {
                "name": "Bullish Opening Range Breakout (ORB)",
                "portfolio": "day",
                "thesis": "Test only",
            },
        },
    ).raise_for_status()
    # Manufactured fixture explicitly marked historical only to test selection; never evidence.
    client.post(
        "/api/research/datasets",
        json={
            "symbol": "SPY",
            "source": "TEST FIXTURE NOT MARKET EVIDENCE",
            "kind": "historical",
            "csv": demo_csv(),
        },
    ).raise_for_status()


def test_research_adjust_approve_runs_existing_engine_and_replays(api):
    client, _ = api
    seed_research(client)
    rec = propose(client, "Backtest bullish ORB on SPY")
    assert not rec["blocked_reason"] and rec["action"]["type"] == "research"
    response, _ = decision(
        client, rec, "adjust", adjustments={"split_date": "2024-02-12"}
    )
    assert response.status_code == 200, response.text
    rec = response.json()["recommendation"]
    before = client.get("/api/state").json()
    assert decision(client, rec)[0].status_code == 200
    result = client.post("/api/terminal/recommendations/" + rec["id"] + "/run", json={})
    assert result.status_code == 200, result.text
    assert (
        client.post(
            "/api/terminal/recommendations/" + rec["id"] + "/run", json={}
        ).json()
        == result.json()
    )
    assert len(client.get("/api/research/runs").json()) == 1
    assert client.get("/api/state").json() == before
    chart = client.get(
        "/api/terminal/chart",
        params={"run_id": rec["id"], "as_of": "2024-02-05T09:50:00-05:00"},
    ).json()
    assert len(chart["candles"]) == 4
    assert not any(e["kind"] == "simulated_exit" for e in chart["events"])
    assert all(
        datetime.fromisoformat(e["available_at"])
        <= datetime.fromisoformat(chart["as_of"])
        for e in chart["events"]
    )
    assert (
        client.get("/api/terminal/chart", params={"run_id": str(uuid4())}).status_code
        == 404
    )


def test_projection_prefix_invariance_and_no_future_ohlc():
    bars = parse_csv(demo_csv())
    cutoff = bars[7].start + timedelta(minutes=5)
    a = projection(bars, cutoff)
    b = projection(bars[:8], cutoff)
    assert a == b and len(a["candles"]) == 8
    assert len(projection(bars, bars[7].start)["candles"]) == 7
    assert not projection(bars, bars[1].start)["overlays"]["opening_high"]
    assert projection(bars, bars[3].start)["overlays"]["opening_high"]
    assert not a["overlays"]["previous_high"]
    next_day = projection(bars, bars[78].start + timedelta(minutes=5))
    assert next_day["overlays"]["previous_high"]


def event_body(strategy_id):
    return {
        "id": str(uuid4()),
        "source": "native_python",
        "symbol": "SPY",
        "strategy_id": strategy_id,
        "strategy_version": "v1",
        "timestamp": "2024-02-05T09:50:00-05:00",
        "available_at": "2024-02-05T09:50:00-05:00",
        "market_regime": "unclassified",
        "configuration_version": 1,
        "data_as_of": "2024-02-05T09:50:00-05:00",
        "data_kind": "historical",
        "kind": "rejected",
        "reasoning": "Risk budget exhausted",
        "risk_decision": "rejected",
        "indicators": {"vwap": "450.2"},
        "levels": {"gamma_flip": "450"},
    }


def test_visualization_contract_owner_scope_and_replay(api):
    client, _ = api
    seed_research(client)
    sid = client.get("/api/state").json()["state"]["strategies"][0]["id"]
    body = event_body(sid)
    assert client.post("/api/terminal/visualizations", json=body).status_code == 200
    assert client.post("/api/terminal/visualizations", json=body).status_code == 200
    assert (
        client.post(
            "/api/terminal/visualizations", json=body | {"reasoning": "tampered"}
        ).status_code
        == 409
    )
    early = client.get(
        "/api/terminal/chart",
        params={"symbol": "SPY", "as_of": "2024-02-05T09:45:00-05:00"},
    ).json()
    assert early["events"] == [] and "gamma_flip" in early["unavailable_overlays"]
    later = client.get(
        "/api/terminal/chart",
        params={"symbol": "SPY", "as_of": "2024-02-05T09:50:00-05:00"},
    ).json()
    assert (
        later["events"][0]["reasoning"] == "Risk budget exhausted"
        and "gamma_flip" not in later["unavailable_overlays"]
    )
    assert (
        client.post(
            "/api/terminal/visualizations",
            json=body
            | {"id": str(uuid4()), "source": "tradingview_webhook", "kind": "fill"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/terminal/visualizations",
            json=body
            | {"id": str(uuid4()), "available_at": "2024-02-05T09:40:00-05:00"},
        ).status_code
        == 422
    )


def test_unavailable_provider_and_future_replay(api):
    client, _ = api
    result = client.get("/api/terminal/chart", params={"live": True}).json()
    assert (
        result["status"] == "unavailable"
        and not result["candles"]
        and not result["streaming"]
    )
    assert (
        client.get(
            "/api/terminal/chart", params={"as_of": "2999-01-01T00:00:00Z"}
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/api/terminal/chart", params={"as_of": "2024-01-01T00:00:00"}
        ).status_code
        == 422
    )


def test_agent_memo_is_review_only_and_not_execution(api):
    client, _ = api
    memo = {
        "agent": "risk",
        "title": "Risk review",
        "summary": "Imported risk assessment",
        "evidence": ["Named internal assessment"],
        "risks": ["Stale positions possible"],
        "configuration_version": 0,
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
    }
    r = client.post("/api/terminal/agents/memos", json=memo)
    assert r.status_code == 200, r.text
    assert r.json()["approval_level"] == "review_only"
    overview = client.get("/api/terminal/overview").json()
    assert (
        next(a for a in overview["agents"] if a["id"] == "risk")["status"]
        == "memo_received"
    )
    assert (
        not overview["model_connected"]
        and overview["execution"]["status"] == "disconnected"
    )
    assert (
        decision(client, r.json())[0].json()["recommendation"]["execution_status"]
        == "acknowledged"
    )
    assert client.get("/api/state").json()["version"] == 0


def test_transaction_rolls_back_config_if_receipt_conflicts(api):
    client, db = api
    store = TerminalStore(db)
    state, version = db.read("local-operator")
    row = {"kind": "receipt", "id": "same", "payload": {"test": True}}
    store.commit("local-operator", "", [row])
    state.paused = False
    with pytest.raises(Conflict):
        store.commit("local-operator", "", [row], expected=version, state=state)
    assert (
        db.read("local-operator")[1] == version and db.read("local-operator")[0].paused
    )


def test_market_poll_only_get_and_no_unfinished_bar(tmp_path):
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    closed = now - timedelta(minutes=10)
    calls = []

    def transport(req):
        calls.append(req)
        assert (
            req.method == "GET"
            and req.url.host == "data.alpaca.markets"
            and req.url.path == "/v2/stocks/bars"
        )
        assert req.url.params["feed"] == "iex"
        return httpx.Response(
            200,
            json={
                "bars": {
                    "SPY": [
                        {
                            "t": t.isoformat(),
                            "o": 100,
                            "h": 101,
                            "l": 99,
                            "c": 100,
                            "v": 1000,
                        }
                        for t in [closed, now]
                    ]
                }
            },
        )

    with httpx.Client(transport=httpx.MockTransport(transport)) as upstream:
        app = create_app(
            SQLiteStore(tmp_path / "poll.sqlite"),
            {
                "QE_LOCAL_TOKEN": TOKEN,
                "ALPACA_PAPER_KEY_ID": "fake",
                "ALPACA_PAPER_SECRET_KEY": "fake",
            },
            history_client=upstream,
        )
        client = TestClient(app)
        client.headers["Authorization"] = "Bearer " + TOKEN
        result = client.get("/api/terminal/chart", params={"live": True}).json()
        assert (
            result["data_kind"] == "delayed"
            and len(result["candles"]) == 1
            and result["streaming"]
        )
        assert len(calls) == 1


def test_adjusted_playbook_needs_fresh_review_without_changing_state(api):
    client, _ = api
    rec = propose(client)
    response, _ = decision(
        client,
        rec,
        "adjust",
        adjustments={"portfolio": "swing", "regime": "strong_bear"},
    )
    assert response.status_code == 200, response.text
    adjusted = response.json()["recommendation"]
    assert adjusted["status"] == "pending" and adjusted["revision"] == 1
    assert client.get("/api/state").json()["version"] == 0
    assert decision(client, rec)[0].status_code == 409
    assert decision(client, adjusted)[0].status_code == 200
    state = client.get("/api/state").json()["state"]
    assert (
        state["portfolios"][0]["regime"] == "chop"
        and state["portfolios"][1]["regime"] == "strong_bear"
    )


def test_owner_record_cannot_expand_recommendation_execution_allowlist(api):
    client, db = api
    rec = propose(client)
    rec["id"] = str(uuid4())
    rec["action"]["commands"] = [
        {"action": "global_pause", "target": "", "values": {"paused": False}}
    ]
    TerminalStore(db).commit(
        "local-operator",
        "",
        [{"kind": "recommendation", "id": rec["id"], "payload": rec}],
    )
    assert decision(client, rec)[0].status_code == 422
    assert client.get("/api/state").json()["version"] == 0


def test_native_and_tradingview_adapters_are_observation_only(api):
    client, _ = api
    seed_research(client)
    sid = client.get("/api/state").json()["state"]["strategies"][0]["id"]
    body = event_body(sid)
    body.pop("source")
    assert native_event(**body)["source"] == "native_python"
    assert tradingview_event(body)["source"] == "tradingview_webhook"
    with pytest.raises(ValueError):
        tradingview_event(body | {"order": "BUY"})
    with pytest.raises(ValueError):
        tradingview_event(body | {"kind": "fill"})
