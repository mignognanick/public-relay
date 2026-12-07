"""Human-operated CLI. Never run activated brokerage operations in agent tests."""
import argparse
import getpass
import json
import logging
import os
import time
from urllib.parse import quote, urlparse
from datetime import datetime, timezone
from uuid import uuid4

import httpx

from quant_engine.paper.auth import (
    DashboardTokenProvider,
    TokenRenewalError,
    format_expiry,
    seed_refresh_token,
)
from quant_engine.paper.broker import PaperBroker
from quant_engine.paper.journal import Journal
from quant_engine.paper.service import Executor


def origin(value):
    parsed = urlparse(value)
    if (parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in ('', '/') or not parsed.hostname):
        raise ValueError('Use the development dashboard origin only')
    if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in ('localhost', '127.0.0.1', '::1')):
        raise ValueError('Dashboard requires HTTPS or local loopback')
    return value.rstrip('/')


def fetch_paper_context(dashboard, base, run_id, token_provider):
    response = token_provider.request(
        dashboard,
        'GET',
        base + '/api/research/runs/' + quote(run_id, safe='') + '/paper-context',
    )
    if response.status_code == 401:
        raise TokenRenewalError('Dashboard session unauthorized; new entries blocked')
    response.raise_for_status()
    return response.json()


def send_worker_report(dashboard, base, token_provider, version, result):
    report = token_provider.request(
        dashboard,
        'POST',
        base + '/api/terminal/paper-worker/report',
        json={
            'id': str(uuid4()),
            'configuration_version': version,
            'status': result['status'],
            'detail': result.get('reason', ''),
            'observed_at': datetime.now(timezone.utc).isoformat(),
        },
    )
    report.raise_for_status()
    return report


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    parser = argparse.ArgumentParser(description='One-share paper pilot; dedicated account and persistent single host required')
    parser.add_argument('action', choices=['prepare', 'approve', 'run', 'status', 'stop', 'seed-token'])
    parser.add_argument('--directory', default='var/paper-execution')
    parser.add_argument('--base-url', default='http://127.0.0.1:8765')
    parser.add_argument('--run-id')
    parser.add_argument('--week-start-equity')
    parser.add_argument('--approval-hash')
    parser.add_argument('--actor')
    parser.add_argument('--enable-paper-orders', action='store_true')
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    journal = Journal(args.directory)
    if args.action == 'status':
        print(json.dumps(journal.status(), indent=2))
        return
    if args.action == 'stop':
        with journal.locked():
            journal.meta('stop_entries', True)
            journal.event('stop_requested', {'reason': 'Human requested stop and flatten'})
        print('Stop recorded. Keep the worker running to reconcile and close its position.')
        return
    if args.action == 'run' and (not args.enable_paper_orders or os.environ.get('QE_PAPER_ENABLED') != 'true'):
        parser.error('Paper writes require both QE_PAPER_ENABLED=true and --enable-paper-orders')
    try:
        binding = journal.meta('binding')
        expected_owner = binding.get('owner') if isinstance(binding, dict) else None
        if args.action == 'seed-token':
            email = os.environ.get('QE_PAPER_OWNER_EMAIL', '').strip() or input('Supabase owner email: ').strip()
            password = getpass.getpass('Supabase owner password: ')
            owner_id, exp = seed_refresh_token(
                supabase_url=os.environ.get('QE_SUPABASE_URL', ''),
                publishable_key=os.environ.get('QE_SUPABASE_PUBLISHABLE_KEY', ''),
                email=email,
                password=password,
                storage_dir=journal.directory,
                expected_owner=expected_owner,
            )
            who_label = owner_id or 'unknown'
            print(f'Refresh token persisted (mode 600) for owner {who_label}; access token expires {format_expiry(exp)}.')
            return
        base = origin(args.base_url)
        if args.action == 'prepare' and (not args.run_id or not args.week_start_equity):
            raise ValueError('Prepare requires --run-id and verified --week-start-equity')
        if args.action == 'approve' and (not args.approval_hash or not args.actor):
            raise ValueError('Approve requires --approval-hash and --actor')
        approval = journal.meta('approval')
        run_id = args.run_id if args.action == 'prepare' else (approval or {}).get('plan', {}).get('run_id')
        # Approval itself has no broker or dashboard calls.
        if args.action == 'approve':
            executor = Executor(journal, None, None, {})
            executor.approve(args.approval_hash, args.actor)
            with journal.locked():
                journal.meta('stop_entries', False)
            print('Plan approved locally. Worker has not been started.')
            return
        if not run_id:
            raise ValueError('Prepare and approve a plan first')
        config = {k: os.environ[k] for k in ('ALPACA_PAPER_KEY_ID', 'ALPACA_PAPER_SECRET_KEY') if k in os.environ}
        with (
            DashboardTokenProvider.from_env(
                os.environ,
                storage_dir=journal.directory,
                expected_owner=expected_owner,
            ) as token_provider,
            httpx.Client(timeout=15, follow_redirects=False) as dashboard,
            httpx.Client(timeout=10, follow_redirects=False) as transport,
        ):
            def context():
                return fetch_paper_context(dashboard, base, run_id, token_provider)
            broker = PaperBroker(config.get('ALPACA_PAPER_KEY_ID'), config.get('ALPACA_PAPER_SECRET_KEY'),
                                 enabled=args.action == 'run', client=transport)
            executor = Executor(journal, broker, context, config)
            if args.action == 'prepare':
                plan = executor.prepare(args.week_start_equity)
                plan['dashboard_origin'] = base
                # Bind the reviewed dashboard origin as well as the authenticated owner.
                journal.meta('dashboard_origin', base)
                print(json.dumps(plan, indent=2))
                return
            if journal.meta('dashboard_origin') != base:
                raise ValueError('Dashboard origin differs from the prepared environment')
            last_report = 0
            previous_status = None
            while True:
                try:
                    result = executor.cycle()
                except Exception as exc:
                    # Continue reconciliation on later polls, including when the dashboard
                    # is down. Never log exception text containing tokens/provider payloads.
                    result = {'status': 'unavailable', 'error_type': type(exc).__name__,
                              'reason': 'Inspect local status and paper broker; no blind write retries'}
                    journal.event('cycle', result)
                if time.monotonic() - last_report >= 60 or result['status'] != previous_status:
                    try:
                        send_worker_report(dashboard, base, token_provider, approval['plan']['version'], result)
                        last_report, previous_status = time.monotonic(), result['status']
                    except (httpx.HTTPError, ValueError, TokenRenewalError):
                        result['dashboard_report'] = 'unavailable; local reconciliation continues'
                print(json.dumps(result), flush=True)
                if args.once:
                    return
                time.sleep(5)
    except (ValueError, TokenRenewalError) as exc:
        parser.exit(1, 'Paper pilot setup: ' + str(exc) + '\n')
    except KeyboardInterrupt:
        print('Worker stopped. Broker-held orders remain; inspect the paper account.')
    except Exception as exc:
        parser.exit(1, 'Paper pilot setup failed (' + type(exc).__name__ + '). Check development configuration and the guide.\n')


if __name__ == '__main__':
    main()
