# Core relay verification — 2026-12-05

Development branch: `dev/core-webhook-relay`, based on `dev/quant-engine` at `6fd10c9`.

| Check | Result |
| --- | --- |
| Existing + new Python regression suites | **521 passed, 1 skipped**, 14.06 seconds |
| Optional skip | VectorBT is not installed in this environment |
| Python runtime | Local existing virtualenv, Python 3.15; deployment target remains Python 3.12 |
| Warning | Existing Starlette TestClient/httpx deprecation |
| SQL migration suite | Passed in disposable PGlite PostgreSQL; owner RLS, anonymous denial, atomic duplicates, exit-first queue and completion |
| Core DOM integration | Passed against actual FastAPI TestClient via stdio, without sockets |
| Existing advanced DOM suites | All six passed: terminal, paper pilot, shadow, automated research, Alpha Center, backtesting |
| JavaScript syntax | `node --check` passed |
| Whitespace/diff check | `git diff --check` passed |
| TradingView quick validation | Valid, zero errors, zero warnings |
| TradingView full indicator compilation/calculation | Success, AMEX:SPY 5m, 300 requested bars, one returned bar; default empty secret, no saved script or alert |
| Desktop Chromium/iPhone WebKit rendering | **Not run successfully**: local socket binding denied; required Playwright browser executable absent |
| Screenshots | **Not captured**; runnable screenshot suite included, no fabricated screenshots |
| Hosted Supabase/real webhook delivery | Not exercised |
| Supabase CLI/advisors | CLI unavailable; no local Supabase stack or hosted schema modified |
| Actual brokerage orders | **None**; every execution assertion uses fake transports |
| Deployment / main merge | **None** |

New scenario coverage includes:
- Bullish and strong-bullish long eligibility; bearish incompatibility; sideways mean reversion.
- Independent direction/high-volatility permissions; missing/invalid/stale/future/incompatible regime rejection.
- Manual overrides and exact expiry; emergency pause remains writable after an override expires.
- Concurrent duplicate webhooks and configuration conflicts; ownership isolation; explicit original-position exit binding.
- New entries stop when globally/strategy paused; worker rechecks updated configuration.
- Exits bypass all directional regimes, stale feeds, pause, removed instrument settings and corrupt entry-risk state.
- Real existing relay selection/submission using fakes; independent premium sizing; deterministic idempotency across restart.
- Lost submission response recovery, late fills, partial-fill remainder cancellation, stop protection and pending-close races.
- Persistent daily/weekly loss latches, including observations between signals; real threads and separate processes.
- Registered-owner session caching/owner mismatch and worker sign-in renewal after token expiry.

Tests establish implementation behavior with controlled data, not profitability, market-data suitability, production parity or broker reliability. Human development rollout must finish rendered browser/screenshot verification, hosted RLS/auth tests, authenticated TradingView delivery and supervised dedicated-account paper validation before treating this as operational trading infrastructure.

See [CORE_RELAY.md](CORE_RELAY.md) for exact commands, migrations, environment variables, architecture audit and limits.
