# Core relay rollout verification — 2026-12-08

PR #30 is already merged. This follow-up starts from integrated development commit
`aeb7e59cf6fdc1381f1b30f103133e38d4c65f10`, preserving the subsequent activity-kind,
owner-override and paper-token-renewal work.

## Completed checks

- All Python suites: **567 passed, 1 optional VectorBT skip**, Python 3.15 local virtualenv.
- Embedded PostgreSQL migration suite and real-ASGI core DOM integration pass.
- Existing `quant-engine-dev` project contains the core relay migration, applied as
  `20261206053746_core_webhook_relay`. Do not apply the same schema again under the repository timestamp.
- Read-only hosted metadata checks confirm `qe_terminal_records` has RLS enabled,
  owner-scoped SELECT/INSERT policies and anonymous-core-read restriction.
  `qe_core_pending` and `qe_terminal_commit` are security-invoker functions.
- Development security advisor reports leaked-password protection disabled.
  See [Supabase remediation](https://supabase.com/docs/guides/auth/password-security#password-strength-and-leaked-password-protection).
  No auth settings were changed.

These schema checks do not substitute for two-user authenticated integration tests.
No hosted rows or schema were mutated, no credentials read, and no worker was activated.

## Browser verification

Local browser download still fails with DNS denial; network permission requests are
unavailable in this session. The GitHub Actions workflow
`.github/workflows/core-relay-verification.yml` runs on this verification branch and
development pull requests, with read-only repository permission and no service credentials.

The job installs pinned test dependencies and Chromium/WebKit, runs Python/migration/DOM
checks, then starts a fresh disposable loopback FastAPI server for each browser suite.
It never starts an execution worker or connects to Supabase, Vercel or a broker.

`core-browser.mjs` covers desktop Chromium and iPhone WebKit. Registration is explicitly
expanded when desktop test data already exists in the iPhone pass. Successful and failed
screenshots plus result JSON are retained in the `core-relay-verification` artifact for
14 days. Advanced UI regressions still run at `/advanced`.

For local execution on a machine with the required browser binaries:
```bash
bash quant_engine/tests/browser/run-browser-verification.sh
```

The strict CSP pass runs without screenshots. A separate pass on fresh disposable state
captures images: WebKit screenshot preparation injects an inline `body {}` style,
which correctly trips the application CSP. CSP is not weakened or bypassed.

Rendered results are pending until the workflow actually completes. Workflow preparation,
syntax checks and DOM tests alone are not a browser pass.

References: [Playwright CI](https://playwright.dev/docs/ci-intro),
[GitHub workflow syntax](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax).

## Remaining rollout gates

1. Inspect the actual desktop/iPhone screenshots and resolve failures.
2. Identify the deployed dashboard preview and confirm its source includes the integrated
   core UI. The original relay's automatic Vercel preview is not the dashboard preview.
3. With a registered development owner, verify login, isolated configuration and authenticated
   TradingView regime delivery while new entries are paused and no core worker is running.
4. Confirm whether the advanced paper pilot is already running. Its token-renewal module
   `quant_engine.paper.worker` is distinct from the core webhook worker
   `quant_engine.relay.worker`. Do not run both against the same account.
5. The owner performs supervised paper activation on one persistent host, with a dedicated
   paper account and its original journal. Follow [CORE_RELAY.md](CORE_RELAY.md).
   Repository rules prohibit brokerage orders from agent sessions, including paper orders.

No production deployment, main merge, purchases or new paid service are part of this follow-up.
