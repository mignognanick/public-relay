"""Supabase token provider for the paper pilot worker.

Supports three modes:
1. Preferred: Supabase refresh-token rotation persisted atomically (0600) in the
   worker's journal directory, with proactive refresh before JWT `exp` and one
   retry on HTTP 401.
2. Optional fallback: email + password (`grant_type=password`) used only if
   refresh fails and both credentials are configured.
3. Backward-compatible static mode: `QE_PAPER_TOKEN` alone behaves identically
   to the original worker without requiring Supabase settings.

Never logs access tokens, refresh tokens, passwords, or raw provider payloads.
"""
from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import logging
import math
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

DEFAULT_REFRESH_MARGIN_SECONDS = 300
REFRESH_TOKEN_FILENAME = 'refresh_token'
REFRESH_LOCK_FILENAME = 'refresh_token.lock'


class TokenRenewalError(RuntimeError):
    """Raised when obtaining or renewing a dashboard access token fails."""


def supabase_origin(value: str) -> str:
    cleaned = (value or '').strip()
    parsed = urlparse(cleaned)
    if (
        parsed.scheme != 'https'
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ('', '/')
    ):
        raise ValueError('QE_SUPABASE_URL must be an HTTPS Supabase project origin')
    return cleaned.rstrip('/')


def decode_jwt_payload(token: str) -> dict[str, Any] | None:
    if not isinstance(token, str):
        return None
    parts = token.split('.')
    if len(parts) != 3 or not parts[1]:
        return None
    payload = parts[1]
    padding = '=' * (-len(payload) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload + padding)
        parsed = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def jwt_exp(token: str) -> float | None:
    payload = decode_jwt_payload(token)
    if not payload:
        return None
    exp = payload.get('exp')
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(exp):
        return None
    return float(exp)


def jwt_sub(token: str) -> str | None:
    payload = decode_jwt_payload(token)
    if not payload:
        return None
    sub = payload.get('sub')
    if isinstance(sub, str) and sub:
        return sub
    return None


def format_expiry(exp: float | None) -> str:
    if exp is None:
        return 'unknown'
    return datetime.fromtimestamp(exp, tz=timezone.utc).strftime('%H:%M UTC')


def read_persisted_refresh_token(path: Path) -> str | None:
    try:
        text = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        raise TokenRenewalError('Persisted refresh token is unreadable; new entries blocked') from None
    token = text.strip()
    return token or None


def write_persisted_refresh_token(path: Path, refresh_token: str) -> None:
    if not isinstance(refresh_token, str) or not refresh_token.strip():
        raise TokenRenewalError('Cannot persist an empty refresh token')
    cleaned = refresh_token.strip()
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as out:
                out.write(cleaned + '\n')
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        raise TokenRenewalError('Failed to persist rotated refresh token; new entries blocked') from None


def _parse_token_response(
    data: Any,
    expected_owner: str | None,
    now_ts: float,
) -> tuple[str, str | None, float | None, str | None]:
    if not isinstance(data, dict):
        raise ValueError('invalid response payload')
    access = data.get('access_token')
    if not isinstance(access, str) or not access.strip():
        raise ValueError('missing access_token')
    access = access.strip()

    refresh = data.get('refresh_token')
    if refresh is not None:
        if not isinstance(refresh, str) or not refresh.strip():
            raise ValueError('invalid refresh_token')
        refresh = refresh.strip()

    user = data.get('user')
    resp_uid: str | None = None
    if user is not None:
        if not isinstance(user, dict):
            raise ValueError('invalid user payload')
        if user.get('is_anonymous'):
            raise ValueError('anonymous account rejected')
        raw_uid = user.get('id')
        if isinstance(raw_uid, str) and raw_uid:
            resp_uid = raw_uid

    token_sub = jwt_sub(access)
    if resp_uid and token_sub and resp_uid != token_sub:
        raise ValueError('user id mismatch between response and JWT')
    resolved_uid = resp_uid or token_sub

    if expected_owner is not None:
        if not resolved_uid or resolved_uid != expected_owner:
            raise ValueError('owner mismatch')

    exp = jwt_exp(access)
    if exp is None:
        raw_expires_at = data.get('expires_at')
        raw_expires_in = data.get('expires_in')
        if (
            not isinstance(raw_expires_at, bool)
            and isinstance(raw_expires_at, (int, float))
            and math.isfinite(raw_expires_at)
        ):
            exp = float(raw_expires_at)
        elif (
            not isinstance(raw_expires_in, bool)
            and isinstance(raw_expires_in, (int, float))
            and math.isfinite(raw_expires_in)
            and raw_expires_in >= 0
        ):
            exp = now_ts + float(raw_expires_in)

    return access, refresh, exp, resolved_uid


def seed_refresh_token(
    *,
    supabase_url: str,
    publishable_key: str,
    email: str,
    password: str,
    storage_dir: str | os.PathLike[str],
    expected_owner: str | None = None,
    client: httpx.Client | None = None,
    clock: Callable[[], datetime] | None = None,
) -> tuple[str | None, float | None]:
    """Authenticate once with Supabase and persist the refresh token (mode 600)."""
    origin_url = supabase_origin(supabase_url)
    key = (publishable_key or '').strip()
    if not key:
        raise ValueError('QE_SUPABASE_PUBLISHABLE_KEY is required')
    if not email.strip() or not password:
        raise ValueError('Owner email and password are required')
    now_fn = clock or (lambda: datetime.now(timezone.utc))
    owns_client = client is None
    http = client or httpx.Client(timeout=10, follow_redirects=False)
    try:
        try:
            response = http.post(
                origin_url + '/auth/v1/token?grant_type=password',
                headers={'apikey': key},
                json={'email': email.strip(), 'password': password},
            )
        except httpx.HTTPError:
            raise TokenRenewalError('Supabase authentication request failed') from None
        if response.status_code != 200:
            raise TokenRenewalError(f'Supabase sign-in rejected (HTTP {response.status_code})')
        try:
            data = response.json()
        except ValueError:
            raise TokenRenewalError('Supabase returned invalid JSON') from None
        try:
            _, refresh, exp, resolved_uid = _parse_token_response(data, expected_owner, now_fn().timestamp())
        except ValueError as exc:
            raise TokenRenewalError(f'Supabase session rejected ({exc})') from None
        if not refresh:
            raise TokenRenewalError('Supabase response did not include a refresh_token')
        write_persisted_refresh_token(Path(storage_dir) / REFRESH_TOKEN_FILENAME, refresh)
        logger.info('token seeded, expires %s', format_expiry(exp))
        return resolved_uid, exp
    finally:
        if owns_client:
            http.close()


class DashboardTokenProvider:
    """Provides valid Bearer tokens for the paper worker's dashboard calls."""

    def __init__(
        self,
        *,
        access_token: str = '',
        refresh_token: str = '',
        supabase_url: str = '',
        publishable_key: str = '',
        owner_email: str = '',
        owner_password: str = '',
        expected_owner: str | None = None,
        storage_dir: str | os.PathLike[str] | None = None,
        refresh_margin_seconds: int = DEFAULT_REFRESH_MARGIN_SECONDS,
        client: httpx.Client | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.refresh_margin_seconds = refresh_margin_seconds
        self._lock = threading.RLock()
        self._storage_path = Path(storage_dir) / REFRESH_TOKEN_FILENAME if storage_dir is not None else None
        self._lock_path = Path(storage_dir) / REFRESH_LOCK_FILENAME if storage_dir is not None else None

        persisted = read_persisted_refresh_token(self._storage_path) if self._storage_path is not None else None
        self._refresh_token = persisted or (refresh_token or '').strip()
        self._owner_email = (owner_email or '').strip()
        self._owner_password = owner_password or ''
        self._password_fallback_enabled = bool(self._owner_email and self._owner_password)
        self._renewal_enabled = bool(self._refresh_token or self._password_fallback_enabled)

        self._access_token = (access_token or '').strip()
        self._expires_at = jwt_exp(self._access_token) if self._access_token else None
        self._expected_owner = expected_owner or (jwt_sub(self._access_token) if self._access_token else None)

        if not self._access_token and not self._renewal_enabled:
            raise ValueError(
                'Set a dashboard access token or Supabase renewal credentials'
            )

        self._supabase_url = ''
        self._publishable_key = ''
        self._owns_client = False
        self._client = client

        if self._renewal_enabled:
            if not supabase_url or not (publishable_key or '').strip():
                raise ValueError(
                    'Token renewal requires QE_SUPABASE_URL and QE_SUPABASE_PUBLISHABLE_KEY'
                )
            self._supabase_url = supabase_origin(supabase_url)
            self._publishable_key = publishable_key.strip()
            if self._client is None:
                self._client = httpx.Client(timeout=10, follow_redirects=False)
                # Ensure a launcher cannot inadvertently inherit dashboard bypass headers here.
                self._client.headers.pop('x-vercel-protection-bypass', None)
                self._owns_client = True

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        storage_dir: str | os.PathLike[str] | None = None,
        expected_owner: str | None = None,
        refresh_margin_seconds: int = DEFAULT_REFRESH_MARGIN_SECONDS,
        client: httpx.Client | None = None,
        clock: Callable[[], datetime] | None = None,
        access_token_key: str = 'QE_PAPER_TOKEN',
        refresh_token_key: str = 'QE_PAPER_REFRESH_TOKEN',
        owner_email_key: str = 'QE_PAPER_OWNER_EMAIL',
        owner_password_key: str = 'QE_PAPER_OWNER_PASSWORD',
    ) -> DashboardTokenProvider:
        source = os.environ if env is None else env
        return cls(
            access_token=source.get(access_token_key, ''),
            refresh_token=source.get(refresh_token_key, ''),
            supabase_url=source.get('QE_SUPABASE_URL', ''),
            publishable_key=source.get('QE_SUPABASE_PUBLISHABLE_KEY', ''),
            owner_email=source.get(owner_email_key, ''),
            owner_password=source.get(owner_password_key, ''),
            expected_owner=expected_owner,
            storage_dir=storage_dir,
            refresh_margin_seconds=refresh_margin_seconds,
            client=client,
            clock=clock,
        )

    @property
    def renewal_enabled(self) -> bool:
        return self._renewal_enabled

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> DashboardTokenProvider:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __repr__(self) -> str:
        mode = 'renewable' if self._renewal_enabled else 'static'
        return f'DashboardTokenProvider(mode={mode})'

    @contextlib.contextmanager
    def _file_lock(self):
        if self._lock_path is None:
            yield
            return
        try:
            self._lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            handle = open(self._lock_path, 'a', encoding='utf-8')
        except OSError:
            raise TokenRenewalError('Token renewal lock unavailable; new entries blocked') from None
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def _is_expiring(self) -> bool:
        if self._expires_at is None:
            return False
        return self.clock().timestamp() >= self._expires_at - self.refresh_margin_seconds

    def get_token(self) -> str:
        with self._lock:
            if not self._renewal_enabled:
                return self._access_token
            if not self._access_token or self._is_expiring():
                self._refresh_locked()
            return self._access_token

    def refresh_after_unauthorized(self, failed_token: str) -> str:
        with self._lock:
            if not self._renewal_enabled:
                raise TokenRenewalError('Dashboard token rejected; renewal is not configured')
            # Avoid burning a single-use refresh token if another thread just refreshed.
            if self._access_token and self._access_token != failed_token and not self._is_expiring():
                return self._access_token
            self._refresh_locked()
            return self._access_token

    def request(
        self,
        dashboard_client: httpx.Client,
        method: str,
        url: str,
        **kwargs: Any,
    ) -> httpx.Response:
        token = self.get_token()
        base_headers = dict(kwargs.pop('headers', None) or {})
        base_headers['Authorization'] = 'Bearer ' + token
        response = dashboard_client.request(method, url, headers=base_headers, **kwargs)
        if response.status_code == 401 and self._renewal_enabled:
            new_token = self.refresh_after_unauthorized(failed_token=token)
            retry_headers = dict(base_headers)
            retry_headers['Authorization'] = 'Bearer ' + new_token
            response = dashboard_client.request(method, url, headers=retry_headers, **kwargs)
        return response

    def _exchange(self, grant_type: str, body: dict[str, str]) -> tuple[str, str | None, float | None, str | None]:
        assert self._client is not None
        try:
            response = self._client.post(
                self._supabase_url + '/auth/v1/token?grant_type=' + grant_type,
                headers={'apikey': self._publishable_key},
                json=body,
            )
        except httpx.HTTPError:
            raise ValueError('network error') from None
        if response.status_code != 200:
            raise ValueError(f'HTTP {response.status_code}')
        try:
            data = response.json()
        except ValueError:
            raise ValueError('invalid JSON') from None
        return _parse_token_response(data, self._expected_owner, self.clock().timestamp())

    def _apply_session(
        self,
        access: str,
        refresh: str | None,
        exp: float | None,
        resolved_uid: str | None,
        *,
        via_fallback: bool,
    ) -> None:
        if refresh and self._storage_path is not None:
            write_persisted_refresh_token(self._storage_path, refresh)
        if refresh:
            self._refresh_token = refresh
        self._access_token = access
        self._expires_at = exp
        if self._expected_owner is None and resolved_uid:
            self._expected_owner = resolved_uid
        if via_fallback:
            logger.info('token refreshed via password fallback, expires %s', format_expiry(exp))
        else:
            logger.info('token refreshed, expires %s', format_expiry(exp))

    def _refresh_locked(self) -> None:
        with self._file_lock():
            if self._storage_path is not None:
                persisted = read_persisted_refresh_token(self._storage_path)
                if persisted:
                    self._refresh_token = persisted

            refresh_error: str | None = None
            if self._refresh_token:
                try:
                    access, new_refresh, exp, resolved_uid = self._exchange(
                        'refresh_token', {'refresh_token': self._refresh_token}
                    )
                    self._apply_session(access, new_refresh, exp, resolved_uid, via_fallback=False)
                    return
                except TokenRenewalError:
                    self._access_token = ''
                    self._expires_at = None
                    logger.warning('token refresh failed (persistence error)')
                    raise
                except ValueError as exc:
                    refresh_error = str(exc)
                    logger.warning('token refresh failed (%s)', refresh_error)

            if self._password_fallback_enabled:
                try:
                    access, new_refresh, exp, resolved_uid = self._exchange(
                        'password',
                        {'email': self._owner_email, 'password': self._owner_password},
                    )
                    self._apply_session(access, new_refresh, exp, resolved_uid, via_fallback=True)
                    return
                except TokenRenewalError:
                    self._access_token = ''
                    self._expires_at = None
                    logger.warning('password fallback token refresh failed (persistence error)')
                    raise
                except ValueError as exc:
                    logger.warning('password fallback token refresh failed (%s)', str(exc))

            self._access_token = ''
            self._expires_at = None
            raise TokenRenewalError('Dashboard token renewal failed; new entries blocked')
