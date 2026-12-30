"""Persistent owner-authenticated queue poller; no broker orders or autonomous searches.

Supports the same Supabase refresh-token renewal as the paper worker, with a
dedicated storage directory and research-specific env keys so the two workers
never share a single-use refresh token file. Static `QE_RESEARCH_TOKEN` alone
keeps the original behavior when renewal is not configured.
"""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import time
from pathlib import Path
from typing import Callable, Mapping
from urllib.parse import urlparse
from datetime import datetime

import httpx

from quant_engine.paper.auth import (
    DashboardTokenProvider,
    TokenRenewalError,
    format_expiry,
    jwt_sub,
    seed_refresh_token,
)

DEFAULT_DIRECTORY = 'var/research-queue'
ACCESS_TOKEN_KEY = 'QE_RESEARCH_TOKEN'
REFRESH_TOKEN_KEY = 'QE_RESEARCH_REFRESH_TOKEN'
OWNER_EMAIL_KEY = 'QE_RESEARCH_OWNER_EMAIL'
OWNER_PASSWORD_KEY = 'QE_RESEARCH_OWNER_PASSWORD'


def origin(base: str) -> str:
    url = urlparse(base)
    if (
        url.username
        or url.password
        or url.query
        or url.fragment
        or url.path not in ('', '/')
    ):
        raise ValueError('Use the dashboard origin without credentials or a path')
    if url.scheme != 'https' and not (
        url.scheme == 'http' and url.hostname in ('localhost', '127.0.0.1', '::1')
    ):
        raise ValueError('Use HTTPS or loopback')
    return base.rstrip('/')


def research_token_provider_from_env(
    env: Mapping[str, str] | None = None,
    *,
    storage_dir: str | os.PathLike[str] | None = None,
    expected_owner: str | None = None,
    client: httpx.Client | None = None,
    clock: Callable[[], datetime] | None = None,
) -> DashboardTokenProvider:
    return DashboardTokenProvider.from_env(
        env,
        storage_dir=storage_dir,
        expected_owner=expected_owner,
        client=client,
        clock=clock,
        access_token_key=ACCESS_TOKEN_KEY,
        refresh_token_key=REFRESH_TOKEN_KEY,
        owner_email_key=OWNER_EMAIL_KEY,
        owner_password_key=OWNER_PASSWORD_KEY,
    )


def run(base: str, token_provider: DashboardTokenProvider, once: bool = False, client: httpx.Client | None = None):
    origin(base)
    owned = client is None
    http = client or httpx.Client(timeout=120, follow_redirects=False)
    try:
        while True:
            response = token_provider.request(
                http,
                'POST',
                base.rstrip('/') + '/api/research-queue/process-next',
            )
            if response.status_code == 401:
                raise TokenRenewalError(
                    'Research worker session unauthorized; check development session'
                )
            response.raise_for_status()
            result = response.json()
            print(
                'Research queue:',
                result['status'],
                '| paper promotion disabled',
                flush=True,
            )
            if once:
                return result
            time.sleep(15)
    finally:
        if owned:
            http.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    parser = argparse.ArgumentParser(description='Bounded automatic research worker')
    parser.add_argument(
        'action',
        nargs='?',
        default='run',
        choices=['run', 'seed-token'],
        help='run the poller (default) or seed a persisted refresh token once',
    )
    parser.add_argument('--base-url', default='http://127.0.0.1:8765')
    parser.add_argument(
        '--directory',
        default=DEFAULT_DIRECTORY,
        help='Private directory for the research worker refresh token (default: var/research-queue)',
    )
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    storage = Path(args.directory)
    try:
        if args.action == 'seed-token':
            email = (
                os.environ.get(OWNER_EMAIL_KEY, '').strip()
                or input('Supabase owner email: ').strip()
            )
            password = getpass.getpass('Supabase owner password: ')
            expected_owner = jwt_sub(os.environ.get(ACCESS_TOKEN_KEY, ''))
            owner_id, exp = seed_refresh_token(
                supabase_url=os.environ.get('QE_SUPABASE_URL', ''),
                publishable_key=os.environ.get('QE_SUPABASE_PUBLISHABLE_KEY', ''),
                email=email,
                password=password,
                storage_dir=storage,
                expected_owner=expected_owner,
            )
            who_label = owner_id or 'unknown'
            print(
                f'Refresh token persisted (mode 600) for owner {who_label}; '
                f'access token expires {format_expiry(exp)}.'
            )
            return
        base = origin(args.base_url)
        with research_token_provider_from_env(os.environ, storage_dir=storage) as token_provider:
            run(base, token_provider, args.once)
    except KeyboardInterrupt:
        print('Research worker stopped; queued jobs remain saved')
    except TokenRenewalError as exc:
        parser.exit(
            1,
            f'Research worker stopped: {exc}. Saved jobs can recover after their lease expires.\n',
        )
    except (httpx.HTTPError, ValueError, KeyError):
        parser.exit(
            1,
            'Research worker stopped: check development session and connection. '
            'Saved jobs can recover after their lease expires.\n',
        )


if __name__ == '__main__':
    main()
