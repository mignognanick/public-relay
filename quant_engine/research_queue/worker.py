"""Persistent owner-authenticated queue poller; no broker orders or autonomous searches."""

import argparse
import os
import time
from urllib.parse import urlparse
import httpx


def run(base, token, once=False, client=None):
    url = urlparse(base)
    if (
        url.username
        or url.password
        or url.query
        or url.fragment
        or url.path not in ("", "/")
    ):
        raise ValueError("Use the dashboard origin without credentials or a path")
    if url.scheme != "https" and not (
        url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")
    ):
        raise ValueError("Use HTTPS or loopback")
    if not token:
        raise ValueError("Set QE_RESEARCH_TOKEN to a development owner session token")
    owned = client is None
    http = client or httpx.Client(timeout=120, follow_redirects=False)
    try:
        while True:
            response = http.post(
                base.rstrip("/") + "/api/research-queue/process-next",
                headers={"Authorization": "Bearer " + token},
            )
            response.raise_for_status()
            result = response.json()
            print(
                "Research queue:",
                result["status"],
                "| paper promotion disabled",
                flush=True,
            )
            if once:
                return result
            time.sleep(15)
    finally:
        if owned:
            http.close()


def main():
    parser = argparse.ArgumentParser(description="Bounded automatic research worker")
    parser.add_argument("--base-url", default="http://127.0.0.1:8765")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    try:
        run(args.base_url, os.environ.get("QE_RESEARCH_TOKEN", ""), args.once)
    except KeyboardInterrupt:
        print("Research worker stopped; queued jobs remain saved")
    except (httpx.HTTPError, ValueError, KeyError):
        parser.exit(
            1,
            "Research worker stopped: check development session and connection. Saved jobs can recover after their lease expires.\n",
        )


if __name__ == "__main__":
    main()
