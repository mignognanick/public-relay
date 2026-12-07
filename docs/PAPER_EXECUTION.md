# Paper execution pilot

This development milestone adds an explicitly activated, single-host worker for **one approved SPY/QQQ ORB/VWAP strategy, one whole share, one attempted entry per New York trading day, and a dedicated Alpaca paper account**. It uses the existing signal implementations, research evidence, configuration authentication and independent risk engine. It does not activate automatically, place live orders, promote strategies, or give AI authority to trade.

The production relay (`api/index.py`, `app.py`, `vercel.json`) is unchanged. The separate adapter is pinned to Alpaca's paper host; importing the production relay would initialize unrelated production settings. This is one execution coordinator around the existing risk/signal engines, not a replacement risk or strategy engine.

## What is working

- An authenticated, owner-scoped research-context endpoint supplies the selected immutable trial/result plus current configuration.
- A human-reviewed local plan binds the dashboard owner, paper account, credential fingerprint, exact configuration/research fingerprint, strategy, symbol, portfolio, weekly equity baseline and fixed limits. A changed configuration or research implementation requires a new review. Broker credentials are never written to the journal or sent to the dashboard.
- The worker checks historical research, provider-calendar verification, at least 30 held-out trades, positive net profit/expectancy after modeled costs, maximum 2% held-out bar-close drawdown, matching implementation hash, human paper promotion, strategy switch, portfolio/global pauses and regime permissions. These checks are minimum gates, not proof of profitability. Two named pairs have an owner-approved PAPER-only waiver of the trade-count, drawdown and holdout-reuse checks; see [OWNER_OVERRIDE.md](OWNER_OVERRIDE.md). The operator must also review trial count and holdout reuse.
- Existing IEX five-minute bars and exchange calendar drive completed-bar signals. Missing, stale, gapped or closed-session data blocks entries. The pilot stops opening positions in the final 30 minutes of a session.
- Fresh paper account equity/prior-close equity feed the existing persistent risk engine. The normal 0.25% trade / 0.75% daily / 2% weekly / 0.50% aggregate risk defaults remain unchanged. One-share sizing is an additional ceiling. Modeled round-trip costs and short-borrow allowance are reserved.
- Entries are one-share limit brackets with broker-held stop and target legs. The worker expires unfilled entries after 60 seconds and requests a protective close five minutes before the verified session close. Existing protection is preserved while the exchange is closed or its clock is stale. Broker-held GTC protection survives a worker stop; a stopped worker cannot guarantee session-end flattening.
- SQLite records submission intent **before** the broker write. Restarts query the same client order ID; uncertain submissions never retry blindly. Risk is kept reserved until confirmed flat. Thread/process locking serializes cooperating workers using the same directory on one host.
- Protective reconciliation runs before dashboard authentication/configuration entry checks. Existing bracket protection is preserved during ordinary dashboard pauses. Pending entries are canceled when authorization changes or becomes unavailable. The local `stop` command requests cancel-and-flatten while the worker continues.
- Cancellation is acknowledged before a market close can be sent. Position quantity is reread and the close is limited to the owned share. A detected two-leg bracket overfill reversal is also closed. Rejected/uncertain close submissions remain visibly blocked for manual review rather than blindly repeated.
- Local status and append-only audit events retain decisions, broker acknowledgements, fills and failures. Home/Controls display owner-authenticated worker reports, with a 90-second freshness window and explicit acknowledgement/version mismatch. Reports are not independently verified broker attestations and grant no execution authority.

## Before activating

1. Review this PR against `dev/quant-engine`. Use an isolated development dashboard and database with the existing research/recommendation migrations. **No new Supabase migration is required**: reports use the existing owner-scoped `heartbeat` records. The local worker creates its private SQLite journal automatically.
2. Use Python 3.12 on a persistent Linux/macOS host and the existing `requirements-dashboard.txt` dependencies. The dashboard may be hosted separately; the worker must not run inside a short-lived Vercel function. Do not use ephemeral storage, multiple hosts, or another journal directory for the same account.
3. Use a **dedicated paper account**, initially flat with no open orders, not the account used by the existing relay or other trading tools. Keep the same private persistent worker directory for its lifetime. Do not delete/reset the risk file or journal to clear a blocker.
4. Complete and review qualifying historical research (select a `120`- or `180`-day lookback under **Data, AI & research limits** in Automated Research if the `60`-day default yields fewer than 30 held-out trades). In the dashboard, explicitly promote that strategy to paper, enable its switch, choose an allowed manual/hybrid regime and unpause the day portfolio/global entries. Automatic regime mode without an explicit valid override remains unavailable. Other portfolios are not activated.
5. Establish a conservative weekly equity baseline from paper-account records, at least current equity. Deposits, withdrawals, account resets and credential changes need a new review. The worker refuses new entries in a new New York ISO week until you prepare/approve a fresh baseline. This first release does not infer historical cash flows.

## Environment variables

Set these privately on the **worker host**, not in browser code or a committed file:

| Variable | Purpose |
| --- | --- |
| `ALPACA_PAPER_KEY_ID` | Dedicated paper-account API key |
| `ALPACA_PAPER_SECRET_KEY` | Dedicated paper-account secret |
| `QE_PAPER_TOKEN` | Authenticated development dashboard owner's access token; local mode can use the same private `QE_LOCAL_TOKEN` (optional when Supabase token renewal is configured; see [PAPER_TOKEN_RENEWAL.md](PAPER_TOKEN_RENEWAL.md)) |
| `QE_PAPER_ENABLED` | Must equal `true` **and** the run command must include `--enable-paper-orders` before writes are possible |

No OpenAI key is needed for execution. Optional AI still interprets ideas/summarizes evidence without order authority. No Public/live credentials are used. For remote dashboards, use HTTPS and a registered user's access token, not a publishable key or service-role key. For multi-hour Supabase sessions, configure automatic refresh-token rotation as documented in [PAPER_TOKEN_RENEWAL.md](PAPER_TOKEN_RENEWAL.md). Session expiry blocks new entries; existing protective reconciliation does not require a functioning dashboard session.

## Prepare, review, approve, run

The following are **operator instructions**, not commands run during development. Run them from the repository root with the environment above configured. Replace capitalized placeholders with your reviewed values. Use the same `--directory` and `--base-url` throughout. Local dashboard setup is in [DASHBOARD.md](DASHBOARD.md).

```sh
python -m quant_engine.paper.worker prepare \
  --base-url http://127.0.0.1:8765 \
  --directory var/paper-execution \
  --run-id RESEARCH_RUN_ID \
  --week-start-equity VERIFIED_CONSERVATIVE_BASELINE
```

Preparation only reads the dashboard and paper account. It displays the exact plan and approval hash. Review the account, strategy, version and limits, then:

```sh
python -m quant_engine.paper.worker approve \
  --directory var/paper-execution \
  --approval-hash EXACT_HASH_FROM_PREPARE \
  --actor 'Your name'
```

Approval records a local human decision; it does not start the worker. Only after review, activate:

```sh
export QE_PAPER_ENABLED=true
python -m quant_engine.paper.worker run \
  --base-url http://127.0.0.1:8765 \
  --directory var/paper-execution \
  --enable-paper-orders
```

This last command **can submit real orders to the paper brokerage**. Monitor the first session in Alpaca's paper UI and the local status. Use `--once` only for a supervised single cycle; it is not a dry-run flag. There is no simulated broker mode in the operational CLI; automated tests inject fakes directly.

```sh
python -m quant_engine.paper.worker status --directory var/paper-execution
# In a second terminal: requests no new entries plus cancel/flatten on the running worker.
python -m quant_engine.paper.worker stop --directory var/paper-execution
```

Keep the worker running until it reports `reconciled_flat` and the paper account has no owned position or pending orders, then stop its process. Dashboard “Pause new entries” does not flatten an existing position. Closing the browser does not stop the worker. If the host is offline, manage the paper account directly; the dashboard cannot issue a remote flatten command in this milestone.

## Failure handling and limits

- **Uncertain submission:** keep the directory intact. The worker looks up the client ID on later polls. If the broker never creates a record (including some rejected POSTs), risk remains reserved and new entries stay blocked. Inspect the broker and journal; there is deliberately no automatic “clear uncertainty” button.
- **Rejected/uncertain protective close:** explicit manual review is required. A rejected market close can leave a position without working bracket legs after cancellation; monitor and close it in the paper brokerage. No silent retry or claim of guaranteed protection is made.
- **Unmanaged same-symbol orders, unexpected position quantity, fractional fill, replacement or account mismatch:** fail closed and preserve existing broker protection when possible. This pilot supports whole-share fills only. It does not manage other tools' positions/orders.
- This is a supervised **paper pilot**, not an unattended production service: no distributed lease, automatic token refresh, hosted worker deployment, remote kill/flatten UI, paging service, multi-strategy allocation, multiple simultaneous positions, portfolio reconciliation across workers or automatic size increase.
- Risk uses a conservative full-share reservation until flat. Limit entries may miss signals; fills can differ from backtest assumptions. IEX is not a consolidated execution feed. Short availability and order acceptance are ultimately decided by the paper broker.
- Configuration checks and remote broker submission cannot be one transaction; pause/revocation is observed on polling and before submission, with pending orders canceled on subsequent reconciliation. Do not interpret the dashboard pause acknowledgement as an instantaneous broker cancellation.
- Broker brackets have provider-specific behavior, including possible simultaneous leg fills and stop slippage. See [Alpaca order documentation](https://docs.alpaca.markets/us/docs/orders-at-alpaca). The one-share limit does not make losses impossible.
- Paper fills are recorded in the local journal. Dashboard holdings/P&L and chart fill ingestion are **not yet wired to this worker**. Dashboard reports are authenticated owner claims, never independently verified account balances or returns. The separate shadow panel remains order-free.
- The new adapter's real network contract/first paper fill has **not** been exercised in this agent session. All trading tests use fakes. A human must perform supervised broker acceptance verification after code review.

## Preview and verification

Review in the development branch; do not merge into main or deploy to production. Reuse the separate development dashboard entrypoint `quant_engine.dashboard.app:app` and its isolated database. Root `app.py` still serves the existing relay, so a generic repository Vercel preview is not automatically the Quant Engine dashboard. The CLI worker stays on the persistent development host; no hosting purchase or deployment was performed.

- **465 Python tests passed, 1 optional VectorBT test skipped**, including 41 new paper integration tests. Local runtime was Python 3.15; Python 3.12 and actual broker integration still need environment-specific verification. One existing Starlette/httpx deprecation warning remains.
- New tests cover lifecycle, journal failure, long/short brackets, timeouts, thread/process concurrency, account/owner/configuration/credential changes, loss rejection, missing protection, dashboard/account-summary/risk-state failure, cancel/fill races, double-leg reversal, rejected exits, authentication, report ownership/idempotency/staleness and paper-only transport.
- New paper DOM workflow, existing terminal and shadow DOM workflows, and embedded PostgreSQL migration regression checks passed.
- Actual in-app browser checked desktop and 390px phone Controls, worker-report provenance and errors. No horizontal overflow or console errors/warnings. These are not physical-iPhone or standalone WebKit tests.
- No production credentials, hosted database mutation, production deployment, paid model calls or brokerage orders occurred.

```sh
python -m pytest -q tests research/tests quant_engine/tests
node quant_engine/tests/browser/migration.mjs
# Separate terminal, disposable local data only:
PYTHONPATH=. python quant_engine/tests/browser/serve_backtesting.py
node quant_engine/tests/browser/paper-dom.mjs
node quant_engine/tests/browser/terminal-dom.mjs
node quant_engine/tests/browser/shadow-dom.mjs
```

## Files

New: `quant_engine/paper/{broker,journal,service,telemetry,worker}.py`, package initializer, `quant_engine/tests/test_paper_execution.py`, `quant_engine/tests/browser/paper-dom.mjs`, this guide and screenshots.

Modified: research API (read-only owned context); terminal API (authenticated reports/status); dashboard `app.js`, `index.html`, `terminal.js` (accurate worker status and polling); shadow DOM expectation; prior milestone guide pointers. No risk-engine, strategy algorithm, production relay, broker-readonly adapter, CI workflow or Supabase schema changes.

Screenshots show explicitly disposable test reports, not actual broker activity:

![Desktop paper controls](screenshots/paper-execution/desktop.jpg)
![Phone paper controls](screenshots/paper-execution/phone.jpg)
