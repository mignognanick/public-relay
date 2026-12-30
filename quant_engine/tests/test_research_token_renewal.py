"""Tests for Supabase dashboard token renewal in the research queue worker."""
from __future__ import annotations

import base64
import json
import logging
import os
import stat
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from quant_engine.backtesting.engine import implementation_hash
from quant_engine.paper.auth import (
    REFRESH_TOKEN_FILENAME,
    TokenRenewalError,
    read_persisted_refresh_token,
    seed_refresh_token,
    write_persisted_refresh_token,
)
from quant_engine.research_queue.worker import (
    ACCESS_TOKEN_KEY,
    OWNER_EMAIL_KEY,
    OWNER_PASSWORD_KEY,
    REFRESH_TOKEN_KEY,
    research_token_provider_from_env,
    run as worker_run,
)

EXPECTED_IMPLEMENTATION_HASH = 'eef3d5f7b5c074ff81ad0251e817dc8ed63b2c67c252ef8239fab7f8e4525af9'
SUPABASE_URL = 'https://YOUR-DEV-PROJECT.supabase.co'
PUBLISHABLE_KEY = 'sb-publishable-placeholder-for-test'
OWNER_ID = 'dev-owner-uuid-1234'


def make_jwt(exp: int | float, sub: str = OWNER_ID, sig: str = 'fake-sig-value') -> str:
    header = base64.urlsafe_b64encode(json.dumps({'alg': 'HS256', 'typ': 'JWT'}).encode()).rstrip(b'=').decode()
    payload = base64.urlsafe_b64encode(json.dumps({'sub': sub, 'exp': exp}).encode()).rstrip(b'=').decode()
    return f'{header}.{payload}.{sig}'


def test_research_implementation_hash_unchanged():
    assert implementation_hash() == EXPECTED_IMPLEMENTATION_HASH


def test_static_research_token_compatibility(tmp_path):
    static_token = 'local-mode-opaque-token-' + 'a' * 32
    provider = research_token_provider_from_env(
        {ACCESS_TOKEN_KEY: static_token},
        storage_dir=tmp_path,
    )
    assert provider.renewal_enabled is False
    assert provider.get_token() == static_token

    seen = []

    def dashboard_handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={'status': 'idle'})

    with httpx.Client(transport=httpx.MockTransport(dashboard_handler)) as dashboard:
        result = worker_run('http://127.0.0.1:8765', provider, True, dashboard)
    assert result['status'] == 'idle'
    assert len(seen) == 1
    assert seen[0].headers['authorization'] == 'Bearer ' + static_token
    assert not (tmp_path / REFRESH_TOKEN_FILENAME).exists()


def test_static_mode_does_not_retry_on_401(tmp_path):
    provider = research_token_provider_from_env(
        {ACCESS_TOKEN_KEY: 'static-expired-token'},
        storage_dir=tmp_path,
    )
    calls = 0

    def dashboard_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401, json={'detail': 'Session expired'})

    with httpx.Client(transport=httpx.MockTransport(dashboard_handler)) as dashboard:
        with pytest.raises(TokenRenewalError):
            worker_run('http://127.0.0.1:8765', provider, True, dashboard)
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
                provider = research_token_provider_from_env(
                    {
                        REFRESH_TOKEN_KEY: seed_rt,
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
        provider = research_token_provider_from_env(
            {
                ACCESS_TOKEN_KEY: initial_jwt,
                REFRESH_TOKEN_KEY: 'rt-initial',
                'QE_SUPABASE_URL': SUPABASE_URL,
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path,
            client=auth_http,
            clock=lambda: now[0],
        )
        assert provider.get_token() == initial_jwt
        assert refresh_calls == 0

        now[0] = datetime.fromtimestamp(initial_exp - 301, tz=timezone.utc)
        assert provider.get_token() == initial_jwt
        assert refresh_calls == 0

        now[0] = datetime.fromtimestamp(initial_exp - 300, tz=timezone.utc)
        assert provider.get_token() == refreshed_jwt
        assert refresh_calls == 1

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
        return httpx.Response(200, json={'status': 'idle'})

    with (
        httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http,
        httpx.Client(transport=httpx.MockTransport(dashboard_handler)) as dashboard_http,
    ):
        provider = research_token_provider_from_env(
            {
                ACCESS_TOKEN_KEY: revoked_jwt,
                REFRESH_TOKEN_KEY: 'rt-seed',
                'QE_SUPABASE_URL': SUPABASE_URL,
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path,
            client=auth_http,
            clock=lambda: now,
        )
        result = worker_run('http://127.0.0.1:8765', provider, True, dashboard_http)

    assert result == {'status': 'idle'}
    assert refresh_calls == 1
    assert dashboard_tokens == ['Bearer ' + revoked_jwt, 'Bearer ' + fresh_jwt]
    assert (tmp_path / REFRESH_TOKEN_FILENAME).read_text(encoding='utf-8').strip() == 'rt-rotated-401'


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
        REFRESH_TOKEN_KEY: 'rt-env-seed-original',
        'QE_SUPABASE_URL': SUPABASE_URL,
        'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
    }

    with httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http:
        first = research_token_provider_from_env(env, storage_dir=tmp_path, client=auth_http, clock=lambda: now)
        assert first.get_token().endswith('.jwt-1')

        restarted = research_token_provider_from_env(env, storage_dir=tmp_path, client=auth_http, clock=lambda: now)
        assert restarted.get_token().endswith('.jwt-2')

    assert seen_refresh_tokens == ['rt-env-seed-original', 'rt-rotated-1']
    assert (tmp_path / REFRESH_TOKEN_FILENAME).read_text(encoding='utf-8').strip() == 'rt-rotated-2'


def test_renewal_failure_fails_closed_without_unauthenticated_retry(tmp_path, caplog):
    now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    seed_rt = 'rt-seed-secret-value'
    dashboard_calls = 0

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={'error': 'invalid_grant', 'error_description': 'secret-body-detail'})

    def dashboard_handler(request: httpx.Request) -> httpx.Response:
        nonlocal dashboard_calls
        dashboard_calls += 1
        return httpx.Response(200, json={'status': 'idle'})

    with (
        httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http,
        httpx.Client(transport=httpx.MockTransport(dashboard_handler)) as dashboard_http,
        caplog.at_level(logging.WARNING, logger='quant_engine.paper.auth'),
    ):
        provider = research_token_provider_from_env(
            {
                REFRESH_TOKEN_KEY: seed_rt,
                'QE_SUPABASE_URL': SUPABASE_URL,
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path,
            client=auth_http,
            clock=lambda: now,
        )
        with pytest.raises(TokenRenewalError, match='renewal failed'):
            worker_run('http://127.0.0.1:8765', provider, True, dashboard_http)

    assert dashboard_calls == 0
    assert 'secret-body-detail' not in caplog.text
    assert seed_rt not in caplog.text
    assert PUBLISHABLE_KEY not in caplog.text


def test_research_and_paper_token_files_are_independent(tmp_path):
    research_dir = tmp_path / 'research-queue'
    paper_dir = tmp_path / 'paper-execution'
    research_dir.mkdir()
    paper_dir.mkdir()
    write_persisted_refresh_token(research_dir / REFRESH_TOKEN_FILENAME, 'rt-research-only')
    write_persisted_refresh_token(paper_dir / REFRESH_TOKEN_FILENAME, 'rt-paper-only')

    now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    seen = []

    def supabase_handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode())['refresh_token'])
        return httpx.Response(
            200,
            json={
                'access_token': make_jwt(int((now + timedelta(hours=1)).timestamp()), sig='from-disk'),
                'refresh_token': 'rt-research-rotated',
                'user': {'id': OWNER_ID, 'is_anonymous': False},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(supabase_handler)) as auth_http:
        provider = research_token_provider_from_env(
            {
                'QE_SUPABASE_URL': SUPABASE_URL,
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=research_dir,
            expected_owner=OWNER_ID,
            client=auth_http,
            clock=lambda: now,
        )
        assert provider.get_token().endswith('.from-disk')

    assert seen == ['rt-research-only']
    assert read_persisted_refresh_token(research_dir / REFRESH_TOKEN_FILENAME) == 'rt-research-rotated'
    assert read_persisted_refresh_token(paper_dir / REFRESH_TOKEN_FILENAME) == 'rt-paper-only'


def test_seed_refresh_token_helper_and_no_secret_in_repr(tmp_path, caplog):
    now = datetime(2026, 12, 7, 15, 0, 0, tzinfo=timezone.utc)
    exp = int((now + timedelta(hours=1)).timestamp())
    email = 'dev-owner@example.com'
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

    provider = research_token_provider_from_env(
        {
            'QE_SUPABASE_URL': SUPABASE_URL,
            'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            OWNER_EMAIL_KEY: email,
            OWNER_PASSWORD_KEY: password,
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


def test_paper_env_keys_do_not_configure_research_provider(tmp_path):
    # Research worker must ignore paper-specific env keys so the workers stay independent.
    with pytest.raises(ValueError, match='access token or Supabase renewal'):
        research_token_provider_from_env(
            {
                'QE_PAPER_TOKEN': 'paper-only-token',
                'QE_PAPER_REFRESH_TOKEN': 'paper-only-refresh',
            },
            storage_dir=tmp_path,
        )


def test_invalid_supabase_config_fails_closed(tmp_path):
    with pytest.raises(ValueError):
        research_token_provider_from_env({REFRESH_TOKEN_KEY: 'rt-1'}, storage_dir=tmp_path)

    with pytest.raises(ValueError):
        research_token_provider_from_env(
            {
                REFRESH_TOKEN_KEY: 'rt-1',
                'QE_SUPABASE_URL': 'http://insecure.supabase.co',
                'QE_SUPABASE_PUBLISHABLE_KEY': PUBLISHABLE_KEY,
            },
            storage_dir=tmp_path,
        )

    with pytest.raises(ValueError):
        research_token_provider_from_env({}, storage_dir=tmp_path)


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
        provider = research_token_provider_from_env(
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
