"""Explicitly launched development collector. Dashboard sessions never spawn it."""
import argparse
import os
import time
from urllib.parse import urlparse
import httpx


def run(base, token, once=False, client=None):
    url = urlparse(base)
    if url.username or url.password or url.query or url.fragment or url.path not in ('', '/') or not url.netloc:
        raise ValueError('Use a dashboard origin without credentials or path')
    if url.scheme != 'https' and not (url.scheme=='http' and url.hostname in ('localhost','127.0.0.1','::1')):
        raise ValueError('HTTPS or loopback required')
    if not token:
        raise ValueError('QE_GEX_TOKEN must be an authenticated development session')
    transport = client or httpx.Client(timeout=180, follow_redirects=False)
    try:
        while True:
            response = transport.post(base.rstrip('/')+'/api/gex/collector/tick', headers={'Authorization':'Bearer '+token})
            response.raise_for_status()
            result = response.json()
            print('GEX collector:', result['status'], flush=True)
            if once:
                return result
            time.sleep(300)
    finally:
        if client is None:
            transport.close()


def main():
    parser = argparse.ArgumentParser(description='Observational free-feed GEX collector')
    parser.add_argument('--base-url', default='http://127.0.0.1:8765')
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    try:
        run(args.base_url, os.environ.get('QE_GEX_TOKEN',''), args.once)
    except (ValueError, httpx.HTTPError, KeyError):
        parser.exit(1, 'Collector stopped: check development session and connectivity. No orders submitted.\n')


if __name__ == '__main__':
    main()
