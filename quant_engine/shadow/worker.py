"""Authenticated shadow polling client. Broker secrets remain on the dashboard host."""

import argparse
import os
import time
from urllib.parse import urlparse

import httpx


def run(base, token, run_id, once=False, client=None):
    url = urlparse(base)
    if (
        url.username
        or url.password
        or url.query
        or url.fragment
        or url.path not in ("", "/")
    ):
        raise ValueError("Use only the dashboard origin, without credentials or a path")
    if url.scheme != "https" and not (
        url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost", "::1")
    ):
        raise ValueError("Use HTTPS or local loopback")
    if not token:
        raise ValueError(
            "Set QE_SHADOW_TOKEN to your development dashboard session token"
        )
    owned = client is None
    transport = client or httpx.Client(timeout=60, follow_redirects=False)
    try:
        while True:
            headers = {"Authorization": "Bearer " + token}
            response = transport.get(base.rstrip("/") + "/api/state", headers=headers)
            response.raise_for_status()
            version = response.json()["version"]
            response = transport.post(
                base.rstrip("/") + "/api/shadow/cycles",
                headers=headers,
                json={
                    "run_id": run_id,
                    "configuration_version": version,
                    "ai_summary": False,
                },
            )
            response.raise_for_status()
            result = response.json()
            print("Shadow:", result["status"], "| orders: disabled", flush=True)
            if once:
                return result
            time.sleep(60)
    finally:
        if owned:
            transport.close()


def main():
    parser = argparse.ArgumentParser(description="Order-free shadow observation worker")
    parser.add_argument("--base-url", default="http://127.0.0.1:8765")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    try:
        run(
            args.base_url, os.environ.get("QE_SHADOW_TOKEN", ""), args.run_id, args.once
        )
    except KeyboardInterrupt:
        print("Shadow worker stopped; no broker orders were submitted")
    except (ValueError, httpx.HTTPError, KeyError):
        parser.exit(
            1,
            "Shadow worker stopped: check development session, connection and selected research run. No automatic retry on authentication failure.\n",
        )


if __name__ == "__main__":
    main()
