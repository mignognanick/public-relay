"""Tests for Supabase dashboard token renewal in the paper pilot worker."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
import multiprocessing
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from quant_engine.backtesting.data import ET
from quant_engine.backtesting.engine import implementation_hash
from quant_engine.dashboard.app import create_app
from quant_engine.dashboard.store import SQLiteStore
from quant_engine.paper.auth import (
    DashboardTokenProvider,
    REFRESH_TOKEN_FILENAME,
    TokenRenewalError,
    decode_jwt_payload,
    jwt_exp,
    jwt_sub,
    read_persisted_refresh_token,
    seed_refresh_token,
    write_persisted_refresh_token,
)
from quant_engine.paper.broker import PaperBroker
from quant_engine.paper.journal import Journal
from quant_engine.paper.service import Executor
from quant_engine.paper.worker import fetch_paper_context, send_worker_report
from quant_engine.tests.test_paper_execution import Broker, NOW, context as paper_context

EXPECTED_IMPLEMENTATION_HASH = 'eef3d5f7b5c074ff81ad0251e817dc8ed63b2c67c252ef8239fab7f8e4525af9'
SUPABASE_URL = 'https://dev-quant.supabase.co'
PUBLISHABLE_KEY = 'sb-publishable-secret-key-for-test'
DASHBOARD_ORIGIN = 'https://qe-dev.vercel.app'
OWNER_ID = 'user-owner-uuid-1234'


def make_jwt(exp: int | float, sub: str = OWNER_ID, sig: str = 'fake-sig-value') -> str:
    header = base64.urlsafe_b64encode(json.dumps({'alg': 'HS256', 'typ': 'JWT'}).encode()).rstrip(b'=').decode()
    payload = base64.urlsafe_b64encode(json.dumps({'sub': sub, 'exp': exp}).encode()).rstrip(b'=').decode()
    return f'{header}.{payload}.{sig}'


def test_research_implementation_hash_unchanged():
    assert implementation_hash() == EXPECTED_IMPLEMENTATION_HASH


def test_jwt_decoding_handles_valid_and_malformed_tokens():
    token = make_jwt(1800000000, sub='owner-abc')
    assert decode_jwt_payload(token) == {'sub': 'owner-abc', 'exp': 1800000000}
    assert jwt_exp(token) == 1800000000.0
    assert jwt_sub(token) == 'owner-abc'

    for opaque in ('', 'not-a-jwt', 'a.b', 'a.!!!invalid!!!.c', 'x' * 40):
        assert decode_jwt_payload(opaque) is None
        assert jwt_exp(opaque) is None
        assert jwt_sub(opaque) is None


def test_backward_compat_static_token_only(tmp_path):
    static_token = 'local-mode-opaque-token-' + 'a' * 32
    provider = DashboardTokenProvider.from_env(
        {'QE_PAPER_TOKEN': static_token},
        storage_dir=tmp_path,
    )
    assert provider.renewal_enabled is False
    assert provider.get_token() == static_token

    seen = []

    def dashboard_handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={'ok': True})

    with httpx.Client(transport=httpx.MockTransport(dashboard_handler)) as dashboard:
        resp = provider.request(dashboard, 'GET', DASHBOARD_ORIGIN + '/api/state')
        assert resp.status_code == 200
    assert len(seen) == 1
    assert seen[0].headers['authorization'] == 'Bearer ' + static_token
    assert not (tmp_path / REFRESH_TOKEN_FILENAME).exists()


def test_static_mode_does_not_retry_on_401(tmp_path):
    provider = DashboardTokenProvider.from_env(
        {'QE_PAPER_TOKEN': 'static-expired-token'},
        storage_dir=tmp_path,
    )
    calls = 0

    def dashboard_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401, json={'detail': 'Session expired'})

    with httpx.Client(transport=httpx.MockTransport(dashboard_handler)) as dashboard:
        with pytest.raises(TokenRenewalError):
            fetch_paper_context(dashboard, DASHBOARD_ORIGIN, 'run-1', provider)
    assert calls == 1


def test_refresh_success_and_atomic_persistence_mode_600(tmp_path, caplog):
    clock_now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    new_exp = int((clock_now + timedelta(hours=1)).timestamp())
    new_jwt = make_jwt(new_exp, sub=OWNER_ID, sig='fresh-secret-jwt-sig')
    seed_rt = 'seed-refresh-secret-001'
    rotated_rt = 'rotated-refresh-secret-002'
    supabase_calls = []

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        supabase_calls.append(request)
        body = json.loads(request.content.decode())
        assert request.url.path == '/auth/v1/token'
        assert request.url.params['grant_type'] == 'refresh_token'
        assert request.headers['apikey'] == PUBLISHABLE_KEY
        assert 'x-vercel-protection-bypass' not in request.headers
        assert body == {'refresh_token': seed_rt}
        return httpx.Response(
            200,
            json={
                'access_token': new_jwt,
                'refresh_token': rotated_rt,
                'expires_in': 3600,
                'user': {'id': OWNER_ID, 'is_anonymous': False},
            },
        )

    old_umask = os.umask(0o022)
    try:
        with caplog.at_level(logging.INFO, logger='quant_engine.paper.auth'):
            with httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http:
                provider = DashboardTokenProvider.from_env(
                    {
                        'QE_PAPER_REFRESH_TOKEN': seed_rt,
                        'QE_SUPABASE_URL': SUPABASE_URL,
                        'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
                    },
                    storage_dir=tmp_path,
                    expected_owner=OWNER_ID,
                    client=auth_http,
                    clock=lambda: clock_now,
                )
                token = provider.get_token()
    finally:
        os.umask(old_umask)

    assert token == new_jwt
    assert len(supabase_calls) == 1

    token_file = tmp_path / REFRESH_TOKEN_FILENAME
    assert token_file.exists()
    assert token_file.read_text(encoding='utf-8').strip() == rotated_rt
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert not list(tmp_path.glob('*.tmp'))

    assert 'token refreshed, expires 16:00 UTC' in caplog.text
    for secret in (new_jwt, seed_rt, rotated_rt, PUBLISHABLE_KEY):
        assert secret not in caplog.text


def test_proactive_refresh_near_exp(tmp_path):
    now = [datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)]
    initial_exp = int((now[0] + timedelta(minutes=10)).timestamp())
    initial_jwt = make_jwt(initial_exp, sub=OWNER_ID, sig='initial-sig')
    refreshed_exp = int((now[0] + timedelta(hours=1, minutes=6)).timestamp())
    refreshed_jwt = make_jwt(refreshed_exp, sub=OWNER_ID, sig='refreshed-sig')
    refresh_calls = 0

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        refresh_calls += 1
        return httpx.Response(
            200,
            json={
                'access_token': refreshed_jwt,
                'refresh_token': 'rt-after-proactive',
                'user': {'id': OWNER_ID, 'is_anonymous': False},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http:
        provider = DashboardTokenProvider.from_env(
            {
                'QE_PAPER_TOKEN': initial_jwt,
                'QE_PAPER_REFRESH_TOKEN': 'rt-initial',
                'QE_SUPABASE_URL': SUPABASE_URL,
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path,
            client=auth_http,
            clock=lambda: now[0],
        )
        # 10 minutes remaining (> 5m lead) -> reuse current token without hitting Supabase.
        assert provider.get_token() == initial_jwt
        assert refresh_calls == 0

        # 5 minutes + 1 second remaining -> still reuse.
        now[0] = datetime.fromtimestamp(initial_exp - 301, tz=timezone.utc)
        assert provider.get_token() == initial_jwt
        assert refresh_calls == 0

        # Exactly 5 minutes remaining -> proactively refresh.
        now[0] = datetime.fromtimestamp(initial_exp - 300, tz=timezone.utc)
        assert provider.get_token() == refreshed_jwt
        assert refresh_calls == 1

        # Subsequent call with fresh token -> no extra refresh.
        assert provider.get_token() == refreshed_jwt
        assert refresh_calls == 1


def test_401_triggers_single_refresh_and_retry(tmp_path):
    now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    far_exp = int((now + timedelta(minutes=50)).timestamp())
    revoked_jwt = make_jwt(far_exp, sub=OWNER_ID, sig='revoked-early')
    fresh_jwt = make_jwt(far_exp + 3600, sub=OWNER_ID, sig='fresh-after-401')
    refresh_calls = 0
    dashboard_tokens = []

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        refresh_calls += 1
        return httpx.Response(
            200,
            json={
                'access_token': fresh_jwt,
                'refresh_token': 'rt-rotated-401',
                'user': {'id': OWNER_ID, 'is_anonymous': False},
            },
        )

    def dashboard_handler(request: httpx.Request) -> httpx.Response:
        dashboard_tokens.append(request.headers['authorization'])
        if request.headers['authorization'] == 'Bearer ' + revoked_jwt:
            return httpx.Response(401, json={'detail': 'Session expired'})
        return httpx.Response(200, json={'owner': OWNER_ID, 'version': 1})

    with (
        httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http,
        httpx.Client(transport=httpx.MockTransport(dashboard_handler)) as dashboard_http,
    ):
        provider = DashboardTokenProvider.from_env(
            {
                'QE_PAPER_TOKEN': revoked_jwt,
                'QE_PAPER_REFRESH_TOKEN': 'rt-seed',
                'QE_SUPABASE_URL': SUPABASE_URL,
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path,
            client=auth_http,
            clock=lambda: now,
        )
        payload = fetch_paper_context(dashboard_http, DASHBOARD_ORIGIN, 'run-42', provider)

    assert payload == {'owner': OWNER_ID, 'version': 1}
    assert refresh_calls == 1
    assert dashboard_tokens == ['Bearer ' + revoked_jwt, 'Bearer ' + fresh_jwt]
    assert (tmp_path / REFRESH_TOKEN_FILENAME).read_text(encoding='utf-8').strip() == 'rt-rotated-401'


def test_401_retries_only_once_if_still_unauthorized(tmp_path):
    now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    far_exp = int((now + timedelta(minutes=50)).timestamp())
    first_jwt = make_jwt(far_exp, sub=OWNER_ID, sig='first')
    second_jwt = make_jwt(far_exp + 3600, sub=OWNER_ID, sig='second')
    refresh_calls = 0
    dashboard_calls = 0

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        refresh_calls += 1
        return httpx.Response(
            200,
            json={
                'access_token': second_jwt,
                'refresh_token': 'rt-second',
                'user': {'id': OWNER_ID, 'is_anonymous': False},
            },
        )

    def dashboard_handler(request: httpx.Request) -> httpx.Response:
        nonlocal dashboard_calls
        dashboard_calls += 1
        return httpx.Response(401, json={'detail': 'Still rejected'})

    with (
        httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http,
        httpx.Client(transport=httpx.MockTransport(dashboard_handler)) as dashboard_http,
    ):
        provider = DashboardTokenProvider.from_env(
            {
                'QE_PAPER_TOKEN': first_jwt,
                'QE_PAPER_REFRESH_TOKEN': 'rt-seed',
                'QE_SUPABASE_URL': SUPABASE_URL,
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path,
            client=auth_http,
            clock=lambda: now,
        )
        with pytest.raises(TokenRenewalError):
            fetch_paper_context(dashboard_http, DASHBOARD_ORIGIN, 'run-42', provider)

    assert refresh_calls == 1
    assert dashboard_calls == 2


def test_restart_prefers_persisted_refresh_token_over_env_seed(tmp_path):
    now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    seen_refresh_tokens = []
    responses = [
        {
            'access_token': make_jwt(int((now + timedelta(hours=1)).timestamp()), sig='jwt-1'),
            'refresh_token': 'rt-rotated-1',
            'user': {'id': OWNER_ID, 'is_anonymous': False},
        },
        {
            'access_token': make_jwt(int((now + timedelta(hours=2)).timestamp()), sig='jwt-2'),
            'refresh_token': 'rt-rotated-2',
            'user': {'id': OWNER_ID, 'is_anonymous': False},
        },
    ]

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        seen_refresh_tokens.append(json.loads(request.content.decode())['refresh_token'])
        return httpx.Response(200, json=responses.pop(0))

    env = {
        'QE_PAPER_REFRESH_TOKEN': 'rt-env-seed-original',
        'QE_SUPABASE_URL': SUPABASE_URL,
        'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
    }

    with httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http:
        first = DashboardTokenProvider.from_env(env, storage_dir=tmp_path, client=auth_http, clock=lambda: now)
        assert first.get_token().endswith('.jwt-1')

        # Simulate worker restart with the same journal directory and stale env seed.
        restarted = DashboardTokenProvider.from_env(env, storage_dir=tmp_path, client=auth_http, clock=lambda: now)
        assert restarted.get_token().endswith('.jwt-2')

    assert seen_refresh_tokens == ['rt-env-seed-original', 'rt-rotated-1']
    assert (tmp_path / REFRESH_TOKEN_FILENAME).read_text(encoding='utf-8').strip() == 'rt-rotated-2'


def test_refresh_failure_blocks_new_entries_and_preserves_open_position(tmp_path, monkeypatch, caplog):
    c = paper_context()
    b = Broker()
    j = Journal(tmp_path)
    market = {'status': 'ready', 'source': 'fake IEX fixture', 'last_bar_at': NOW.isoformat()}
    bar = SimpleNamespace(c=Decimal('100'), session_close=NOW.replace(hour=13, minute=0, second=0))
    monkeypatch.setattr('quant_engine.paper.service.signals', lambda *args: [True])

    fail_refresh = False

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        if fail_refresh:
            return httpx.Response(400, json={'error': 'invalid_grant', 'error_description': 'secret-body-detail'})
        exp = int((b.now + timedelta(hours=1)).timestamp())
        return httpx.Response(
            200,
            json={
                'access_token': make_jwt(exp, sub='test-owner'),
                'refresh_token': 'rt-next',
                'user': {'id': 'test-owner', 'is_anonymous': False},
            },
        )

    def dashboard_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=deepcopy(c))

    with (
        httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http,
        httpx.Client(transport=httpx.MockTransport(dashboard_handler)) as dash_http,
    ):
        provider = DashboardTokenProvider.from_env(
            {
                'QE_PAPER_REFRESH_TOKEN': 'rt-seed-secret',
                'QE_SUPABASE_URL': SUPABASE_URL,
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path,
            expected_owner='test-owner',
            client=auth_http,
            clock=lambda: b.now,
        )
        executor = Executor(
            j,
            b,
            lambda: fetch_paper_context(dash_http, DASHBOARD_ORIGIN, 'test-run', provider),
            {},
            clock=lambda: b.now,
            market=lambda *args: (market, [bar]),
        )
        plan = executor.prepare('10000')
        executor.approve(plan['approval_hash'], 'Test operator')

        # Force renewal failure while flat -> blocks new entries cleanly with no broker orders.
        fail_refresh = True
        b.now = b.now + timedelta(minutes=56)
        with caplog.at_level(logging.WARNING, logger='quant_engine.paper.auth'):
            blocked = executor.cycle()
        assert blocked['status'] == 'blocked'
        assert 'renewal' in blocked['reason'].lower()
        assert not b.writes
        assert 'secret-body-detail' not in caplog.text
        assert 'rt-seed-secret' not in caplog.text

        # Now recover auth, enter a position, fill it, then break renewal again.
        fail_refresh = False
        b.now = NOW
        assert executor.cycle()['status'] == 'submitted_pending_reconciliation'
        b.fill_entry()
        assert len(b.writes) == 1

        fail_refresh = True
        b.now = NOW + timedelta(minutes=56)
        # Existing broker stop/target legs stay untouched.
        assert executor.cycle()['status'] == 'protected_position'
        assert not b.cancel_calls
        assert len(b.writes) == 1

        # Protective session-end close still executes despite renewal failure.
        b.now = NOW.replace(hour=12, minute=56)
        assert executor.cycle()['status'] == 'protective_close_submitted'
        assert len(b.writes) == 2


def test_password_fallback_used_only_when_refresh_fails_and_both_set(tmp_path, caplog):
    now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    fallback_exp = int((now + timedelta(hours=1)).timestamp())
    fallback_jwt = make_jwt(fallback_exp, sub=OWNER_ID, sig='fallback-jwt-sig')
    email = 'nick-owner@example.test'
    password = 'super-secret-owner-password-999'
    grants_seen = []

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        grant = request.url.params['grant_type']
        grants_seen.append(grant)
        if grant == 'refresh_token':
            return httpx.Response(400, json={'error': 'invalid_grant'})
        body = json.loads(request.content.decode())
        assert body == {'email': email, 'password': password}
        assert request.headers['apikey'] == PUBLISHABLE_KEY
        return httpx.Response(
            200,
            json={
                'access_token': fallback_jwt,
                'refresh_token': 'rt-from-password-fallback',
                'user': {'id': OWNER_ID, 'is_anonymous': False},
            },
        )

    with caplog.at_level(logging.INFO, logger='quant_engine.paper.auth'):
        with httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http:
            provider = DashboardTokenProvider.from_env(
                {
                    'QE_PAPER_REFRESH_TOKEN': 'rt-expired-seed',
                    'QE_PAPER_OWNER_EMAIL': email,
                    'QE_PAPER_OWNER_PASSWORD': password,
                    'QE_SUPABASE_URL': SUPABASE_URL,
                    'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
                },
                storage_dir=tmp_path,
                expected_owner=OWNER_ID,
                client=auth_http,
                clock=lambda: now,
            )
            token = provider.get_token()

    assert token == fallback_jwt
    assert grants_seen == ['refresh_token', 'password']
    assert (tmp_path / REFRESH_TOKEN_FILENAME).read_text(encoding='utf-8').strip() == 'rt-from-password-fallback'
    assert 'token refreshed via password fallback, expires 16:00 UTC' in caplog.text
    for secret in (email, password, fallback_jwt, 'rt-expired-seed', 'rt-from-password-fallback', PUBLISHABLE_KEY):
        assert secret not in caplog.text


def test_password_fallback_not_called_when_refresh_succeeds_or_partial_creds(tmp_path):
    now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    grants_seen = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        grants_seen.append(request.url.params['grant_type'])
        return httpx.Response(
            200,
            json={
                'access_token': make_jwt(int((now + timedelta(hours=1)).timestamp())),
                'refresh_token': 'rt-ok',
                'user': {'id': OWNER_ID, 'is_anonymous': False},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as auth_http:
        provider = DashboardTokenProvider.from_env(
            {
                'QE_PAPER_REFRESH_TOKEN': 'rt-good',
                'QE_PAPER_OWNER_EMAIL': 'owner@example.test',
                'QE_PAPER_OWNER_PASSWORD': 'pw',
                'QE_SUPABASE_URL': SUPABASE_URL,
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path,
            client=auth_http,
            clock=lambda: now,
        )
        provider.get_token()
    assert grants_seen == ['refresh_token']

    # Only email set (missing password) -> must fail closed, never attempt password grant.
    partial_grants = []

    def fail_handler(request: httpx.Request) -> httpx.Response:
        partial_grants.append(request.url.params['grant_type'])
        return httpx.Response(400, json={'error': 'invalid_grant'})

    with httpx.Client(transport=httpx.MockTransport(fail_handler)) as auth_http:
        provider = DashboardTokenProvider.from_env(
            {
                'QE_PAPER_REFRESH_TOKEN': 'rt-bad',
                'QE_PAPER_OWNER_EMAIL': 'owner@example.test',
                'QE_SUPABASE_URL': SUPABASE_URL,
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path / 'sub',
            client=auth_http,
            clock=lambda: now,
        )
        with pytest.raises(TokenRenewalError):
            provider.get_token()
    assert partial_grants == ['refresh_token']


def test_owner_mismatch_and_anonymous_rejected_without_overwriting_persisted_token(tmp_path, caplog):
    now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    token_file = tmp_path / REFRESH_TOKEN_FILENAME
    token_file.write_text('rt-existing-owner\n', encoding='utf-8')
    os.chmod(token_file, 0o600)

    for bad_user in (
        {'id': 'different-user-id', 'is_anonymous': False},
        {'id': OWNER_ID, 'is_anonymous': True},
    ):
        def handler(request: httpx.Request, user=bad_user) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    'access_token': make_jwt(int((now + timedelta(hours=1)).timestamp()), sub=user['id']),
                    'refresh_token': 'rt-hijack-should-not-persist',
                    'user': user,
                },
            )

        with httpx.Client(transport=httpx.MockTransport(handler)) as auth_http:
            provider = DashboardTokenProvider.from_env(
                {
                    'QE_SUPABASE_URL': SUPABASE_URL,
                    'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
                },
                storage_dir=tmp_path,
                expected_owner=OWNER_ID,
                client=auth_http,
                clock=lambda: now,
            )
            with pytest.raises(TokenRenewalError):
                provider.get_token()

    assert token_file.read_text(encoding='utf-8').strip() == 'rt-existing-owner'


def test_vercel_bypass_header_never_sent_to_supabase_or_alpaca(tmp_path):
    now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    bypass = 'vercel-bypass-secret-value'
    seen_supabase = []
    seen_dashboard = []
    seen_alpaca = []

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        seen_supabase.append(request)
        return httpx.Response(
            200,
            json={
                'access_token': make_jwt(int((now + timedelta(hours=1)).timestamp())),
                'refresh_token': 'rt-2',
                'user': {'id': OWNER_ID, 'is_anonymous': False},
            },
        )

    def dashboard_handler(request: httpx.Request) -> httpx.Response:
        seen_dashboard.append(request)
        return httpx.Response(200, json={'ok': True})

    def alpaca_handler(request: httpx.Request) -> httpx.Response:
        seen_alpaca.append(request)
        return httpx.Response(200, json={'id': 'acct', 'equity': '10000'})

    with (
        httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http,
        httpx.Client(
            transport=httpx.MockTransport(dashboard_handler),
            headers={'x-vercel-protection-bypass': bypass},
        ) as dashboard_http,
        httpx.Client(transport=httpx.MockTransport(alpaca_handler)) as alpaca_http,
    ):
        provider = DashboardTokenProvider.from_env(
            {
                'QE_PAPER_REFRESH_TOKEN': 'rt-1',
                'QE_SUPABASE_URL': SUPABASE_URL,
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path,
            client=auth_http,
            clock=lambda: now,
        )
        assert provider.request(dashboard_http, 'GET', DASHBOARD_ORIGIN + '/api/state').status_code == 200
        broker = PaperBroker('fake-key', 'fake-secret', client=alpaca_http)
        assert broker.account()['id'] == 'acct'

    assert seen_dashboard[0].headers['x-vercel-protection-bypass'] == bypass
    assert 'x-vercel-protection-bypass' not in seen_supabase[0].headers
    assert 'x-vercel-protection-bypass' not in seen_alpaca[0].headers


def test_concurrent_threads_refresh_only_once(tmp_path):
    now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    stale_jwt = make_jwt(int((now + timedelta(minutes=30)).timestamp()), sig='stale')
    fresh_jwt = make_jwt(int((now + timedelta(hours=1)).timestamp()), sig='fresh')
    refresh_calls = 0

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        refresh_calls += 1
        return httpx.Response(
            200,
            json={
                'access_token': fresh_jwt,
                'refresh_token': f'rt-{refresh_calls}',
                'user': {'id': OWNER_ID, 'is_anonymous': False},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http:
        provider = DashboardTokenProvider.from_env(
            {
                'QE_PAPER_TOKEN': stale_jwt,
                'QE_PAPER_REFRESH_TOKEN': 'rt-0',
                'QE_SUPABASE_URL': SUPABASE_URL,
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path,
            client=auth_http,
            clock=lambda: now,
        )
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: provider.refresh_after_unauthorized(stale_jwt), range(8)))

    assert refresh_calls == 1
    assert all(r == fresh_jwt for r in results)


def test_seed_refresh_token_cli_helper_and_no_secret_in_repr(tmp_path, caplog):
    now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    exp = int((now + timedelta(hours=1)).timestamp())
    email = 'nick@example.test'
    password = 'secret-password-seed'
    seeded_rt = 'seeded-refresh-token-xyz'
    seeded_jwt = make_jwt(exp, sub=OWNER_ID, sig='seeded-jwt')

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params['grant_type'] == 'password'
        return httpx.Response(
            200,
            json={
                'access_token': seeded_jwt,
                'refresh_token': seeded_rt,
                'user': {'id': OWNER_ID, 'is_anonymous': False},
            },
        )

    with caplog.at_level(logging.INFO, logger='quant_engine.paper.auth'):
        with httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http:
            uid, returned_exp = seed_refresh_token(
                supabase_url=SUPABASE_URL,
                publishable_key=PUBLISHABLE_KEY,
                email=email,
                password=password,
                storage_dir=tmp_path,
                expected_owner=OWNER_ID,
                client=auth_http,
                clock=lambda: now,
            )

    assert uid == OWNER_ID
    assert returned_exp == float(exp)
    path = tmp_path / REFRESH_TOKEN_FILENAME
    assert path.read_text(encoding='utf-8').strip() == seeded_rt
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    for secret in (email, password, seeded_rt, seeded_jwt, PUBLISHABLE_KEY):
        assert secret not in caplog.text

    provider = DashboardTokenProvider.from_env(
        {
            'QE_SUPABASE_URL': SUPABASE_URL,
            'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            'QE_PAPER_OWNER_EMAIL': email,
            'QE_PAPER_OWNER_PASSWORD': password,
        },
        storage_dir=tmp_path,
    )
    try:
        rendered = repr(provider)
        assert rendered == 'DashboardTokenProvider(mode=renewable)'
        for secret in (email, password, seeded_rt, PUBLISHABLE_KEY):
            assert secret not in rendered
    finally:
        provider.close()


def test_worker_report_refreshes_on_401(tmp_path):
    now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    old_jwt = make_jwt(int((now + timedelta(minutes=30)).timestamp()), sig='old-report-jwt')
    new_jwt = make_jwt(int((now + timedelta(hours=1)).timestamp()), sig='new-report-jwt')
    attempts = 0

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                'access_token': new_jwt,
                'refresh_token': 'rt-report-new',
                'user': {'id': OWNER_ID, 'is_anonymous': False},
            },
        )

    def dashboard_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if request.headers['authorization'] == 'Bearer ' + old_jwt:
            return httpx.Response(401, json={'detail': 'Expired'})
        return httpx.Response(200, json={'received': True, 'execution_authorized': False})

    with (
        httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http,
        httpx.Client(transport=httpx.MockTransport(dashboard_handler)) as dash_http,
    ):
        provider = DashboardTokenProvider.from_env(
            {
                'QE_PAPER_TOKEN': old_jwt,
                'QE_PAPER_REFRESH_TOKEN': 'rt-report-old',
                'QE_SUPABASE_URL': SUPABASE_URL,
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path,
            client=auth_http,
            clock=lambda: now,
        )
        resp = send_worker_report(dash_http, DASHBOARD_ORIGIN, provider, 3, {'status': 'protected_position'})
    assert resp.status_code == 200
    assert attempts == 2


def test_dashboard_refresh_token_endpoint_owner_only_and_uncached(tmp_path):
    # Local mode rejects refresh-token endpoint.
    local_client = TestClient(create_app(SQLiteStore(tmp_path / 'local.sqlite'), {'QE_LOCAL_TOKEN': 'x' * 40}))
    assert local_client.post(
        '/api/paper-worker/refresh-token',
        json={'email': 'a@b.test', 'password': 'pw'},
    ).status_code == 401
    assert local_client.post(
        '/api/paper-worker/refresh-token',
        headers={'Authorization': 'Bearer ' + 'x' * 40},
        json={'email': 'a@b.test', 'password': 'pw'},
    ).status_code == 400

    # Supabase mode: owner-only, verified user match, never cached.
    def supabase_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/auth/v1/user':
            auth = request.headers.get('authorization', '')
            if auth == 'Bearer owner-jwt':
                return httpx.Response(200, json={'id': OWNER_ID, 'is_anonymous': False})
            if auth == 'Bearer other-jwt':
                return httpx.Response(200, json={'id': 'other-user', 'is_anonymous': False})
            return httpx.Response(401, json={'msg': 'invalid'})
        if request.url.path == '/auth/v1/token':
            body = json.loads(request.content.decode())
            if body['email'] == 'owner@example.test' and body['password'] == 'correct-pw':
                return httpx.Response(
                    200,
                    json={
                        'access_token': 'fresh-owner-jwt',
                        'refresh_token': 'fresh-owner-refresh',
                        'expires_in': 3600,
                        'user': {'id': OWNER_ID, 'is_anonymous': False},
                    },
                )
            if body['email'] == 'other@example.test':
                return httpx.Response(
                    200,
                    json={
                        'access_token': 'other-access',
                        'refresh_token': 'other-refresh',
                        'expires_in': 3600,
                        'user': {'id': 'other-user', 'is_anonymous': False},
                    },
                )
            return httpx.Response(400, json={'error': 'invalid_grant'})
        return httpx.Response(404)

    env = {
        'QE_AUTH_MODE': 'supabase',
        'QE_SUPABASE_URL': SUPABASE_URL,
        'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
        'QE_RELAY_OWNER_ID': OWNER_ID,
    }
    with httpx.Client(transport=httpx.MockTransport(supabase_handler)) as mock_http:
        client = TestClient(create_app(env=env, client=mock_http))

        # Regular /api/login must still NOT expose refresh_token to browser sessions.
        login_resp = client.post('/api/login', json={'email': 'owner@example.test', 'password': 'correct-pw'})
        assert login_resp.status_code == 200
        assert login_resp.json() == {'access_token': 'fresh-owner-jwt'}

        # Unauthenticated caller rejected.
        assert client.post(
            '/api/paper-worker/refresh-token',
            json={'email': 'owner@example.test', 'password': 'correct-pw'},
        ).status_code == 401

        # Different signed-in user rejected when QE_RELAY_OWNER_ID is pinned.
        assert client.post(
            '/api/paper-worker/refresh-token',
            headers={'Authorization': 'Bearer other-jwt'},
            json={'email': 'other@example.test', 'password': 'pw'},
        ).status_code == 403

        # Signed-in owner trying to mint another user's refresh token rejected.
        assert client.post(
            '/api/paper-worker/refresh-token',
            headers={'Authorization': 'Bearer owner-jwt'},
            json={'email': 'other@example.test', 'password': 'pw'},
        ).status_code == 403

        # Signed-in owner with wrong password rejected.
        assert client.post(
            '/api/paper-worker/refresh-token',
            headers={'Authorization': 'Bearer owner-jwt'},
            json={'email': 'owner@example.test', 'password': 'wrong-pw'},
        ).status_code == 401

        # Signed-in owner with matching credentials succeeds and is never cached.
        ok = client.post(
            '/api/paper-worker/refresh-token',
            headers={'Authorization': 'Bearer owner-jwt'},
            json={'email': 'owner@example.test', 'password': 'correct-pw'},
        )
        assert ok.status_code == 200
        assert ok.json() == {
            'access_token': 'fresh-owner-jwt',
            'refresh_token': 'fresh-owner-refresh',
            'expires_in': 3600,
        }
        assert 'no-store' in ok.headers['cache-control'].lower()
        assert ok.headers['pragma'].lower() == 'no-cache'


def test_invalid_supabase_config_fails_closed(tmp_path):
    # Renewal configured without Supabase URL/key raises clear ValueError.
    with pytest.raises(ValueError):
        DashboardTokenProvider.from_env({'QE_PAPER_REFRESH_TOKEN': 'rt-1'}, storage_dir=tmp_path)

    # HTTP (non-HTTPS) Supabase URL rejected.
    with pytest.raises(ValueError):
        DashboardTokenProvider.from_env(
            {
                'QE_PAPER_REFRESH_TOKEN': 'rt-1',
                'QE_SUPABASE_URL': 'http://insecure.supabase.co',
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path,
        )

    # Neither access token nor renewal configured raises ValueError.
    with pytest.raises(ValueError):
        DashboardTokenProvider.from_env({}, storage_dir=tmp_path)


def test_persisted_token_works_without_env_seed_or_access_token(tmp_path):
    now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    write_persisted_refresh_token(tmp_path / REFRESH_TOKEN_FILENAME, 'rt-persisted-only')
    fresh_jwt = make_jwt(int((now + timedelta(hours=1)).timestamp()), sig='from-disk')
    seen = []

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode())['refresh_token'])
        return httpx.Response(
            200,
            json={
                'access_token': fresh_jwt,
                'refresh_token': 'rt-persisted-rotated',
                'user': {'id': OWNER_ID, 'is_anonymous': False},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http:
        provider = DashboardTokenProvider.from_env(
            {
                'QE_SUPABASE_URL': SUPABASE_URL,
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path,
            expected_owner=OWNER_ID,
            client=auth_http,
            clock=lambda: now,
        )
        assert provider.get_token() == fresh_jwt

    assert seen == ['rt-persisted-only']
    assert read_persisted_refresh_token(tmp_path / REFRESH_TOKEN_FILENAME) == 'rt-persisted-rotated'


def _write_tokens_process(path_str: str, worker_id: int) -> None:
    target = Path(path_str)
    for idx in range(10):
        write_persisted_refresh_token(target, f'rt-proc-{worker_id}-{idx}')


def test_separate_processes_atomic_refresh_token_persistence(tmp_path):
    target = tmp_path / REFRESH_TOKEN_FILENAME
    ctx = multiprocessing.get_context('fork')
    procs = [ctx.Process(target=_write_tokens_process, args=(str(target), wid)) for wid in range(4)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(10)
        assert proc.exitcode == 0

    final = read_persisted_refresh_token(target)
    assert final is not None and final.startswith('rt-proc-')
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert not list(tmp_path.glob('*.tmp'))


def test_journal_events_never_contain_secrets_on_renewal_failure(tmp_path, monkeypatch):
    c = paper_context()
    b = Broker()
    j = Journal(tmp_path)
    secret_rt = 'rt-super-secret-value-xyz'
    secret_pw = 'pw-super-secret-value-xyz'
    secret_email = 'owner-secret@example.test'
    market = {'status': 'ready', 'source': 'fake IEX fixture', 'last_bar_at': NOW.isoformat()}
    bar = SimpleNamespace(c=Decimal('100'), session_close=NOW.replace(hour=13, minute=0, second=0))
    monkeypatch.setattr('quant_engine.paper.service.signals', lambda *args: [True])

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={'error': 'invalid_grant', 'detail': secret_rt})

    with (
        httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http,
        httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=deepcopy(c)))) as dash_http,
    ):
        # First prepare with a valid static context, then switch executor context to failing provider.
        prep_executor = Executor(j, b, lambda: deepcopy(c), {}, clock=lambda: b.now, market=lambda *a: (market, [bar]))
        plan = prep_executor.prepare('10000')
        prep_executor.approve(plan['approval_hash'], 'Tester')

        provider = DashboardTokenProvider.from_env(
            {
                'QE_PAPER_REFRESH_TOKEN': secret_rt,
                'QE_PAPER_OWNER_EMAIL': secret_email,
                'QE_PAPER_OWNER_PASSWORD': secret_pw,
                'QE_SUPABASE_URL': SUPABASE_URL,
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path,
            expected_owner='test-owner',
            client=auth_http,
            clock=lambda: b.now,
        )
        executor = Executor(
            j,
            b,
            lambda: fetch_paper_context(dash_http, DASHBOARD_ORIGIN, 'test-run', provider),
            {},
            clock=lambda: b.now,
            market=lambda *a: (market, [bar]),
        )
        result = executor.cycle()

    assert result['status'] == 'blocked'
    dumped = json.dumps(j.status())
    for secret in (secret_rt, secret_pw, secret_email, PUBLISHABLE_KEY):
        assert secret not in dumped
