from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import threading
import time
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from quant_engine.backtesting.data import Bar, ET, csv_text, dataset_payload, demo_csv, parse_csv
from quant_engine.backtesting.engine import implementation_hash
from quant_engine.backtesting.execution import execute_run
from quant_engine.backtesting.models import RunRequest
from quant_engine.dashboard.app import create_app
from quant_engine.dashboard.store import SQLiteStore, Conflict
from quant_engine.research_queue.planner import rules, interpret
from quant_engine.research_queue.service import QueueService, Idea, gates
from quant_engine.paper.auth import DashboardTokenProvider
from quant_engine.research_queue.worker import run as worker_run
from quant_engine.shadow.cio import CioBudgetStore

TOKEN = "queue-local-test-token-at-least-32-characters"
WHO = ("local-operator", TOKEN)


@pytest.fixture
def setup(tmp_path):
    db = SQLiteStore(tmp_path / "queue.sqlite")
    client = TestClient(create_app(db, {"QE_LOCAL_TOKEN": TOKEN}))
    client.headers["Authorization"] = "Bearer " + TOKEN
    svc = QueueService(db, {})
    return client, db, svc


def data(svc, kind="historical", verified=True):
    id, payload = dataset_payload(
        demo_csv(),
        "SPY",
        "Disposable fixture, not real market performance",
        kind,
        calendar_verified=verified,
    )
    svc.research.append(*WHO, "dataset", id, payload)
    return id


def idea(**kwargs):
    return Idea(request_id=uuid4(), text="Bullish SPY opening range breakout", **kwargs)


def test_end_to_end_automatic_registration_backtest_evidence_and_no_paper(setup):
    client, db, svc = setup
    did = data(svc)
    body = idea()
    queued = client.post("/api/research-queue/jobs", json=body.model_dump(mode="json"))
    assert queued.status_code == 200
    assert queued.json()["status"] == "queued"
    completed = client.post("/api/research-queue/process-next").json()
    assert completed["status"] == "completed", completed
    assert completed["result"]["stage"] == "backtested"
    state, version = db.read(*WHO)
    strategy = state.strategies[0]
    assert (
        strategy.stage == "backtested"
        and strategy.costs_modeled
        and strategy.trials == 1
    )
    assert strategy.evidence and strategy.held_out_trades > 0
    assert not strategy.enabled and strategy.approved_by is None and state.paused
    assert all(p.paused for p in state.portfolios)
    assert completed["plan"]["request"]["dataset_id"] == did
    assert len(svc.research.list(*WHO, "trial")) == 1
    assert (
        client.post(
            "/api/research-queue/jobs", json=body.model_dump(mode="json")
        ).json()
        == completed
    )
    assert client.post("/api/research-queue/process-next").json()["status"] == "idle"
    assert (
        client.post("/api/research-queue/jobs/" + completed["id"] + "/process").json()
        == completed
    )
    assert db.read(*WHO)[1] == version
    assert len(svc.store.list(*WHO, "recommendation")) == 1
    assert (
        client.get(
            "/api/research-queue/jobs", headers={"Authorization": "Bearer wrong"}
        ).status_code
        == 401
    )
    with pytest.raises(LookupError):
        svc.get(("someone-else", TOKEN), completed["id"])


def test_synthetic_and_unknown_ideas_do_not_validate(setup):
    _, db, svc = setup
    did = data(svc, "synthetic")
    b = idea(dataset_id=did)
    svc.enqueue(WHO, b)
    result = svc.next(WHO)
    assert result["result"]["stage"] == "specified"
    assert db.read(*WHO)[0].strategies[0].stage == "specified"
    for text in (
        "Backtest https://example.com/ORB",
        "Trade AAPL options",
        "VWAP and ORB",
        "Opening range breakout with a 7% stop",
    ):
        body = idea().model_copy(update={"text": text})
        svc.enqueue(WHO, body)
        assert svc.next(WHO)["status"] == "blocked"
    assert len(db.read(*WHO)[0].strategies) == 1


def test_missing_data_does_not_invent_prices(setup):
    _, db, svc = setup
    b = idea()
    svc.enqueue(WHO, b)
    result = svc.next(WHO)
    assert result["status"] == "blocked"
    assert "not configured" in result["result"]["reason"]
    assert not svc.research.list(*WHO, "dataset")
    assert not db.read(*WHO)[0].strategies


def test_owned_dataset_and_idempotency_validation(setup):
    _, _, svc = setup
    did = data(svc)
    body = idea(dataset_id=did)
    svc.enqueue(WHO, body)
    with pytest.raises(ValueError, match="another idea"):
        svc.enqueue(WHO, body.model_copy(update={"text": "Bearish VWAP"}))
    other = idea(dataset_id=did)
    svc.enqueue(("other", TOKEN), other)
    assert svc.next(("other", TOKEN))["status"] == "blocked"
    assert svc.get(WHO, str(body.request_id))["status"] == "queued"


def test_daily_budget_atomic_concurrency(setup):
    _, _, svc = setup

    def submit(_):
        try:
            svc.enqueue(WHO, idea())
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(submit, range(16)))
    assert sum(results) == 12
    assert len(svc.pending(WHO)) == 12


def test_concurrent_workers_only_record_one_trial(setup):
    _, _, svc = setup
    data(svc)
    b = idea()
    svc.enqueue(WHO, b)

    def process(_):
        try:
            return svc.process(WHO, str(b.request_id))["status"]
        except Conflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(process, range(4)))
    assert "completed" in results
    assert len(svc.research.list(*WHO, "trial")) == 1
    assert len(svc.store.list(*WHO, "research_job_result")) == 1


def test_recover_interrupted_trial_without_new_trial(setup, monkeypatch):
    _, db, svc = setup
    data(svc)
    b = idea()
    svc.enqueue(WHO, b)
    original = __import__(
        "quant_engine.backtesting.execution", fromlist=["run_backtest"]
    ).run_backtest

    def crash(*args, **kwargs):
        raise RuntimeError("Simulated process interruption")

    monkeypatch.setattr("quant_engine.backtesting.execution.run_backtest", crash)
    with pytest.raises(RuntimeError):
        svc.next(WHO)
    assert len(svc.research.list(*WHO, "trial")) == 1
    assert svc.get(WHO, str(b.request_id))["status"] == "running"
    monkeypatch.setattr("quant_engine.backtesting.execution.run_backtest", original)
    later = QueueService(
        db, {}, clock=lambda: datetime.now(timezone.utc) + timedelta(minutes=6)
    )
    result = later.next(WHO)
    assert result["status"] == "completed" and result["attempts"] == 2
    assert len(svc.research.list(*WHO, "trial")) == 1
    assert db.read(*WHO)[0].strategies[0].trials == 1


def test_no_automatic_validation_of_reused_period(setup):
    _, _, svc = setup
    data(svc)
    for _ in range(2):
        svc.enqueue(WHO, idea())
        result = svc.next(WHO)
    assert result["plan"]["holdout_reused"]
    assert any("already reserved" in r for r in result["result"]["validation_reasons"])


def test_real_engine_can_advance_to_validated_but_never_paper(setup):
    _, db, svc = setup
    # An explicitly manufactured, isolated provider fixture exercises the historical
    # gate. It is never shown as market evidence outside this test database.
    bars = []
    day = datetime(2024, 1, 2, 9, 30, tzinfo=ET)
    for _ in range(100):
        while day.weekday() > 4:
            day += timedelta(days=1)
        for i in range(78):
            p = Decimal("100") + Decimal(i) * Decimal(".1")
            bars.append(
                Bar(
                    day + timedelta(minutes=5 * i),
                    p,
                    p + Decimal(".12"),
                    p - Decimal(".02"),
                    p + Decimal(".1"),
                    Decimal(10000),
                    day.replace(hour=16, minute=0),
                )
            )
        day += timedelta(days=1)
    id, payload = dataset_payload(
        csv_text(bars),
        "SPY",
        "Test-only provider fixture",
        "historical",
        calendar_verified=True,
    )
    svc.research.append(*WHO, "dataset", id, payload)
    b = idea()
    svc.enqueue(WHO, b)
    job = svc.next(WHO)
    assert job["result"]["stage"] == "validated", job["result"]
    state, _ = db.read(*WHO)
    assert state.strategies[0].held_out_trades >= 30
    assert state.strategies[0].stage == "validated"
    assert not state.strategies[0].enabled and state.strategies[0].approved_by is None
    assert state.paused and job["result"]["paper_approved"] is False


def test_validation_gates_are_deterministic():
    report = {
        "dataset": {"kind": "historical", "calendar_verified": True},
        "holdout": {
            "metrics": {
                "trades": 30,
                "net_pnl": "1",
                "expectancy": "0.1",
                "max_bar_close_drawdown_pct": "1",
            }
        },
    }
    assert gates(report) == []
    assert gates(report, True)
    report["holdout"]["metrics"].update(
        net_pnl="-1", expectancy="-0.1", max_bar_close_drawdown_pct="3", trades=29
    )
    assert len(gates(report)) == 4


def test_ai_interpreter_schema_no_tools_and_explicit_opt_in(setup):
    _, db, svc = setup
    data(svc)
    calls = []

    def handle(r):
        calls.append(r)
        assert r.url == "https://api.openai.com/v1/responses" and r.method == "POST"
        assert b'"tools"' not in r.content and TOKEN.encode() not in r.content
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
                                "text": '{"template":"orb_bull","symbol":"SPY","explanation":"Fixed ORB baseline"}',
                            }
                        ],
                    }
                ],
                "usage": {"total_tokens": 50},
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(handle))
    cfg = {
        "QE_CIO_ENABLED": "true",
        "QE_CIO_API_KEY": "fake",
        "QE_CIO_MODEL": "test",
        "QE_CIO_DAILY_LIMIT": "2",
    }
    svc = QueueService(db, cfg, ai_client=http)
    assert svc.overview(WHO)["ai_daily_limit"] == 2
    assert svc.overview(WHO)["ai_attempts_remaining"] == 2
    b = idea()
    svc.enqueue(WHO, b)
    svc.next(WHO)
    assert calls == []
    for used in (1, 2):
        b = idea(use_ai=True)
        svc.enqueue(WHO, b)
        job = svc.next(WHO)
        assert (
            job["status"] == "completed"
            and job["plan"]["ai_usage"]["total_tokens"] == 50
        )
        ov = svc.overview(WHO)
        assert ov["ai_attempts_used"] == used
        assert ov["ai_attempts_remaining"] == 2 - used
    svc.enqueue(WHO, idea(use_ai=True))
    blocked = svc.next(WHO)
    assert blocked["status"] == "blocked"
    assert "0 of 2 AI attempts left today" in blocked["result"]["reason"]
    assert len(calls) == 2
    malicious = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": '{"template":"LIVE","symbol":"AAPL","explanation":"execute"}',
                                }
                            ],
                        }
                    ],
                },
            )
        )
    )
    with pytest.raises(ValueError):
        interpret("test", cfg, malicious)


def test_research_ai_failure_does_not_consume_and_shares_pool_with_shadow(setup):
    _, db, svc = setup
    data(svc)
    now = datetime(2026, 11, 27, 15, 0, 0, tzinfo=timezone.utc)
    cfg = {
        "QE_CIO_ENABLED": "true",
        "QE_CIO_API_KEY": "fake",
        "QE_CIO_MODEL": "test",
        "QE_CIO_DAILY_LIMIT": "2",
    }

    # Failing OpenAI responses (500 and timeout) do not consume an attempt
    for handler in (
        lambda r: httpx.Response(503, text="overloaded"),
        lambda r: (_ for _ in ()).throw(httpx.TimeoutException("timeout", request=r)),
    ):
        fail_http = httpx.Client(transport=httpx.MockTransport(handler))
        q_fail = QueueService(db, cfg, ai_client=fail_http, clock=lambda: now)
        j = idea(use_ai=True)
        q_fail.enqueue(WHO, j)
        res = q_fail.next(WHO)
        assert res["status"] == "blocked"
        ov = q_fail.overview(WHO)
        assert ov["ai_attempts_used"] == 0 and ov["ai_attempts_remaining"] == 2

    # Consume 1 attempt from shadow source directly via shared budget
    budget = CioBudgetStore(db, cfg)
    r_shadow = budget.reserve(WHO, "shadow", "shadow-run-1", now)
    assert r_shadow.allowed
    budget.succeed(WHO, r_shadow.attempt_id, now)

    ok_calls = []

    def ok_handle(r):
        ok_calls.append(r)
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
                                "text": '{"template":"orb_bull","symbol":"SPY","explanation":"OK"}',
                            }
                        ],
                    }
                ],
                "usage": {"total_tokens": 20},
            },
        )

    ok_http = httpx.Client(transport=httpx.MockTransport(ok_handle))
    q_ok = QueueService(db, cfg, ai_client=ok_http, clock=lambda: now)
    assert q_ok.overview(WHO)["ai_attempts_used"] == 1
    assert q_ok.overview(WHO)["ai_attempts_remaining"] == 1

    # 2nd attempt (from research) succeeds and exhausts the shared limit=2
    j1 = idea(use_ai=True)
    q_ok.enqueue(WHO, j1)
    assert q_ok.next(WHO)["status"] == "completed"
    assert q_ok.overview(WHO)["ai_attempts_remaining"] == 0

    # 3rd attempt is blocked with remaining count message
    j2 = idea(use_ai=True)
    q_ok.enqueue(WHO, j2)
    blocked = q_ok.next(WHO)
    assert blocked["status"] == "blocked"
    assert "0 of 2 AI attempts left today" in blocked["result"]["reason"]
    assert len(ok_calls) == 1


def test_research_ai_concurrent_reservations_respect_limit(setup):
    _, db, svc = setup
    data(svc)
    now = datetime(2026, 11, 27, 15, 0, 0, tzinfo=timezone.utc)
    cfg = {
        "QE_CIO_ENABLED": "true",
        "QE_CIO_API_KEY": "fake",
        "QE_CIO_MODEL": "test",
        "QE_CIO_DAILY_LIMIT": "2",
    }
    calls = []
    lock = threading.Lock()

    def slow_ai(r):
        time.sleep(0.05)
        with lock:
            calls.append(r)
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
                                "text": '{"template":"orb_bull","symbol":"SPY","explanation":"OK"}',
                            }
                        ],
                    }
                ],
                "usage": {"total_tokens": 15},
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(slow_ai))
    q = QueueService(db, cfg, ai_client=http, clock=lambda: now)
    jobs = [idea(use_ai=True) for _ in range(5)]
    for j in jobs:
        q.enqueue(WHO, j)

    barrier = threading.Barrier(5)

    def run_one(job):
        worker = QueueService(db, cfg, ai_client=http, clock=lambda: now)
        barrier.wait()
        return worker.process(WHO, str(job.request_id))["status"]

    with ThreadPoolExecutor(max_workers=5) as pool:
        statuses = list(pool.map(run_one, jobs))

    assert statuses.count("completed") == 2
    assert statuses.count("blocked") == 3
    assert len(calls) == 2
    assert q.overview(WHO)["ai_attempts_used"] == 2
    assert q.overview(WHO)["ai_attempts_remaining"] == 0


def test_worker_https_auth_and_no_orders():
    calls = []

    def handle(r):
        calls.append(r)
        assert r.url.path == "/api/research-queue/process-next"
        assert r.headers["authorization"] == "Bearer " + TOKEN
        return httpx.Response(200, json={"status": "idle"})

    http = httpx.Client(transport=httpx.MockTransport(handle))
    provider = DashboardTokenProvider(access_token=TOKEN)
    assert worker_run("http://127.0.0.1:8765", provider, True, http)["status"] == "idle"
    assert len(calls) == 1
    with pytest.raises(ValueError):
        worker_run("http://example.com", provider, True, http)


def test_retry_limit_and_archive_preservation(setup, monkeypatch):
    _, db, svc = setup
    data(svc)
    b = idea()
    svc.enqueue(WHO, b)

    def crash(*args, **kwargs):
        raise RuntimeError("process stopped")

    monkeypatch.setattr("quant_engine.research_queue.service.execute_run", crash)
    now = datetime.now(timezone.utc)
    for i in range(3):
        attempt = QueueService(db, {}, clock=lambda i=i: now + timedelta(minutes=6 * i))
        with pytest.raises(RuntimeError):
            attempt.next(WHO)
    later = QueueService(db, {}, clock=lambda: now + timedelta(minutes=20))
    assert later.next(WHO)["status"] == "failed"
    assert (
        len(svc.store.list(*WHO, "research_job_claim", parent=str(b.request_id))) == 3
    )
    assert len(db.read(*WHO)[0].strategies) == 1


def test_manual_paper_approval_not_overwritten_and_pauses_preserved(setup, monkeypatch):
    _, db, svc = setup
    data(svc)
    b = idea()
    svc.enqueue(WHO, b)
    original = execute_run

    def archive(database, store, body, who, **kwargs):
        result = original(database, store, body, who, **kwargs)
        state, v = db.read(*WHO)
        state.strategies[0].stage = "archived"
        state.portfolios[1].regime = "bear"
        db.save(*WHO, v, state, "Manual archive during research")
        return result

    monkeypatch.setattr("quant_engine.research_queue.service.execute_run", archive)
    result = svc.next(WHO)
    state, _ = db.read(*WHO)
    assert result["result"]["stage_updated"] is False
    assert state.strategies[0].stage == "archived"
    assert state.portfolios[1].regime == "bear" and state.paused


def test_synthetic_never_selected_automatically(setup):
    _, _, svc = setup
    data(svc, "synthetic")
    svc.enqueue(WHO, idea(allow_import=False))
    result = svc.next(WHO)
    assert (
        result["status"] == "blocked"
        and "No owned historical data" in result["result"]["reason"]
    )


def test_ai_mapping_survives_data_preparation_interruption(setup, monkeypatch):
    _, db, svc = setup
    data(svc)
    calls = []

    def model(request):
        calls.append(request)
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
                                "text": '{"template":"orb_bull","symbol":"SPY","explanation":"ORB baseline"}',
                            }
                        ],
                    }
                ],
                "usage": {"total_tokens": 30},
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(model))
    cfg = {"QE_CIO_ENABLED": "true", "QE_CIO_API_KEY": "fake", "QE_CIO_MODEL": "test"}
    svc = QueueService(db, cfg, ai_client=http)
    b = idea(use_ai=True)
    svc.enqueue(WHO, b)
    original = svc.select_dataset

    def crash(*args):
        raise RuntimeError("Interrupted after model response")

    monkeypatch.setattr(svc, "select_dataset", crash)
    with pytest.raises(RuntimeError):
        svc.next(WHO)
    assert (
        svc.get(WHO, str(b.request_id))["ai_interpretation"]["usage"]["total_tokens"]
        == 30
    )
    later = QueueService(
        db,
        cfg,
        ai_client=http,
        clock=lambda: datetime.now(timezone.utc) + timedelta(minutes=6),
    )
    completed = later.next(WHO)
    assert completed["status"] == "completed" and len(calls) == 1
    rec = later.store.list(*WHO, "recommendation")[0]["payload"]
    assert rec["estimated_cost_usd"] is None and "Token usage" in rec["cost_basis"]


def test_symbol_extraction_supports_etfs_and_large_caps_without_spy_fallback():
    cases = [
        ("Bullish IWM opening range breakout", "orb_bull", "IWM"),
        ("Bearish DIA VWAP pullback", "vwap_bear", "DIA"),
        ("Test bullish $XLF ORB", "orb_bull", "XLF"),
        ("Test bearish aapl vwap pullback", "vwap_bear", "AAPL"),
        ("Bullish NVDA opening range breakout", "orb_bull", "NVDA"),
        ("TEST BULLISH QQQ ORB", "orb_bull", "QQQ"),
    ]
    for text, expected_template, expected_symbol in cases:
        res = rules(text)
        assert res.template == expected_template, text
        assert res.symbol == expected_symbol, text

    # Unsupported, missing, or multiple symbols must NEVER silently substitute SPY
    rejected_cases = [
        ("Bullish GME opening range breakout", "GME"),
        ("Bearish $FAKE VWAP pullback", "FAKE"),
        ("Bullish XYZQ ORB", "XYZQ"),
        ("bullish arkk orb", "No supported symbol"),
        ("Bullish opening range breakout", "No supported symbol"),
        ("Bullish SPY and IWM ORB", "Multiple symbols"),
        ("Bullish IWM and GME ORB", "GME"),
    ]
    for text, expected_fragment in rejected_cases:
        res = rules(text)
        assert res.template == "unsupported", text
        assert res.symbol is None, text
        assert expected_fragment in res.explanation, (text, res.explanation)


def test_queue_executes_iwm_and_dia_and_rejects_unsupported_symbol(setup):
    _, db, svc = setup
    iwm_id, iwm_payload = dataset_payload(
        demo_csv(), "IWM", "Disposable IWM fixture", "historical", calendar_verified=True
    )
    svc.research.append(*WHO, "dataset", iwm_id, iwm_payload)

    iwm_job = Idea(request_id=uuid4(), text="Bullish IWM opening range breakout")
    svc.enqueue(WHO, iwm_job)
    iwm_res = svc.next(WHO)
    assert iwm_res["status"] == "completed", iwm_res
    assert iwm_res["plan"]["interpretation"]["symbol"] == "IWM"
    assert iwm_res["plan"]["dataset"]["symbol"] == "IWM"

    # Unsupported symbol must block cleanly without creating a strategy or substituting SPY
    before_strategies = len(db.read(*WHO)[0].strategies)
    bad_job = Idea(request_id=uuid4(), text="Bullish XYZQ opening range breakout")
    svc.enqueue(WHO, bad_job)
    bad_res = svc.next(WHO)
    assert bad_res["status"] == "blocked"
    assert "XYZQ" in bad_res["result"]["reason"]
    assert len(db.read(*WHO)[0].strategies) == before_strategies

    # Alpaca auto-import works for DIA when keys and history client are configured
    bars = [
        {
            "t": b.start.isoformat(),
            "o": str(b.o),
            "h": str(b.h),
            "l": str(b.l),
            "c": str(b.c),
            "v": str(b.volume),
        }
        for b in parse_csv(demo_csv())
    ]
    sessions = sorted({r["t"][:10] for r in bars})

    def alpaca_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v2/calendar":
            return httpx.Response(200, json=[{"date": d, "open": "09:30", "close": "16:00"} for d in sessions])
        assert req.url.params["symbols"] == "DIA"
        return httpx.Response(200, json={"bars": {"DIA": bars}, "next_page_token": None})

    dia_svc = QueueService(
        db,
        {"ALPACA_PAPER_KEY_ID": "fake-key", "ALPACA_PAPER_SECRET_KEY": "fake-secret"},
        history_client=httpx.Client(transport=httpx.MockTransport(alpaca_handler)),
    )
    dia_job = Idea(request_id=uuid4(), text="Bearish DIA VWAP pullback")
    dia_svc.enqueue(WHO, dia_job)
    dia_res = dia_svc.next(WHO)
    assert dia_res["status"] == "completed", dia_res
    assert dia_res["plan"]["interpretation"]["symbol"] == "DIA"
    assert dia_res["plan"]["interpretation"]["template"] == "vwap_bear"
    assert dia_res["plan"]["dataset"]["symbol"] == "DIA"


def test_holdout_reservation_and_reuse_tracked_per_symbol_and_template(setup):
    _, _, svc = setup
    for sym in ("SPY", "IWM"):
        did, payload = dataset_payload(
            demo_csv(), sym, f"Disposable {sym} fixture", "historical", calendar_verified=True
        )
        svc.research.append(*WHO, "dataset", did, payload)

    # 1. SPY orb_bull -> fresh reservation
    svc.enqueue(WHO, Idea(request_id=uuid4(), text="Bullish SPY opening range breakout"))
    r1 = svc.next(WHO)
    assert r1["status"] == "completed"
    assert r1["plan"]["holdout_reused"] is False

    # 2. SPY orb_bull again -> reused!
    svc.enqueue(WHO, Idea(request_id=uuid4(), text="Bullish SPY opening range breakout"))
    r2 = svc.next(WHO)
    assert r2["status"] == "completed"
    assert r2["plan"]["holdout_reused"] is True
    assert any("already reserved" in reason for reason in r2["result"]["validation_reasons"])

    # 3. SPY vwap_bull (same symbol, different template) -> fresh reservation!
    svc.enqueue(WHO, Idea(request_id=uuid4(), text="Bullish SPY VWAP pullback"))
    r3 = svc.next(WHO)
    assert r3["status"] == "completed"
    assert r3["plan"]["holdout_reused"] is False

    # 4. IWM orb_bull (different symbol, same template) -> fresh reservation!
    svc.enqueue(WHO, Idea(request_id=uuid4(), text="Bullish IWM opening range breakout"))
    r4 = svc.next(WHO)
    assert r4["status"] == "completed"
    assert r4["plan"]["holdout_reused"] is False

    # 5. IWM orb_bull again -> reused!
    svc.enqueue(WHO, Idea(request_id=uuid4(), text="Bullish IWM opening range breakout"))
    r5 = svc.next(WHO)
    assert r5["status"] == "completed"
    assert r5["plan"]["holdout_reused"] is True


def test_ai_interpreter_accepts_iwm_and_rejects_unsupported_symbol():
    cfg = {"QE_CIO_ENABLED": "true", "QE_CIO_API_KEY": "fake", "QE_CIO_MODEL": "test"}

    ok_http = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": '{"template":"orb_bull","symbol":"IWM","explanation":"IWM ORB baseline"}',
                                }
                            ],
                        }
                    ],
                    "usage": {"total_tokens": 25},
                },
            )
        )
    )
    res, _ = interpret("Bullish IWM ORB", cfg, ok_http)
    assert res.template == "orb_bull" and res.symbol == "IWM"

    bad_sym_http = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": '{"template":"orb_bull","symbol":"XYZQ","explanation":"Invalid ticker"}',
                                }
                            ],
                        }
                    ],
                },
            )
        )
    )
    with pytest.raises(ValueError):
        interpret("Bullish XYZQ ORB", cfg, bad_sym_http)


def _trending_bars(start_date: str, end_date: str, holidays: set[str] | None = None):
    """Build deterministic trending 5-min RTH bars (with DST and optional 13:00 early close)."""
    holidays = holidays or set()
    day = datetime.fromisoformat(start_date + "T09:30:00").replace(tzinfo=ET)
    end_dt = datetime.fromisoformat(end_date + "T09:30:00").replace(tzinfo=ET)
    bars = []
    calendar_rows = []
    while day.date() <= end_dt.date():
        iso = day.date().isoformat()
        if day.weekday() <= 4 and iso not in holidays:
            close_hour = 13 if iso == "2026-11-27" else 16
            calendar_rows.append({"date": iso, "open": "09:30", "close": f"{close_hour:02d}:00"})
            n_bars = 42 if close_hour == 13 else 78
            close_dt = day.replace(hour=close_hour, minute=0)
            for i in range(n_bars):
                p = Decimal("100") + Decimal(i) * Decimal(".1")
                bars.append(
                    Bar(
                        day.replace(hour=9, minute=30) + timedelta(minutes=5 * i),
                        p,
                        p + Decimal(".12"),
                        p - Decimal(".02"),
                        p + Decimal(".1"),
                        Decimal(10000),
                        close_dt,
                    )
                )
        day += timedelta(days=1)
    return bars, calendar_rows


def test_research_queue_lookback_defaults_validation_and_clamping(setup):
    client, _, svc = setup
    overview = client.get("/api/research-queue/jobs").json()
    assert overview["default_lookback_days"] == 60
    assert overview["allowed_lookback_days"] == [30, 60, 90, 120, 180]
    assert overview["max_lookback_days"] == 180

    # Default stays 60 when lookback_days is omitted.
    default_id = str(uuid4())
    r_default = client.post(
        "/api/research-queue/jobs",
        json={"request_id": default_id, "text": "Bullish SPY opening range breakout"},
    )
    assert r_default.status_code == 200
    assert r_default.json()["lookback_days"] == 60

    # Idempotency rejects changing lookback_days under the same request_id.
    r_conflict = client.post(
        "/api/research-queue/jobs",
        json={
            "request_id": default_id,
            "text": "Bullish SPY opening range breakout",
            "lookback_days": 180,
        },
    )
    assert r_conflict.status_code == 422

    # Legacy stored research_job without lookback_days still matches default 60 on retry.
    legacy_id = str(uuid4())
    svc.store.commit(
        *WHO,
        [
            {
                "kind": "research_job",
                "id": legacy_id,
                "payload": {
                    "request_id": legacy_id,
                    "text": "Bullish QQQ opening range breakout",
                    "dataset_id": None,
                    "use_ai": False,
                    "allow_import": True,
                },
            }
        ],
    )
    r_legacy = client.post(
        "/api/research-queue/jobs",
        json={"request_id": legacy_id, "text": "Bullish QQQ opening range breakout"},
    )
    assert r_legacy.status_code == 200
    assert r_legacy.json()["lookback_days"] == 60

    # All allowed options work, and values above 180 clamp to 180.
    for days in (30, 90, 120, 180):
        res = client.post(
            "/api/research-queue/jobs",
            json={
                "request_id": str(uuid4()),
                "text": "Bullish SPY opening range breakout",
                "lookback_days": days,
            },
        )
        assert res.status_code == 200
        assert res.json()["lookback_days"] == days

    clamped = client.post(
        "/api/research-queue/jobs",
        json={
            "request_id": str(uuid4()),
            "text": "Bullish SPY opening range breakout",
            "lookback_days": 365,
        },
    )
    assert clamped.status_code == 200
    assert clamped.json()["lookback_days"] == 180

    # Invalid lookbacks fail closed with 422.
    for bad in (0, -30, 45, 75, True, False, "abc", 60.5):
        res = client.post(
            "/api/research-queue/jobs",
            json={
                "request_id": str(uuid4()),
                "text": "Bullish SPY opening range breakout",
                "lookback_days": bad,
            },
        )
        assert res.status_code == 422, bad


def test_research_queue_180_day_import_overrides_shorter_saved_dataset_and_validates(setup):
    _, db, svc = setup
    now = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)
    holidays = {"2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26"}

    # Pre-seed an older 60-day SPY dataset so we verify requesting 180 days fetches 180 days.
    bars_60, _ = _trending_bars("2026-09-30", "2026-11-29", holidays)
    short_id, short_payload = dataset_payload(
        csv_text(bars_60), "SPY", "Prior 60-day fixture", "historical", calendar_verified=True
    )
    svc.research.append(*WHO, "dataset", short_id, short_payload)

    bars_180, cal_180 = _trending_bars("2026-06-02", "2026-11-29", holidays)
    alpaca_rows_180 = [
        {
            "t": b.start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "o": str(b.o),
            "h": str(b.h),
            "l": str(b.l),
            "c": str(b.c),
            "v": str(b.volume),
        }
        for b in bars_180
    ]
    calendar_calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v2/calendar":
            calendar_calls.append(
                (req.url.params["start"], req.url.params["end"])
            )
            return httpx.Response(200, json=cal_180)
        sym = req.url.params["symbols"]
        return httpx.Response(200, json={"bars": {sym: alpaca_rows_180}, "next_page_token": None})

    q = QueueService(
        db,
        {"ALPACA_PAPER_KEY_ID": "fake-key", "ALPACA_PAPER_SECRET_KEY": "fake-secret"},
        history_client=httpx.Client(transport=httpx.MockTransport(handler)),
        clock=lambda: now,
    )

    # 1. Requesting 180 days imports the full 180-day window even though a 60-day dataset exists.
    job_180 = Idea(
        request_id=uuid4(),
        text="Bullish SPY opening range breakout",
        lookback_days=180,
    )
    q.enqueue(WHO, job_180)
    res_180 = q.next(WHO)
    assert res_180["status"] == "completed", res_180
    assert calendar_calls == [("2026-06-02", "2026-11-29")]
    assert res_180["lookback_days"] == 180
    assert res_180["plan"]["lookback_days"] == 180
    assert res_180["plan"]["dataset"]["calendar_verified"] is True
    assert res_180["plan"]["dataset"]["sessions"] == 125
    assert res_180["plan"]["holdout_reused"] is False
    assert res_180["result"]["metrics"]["holdout"]["trades"] >= 30
    assert res_180["result"]["stage"] == "validated"
    assert res_180["result"]["paper_approved"] is False

    # 2. A second 180-day job on SPY (different template) reuses the saved 180-day dataset.
    job_vwap = Idea(
        request_id=uuid4(),
        text="Bullish SPY VWAP pullback",
        lookback_days=180,
    )
    q.enqueue(WHO, job_vwap)
    res_vwap = q.next(WHO)
    assert res_vwap["status"] == "completed", res_vwap
    assert len(calendar_calls) == 1
    assert res_vwap["plan"]["request"]["dataset_id"] == res_180["plan"]["request"]["dataset_id"]
    assert res_vwap["plan"]["holdout_reused"] is False

    # 3. Default lookback (60 days) on a new symbol (QQQ) still requests 60 calendar days.
    bars_qqq_60, cal_qqq_60 = _trending_bars("2026-09-30", "2026-11-29", holidays)
    alpaca_rows_qqq = [
        {
            "t": b.start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "o": str(b.o),
            "h": str(b.h),
            "l": str(b.l),
            "c": str(b.c),
            "v": str(b.volume),
        }
        for b in bars_qqq_60
    ]
    qqq_calls = []

    def qqq_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v2/calendar":
            qqq_calls.append((req.url.params["start"], req.url.params["end"]))
            return httpx.Response(200, json=cal_qqq_60)
        return httpx.Response(200, json={"bars": {"QQQ": alpaca_rows_qqq}, "next_page_token": None})

    q_qqq = QueueService(
        db,
        {"ALPACA_PAPER_KEY_ID": "fake-key", "ALPACA_PAPER_SECRET_KEY": "fake-secret"},
        history_client=httpx.Client(transport=httpx.MockTransport(qqq_handler)),
        clock=lambda: now,
    )
    q_qqq.enqueue(WHO, Idea(request_id=uuid4(), text="Bullish QQQ opening range breakout"))
    res_qqq = q_qqq.next(WHO)
    assert res_qqq["status"] == "completed", res_qqq
    assert qqq_calls == [("2026-09-30", "2026-11-29")]
    assert res_qqq["lookback_days"] == 60
    assert res_qqq["plan"]["lookback_days"] == 60


def test_holdout_reuse_semantics_across_lookback_windows(setup):
    _, _, svc = setup
    holidays = {"2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26"}

    # Earlier 60-day window ending 2026-08-31 (holdout strictly in 2026-08).
    bars_early, _ = _trending_bars("2026-07-02", "2026-08-31", holidays)
    early_id, early_payload = dataset_payload(
        csv_text(bars_early), "SPY", "Early 60d fixture", "historical", calendar_verified=True
    )
    svc.research.append(*WHO, "dataset", early_id, early_payload)

    # Longer 180-day window 2026-06-02..2026-11-29 (holdout starts late Sep 2026 -> months 2026-09/10/11).
    bars_180, _ = _trending_bars("2026-06-02", "2026-11-29", holidays)
    long_id, long_payload = dataset_payload(
        csv_text(bars_180), "SPY", "Long 180d fixture", "historical", calendar_verified=True
    )
    svc.research.append(*WHO, "dataset", long_id, long_payload)

    # Recent 60-day window 2026-09-30..2026-11-29 (holdout in 2026-11, overlaps 180d holdout).
    bars_recent, _ = _trending_bars("2026-09-30", "2026-11-29", holidays)
    recent_id, recent_payload = dataset_payload(
        csv_text(bars_recent), "SPY", "Recent 60d fixture", "historical", calendar_verified=True
    )
    svc.research.append(*WHO, "dataset", recent_id, recent_payload)

    # 1. Early 60d run reserves only 2026-08 for (SPY, orb_bull).
    svc.enqueue(
        WHO,
        Idea(request_id=uuid4(), text="Bullish SPY opening range breakout", dataset_id=early_id, lookback_days=60),
    )
    r_early = svc.next(WHO)
    assert r_early["status"] == "completed"
    assert r_early["plan"]["holdout_reused"] is False

    # 2. 180d run overlaps the early run's holdout ONLY in development (not holdout months 09/10/11) -> fresh!
    svc.enqueue(
        WHO,
        Idea(request_id=uuid4(), text="Bullish SPY opening range breakout", dataset_id=long_id, lookback_days=180),
    )
    r_long = svc.next(WHO)
    assert r_long["status"] == "completed"
    assert r_long["plan"]["holdout_reused"] is False
    assert r_long["result"]["stage"] == "validated"

    # 3. Recent 60d run for the same (SPY, orb_bull) overlaps 2026-11 holdout -> reused!
    svc.enqueue(
        WHO,
        Idea(request_id=uuid4(), text="Bullish SPY opening range breakout", dataset_id=recent_id, lookback_days=60),
    )
    r_overlap = svc.next(WHO)
    assert r_overlap["status"] == "completed"
    assert r_overlap["plan"]["holdout_reused"] is True
    assert any("already reserved" in reason for reason in r_overlap["result"]["validation_reasons"])

    # 4. Different template (vwap_bull) on the same 180d window -> fresh!
    svc.enqueue(
        WHO,
        Idea(request_id=uuid4(), text="Bullish SPY VWAP pullback", dataset_id=long_id, lookback_days=180),
    )
    r_diff_tpl = svc.next(WHO)
    assert r_diff_tpl["status"] == "completed"
    assert r_diff_tpl["plan"]["holdout_reused"] is False

