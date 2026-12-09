#!/usr/bin/env bash
# Disposable loopback app only. Does not load broker credentials or run an execution worker.
set -euo pipefail
python_bin="${QE_TEST_PYTHON:-.venv/bin/python}"
mkdir -p outputs/core-relay-verification
server_pid=''
cleanup() {
  if [[ -n "$server_pid" ]]; then
    kill "$server_pid" 2>/dev/null || true
    wait "$server_pid" 2>/dev/null || true
    server_pid=''
  fi
}
trap cleanup EXIT
# WebKit screenshots inject an inline animation-sync style. Run CSP assertions
# without screenshots first, then repeat on fresh state solely to capture images.
for run in core-browser:0 core-browser:1 terminal-browser:0 terminal-browser:1 dashboard:1; do
  suite="${run%:*}"
  capture="${run##*:}"
  RELAY_NO_AUTOAPP=1 "$python_bin" -m quant_engine.tests.browser.serve_backtesting > "outputs/core-relay-verification/${suite}-${capture}-server.log" 2>&1 &
  server_pid=$!
  # Refuse to accidentally test a pre-existing listener when our server failed to bind.
  "$python_bin" - "$server_pid" <<'PY'
import os
import sys
import time
import urllib.request
pid=int(sys.argv[1])
for _ in range(60):
    os.kill(pid, 0)
    try:
        with urllib.request.urlopen('http://127.0.0.1:8766/api/session',timeout=1) as response:
            if response.status==200:
                time.sleep(.5)
                os.kill(pid,0)
                break
    except OSError:
        time.sleep(.5)
else:
    raise SystemExit('Disposable test server did not start')
PY
  QE_CAPTURE_SCREENSHOTS="$capture" node "quant_engine/tests/browser/${suite}.mjs" 2>&1 | tee "outputs/core-relay-verification/${suite}-${capture}.log"
  cleanup
done
