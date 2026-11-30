# Agent connections and order-free shadow mode

For the separately activated one-share paper worker, see [Paper execution pilot](PAPER_EXECUTION.md). The milestone description below retains its original scope.

Branch `dev/agent-shadow-mode` builds on merged `dev/quant-engine` at `76cbee1`. This milestone connects evidence collection and recommendations. It does **not** activate paper trading or connect an execution worker.

## What works

In **Controls → Agent shadow mode**, choose an existing completed ORB/VWAP research run and select **Run shadow check**. The selected run supplies the registered strategy, symbol, template and parameters; the worker does not invent a new strategy or select the most profitable backtest. Synthetic runs can test the interface but are explicitly rejected as qualification evidence.

The Market agent reads existing Alpaca IEX five-minute bars and the paper account's exchange calendar. It accepts only completed regular-session bars, requires contiguous history from the session open, handles exchange-local daylight saving and early closes, and rejects missing data or a latest completed bar more than six minutes old. The displayed bull/bear/chop observation is a simple session-return heuristic (±0.25%), not a validated classifier, and never changes configured regimes.

The Research agent reports the selected run's held-out metrics, data provenance, minimum 30-trade condition, research implementation hash and human paper-approval status. A minimum count is not proof of profitability. There is no automatic strategy promotion, optimization, parameter search or evidence fabrication.

The Risk agent reuses the existing ORB/VWAP signal implementation and independent risk engine. Signals are observations at bar close, not executable quotes. Registry eligibility, pauses, portfolio, regime and session cutoff are recorded. Because a reconciled account/exposure ledger is **not yet connected**, entry preflight deliberately receives an unavailable account snapshot and rejects the entry. No backtest balance is substituted for account equity; no risk reservations, positions or fills are created. No-signal cycles state that no entry was evaluated.

The CIO produces a deterministic explanation by default. Optional OpenAI summaries can explain the evidence, but have no tools, order capability, configuration authority or promotion authority. Their prose cannot change the deterministic risk result. The recommendation inbox receives a review-only recommendation; approving it acknowledges reading evidence, not permission to trade.

Cycles, claims, recommendations and signal rejection events persist under the existing owner-scoped ledger. The worker acknowledges the configuration it observed, separately from an execution acknowledgement, which remains absent. Changes during evaluation mark the result superseded and suppress agent heartbeats, recommendations and chart events from that stale cycle. Claims prevent concurrent duplicate completed cycles within a five-minute strategy/configuration window. A process crash leaves an incomplete claim; it is not silently retried in that window. Later windows can record another observation of a still-fresh bar; this is not order deduplication or an execution ledger.

Rejected signal events appear through the existing chart contract with signal time, observation time, strategy version, configuration version and reasons. **View shadow chart** uses current read-only IEX data. Market bars are not snapshotted in the shadow ledger, so provider history corrections and the chart's seven-day lookback limit historical reconstruction; this is not a certified decision-time market-data archive.

## First connection checklist

1. Review this PR and its migration before integrating it into the development branch. No merge or deployment was performed by this milestone.
2. Use a separate development database and dashboard deployment or run locally. Follow [dashboard setup](DASHBOARD.md) and the [terminal migration order](RECOMMENDATION_TERMINAL.md). Never source the production relay `.env`.
3. For Supabase development, apply `supabase/migrations/20261129200008_shadow_observation_records.sql` after `20261128051647_recommendation_terminal.sql`, and apply `supabase/migrations/20261130180000_cio_daily_attempts.sql` when enabling optional AI CIO summaries. SQLite creates its tables automatically and needs no new migration.
4. Set **paper-account** `ALPACA_PAPER_KEY_ID` and `ALPACA_PAPER_SECRET_KEY` directly in the development host's secret manager. Do not paste keys into chat or commit them. No paid-feed fallback is used. Leave Public/live-account secrets absent. The new worker calls only market-data bars and the paper `/v2/calendar` endpoint; it has no broker order methods.
5. Complete an ORB or VWAP backtest using historical SPY/QQQ data. Select that completed run in Controls. During an open session, run a shadow check and inspect Market freshness, Research evidence, Risk blockers and configuration acknowledgement. Missing keys show unavailable; closed sessions show closed. An empty or blocked report is an honest outcome, not a reason to relax controls.
6. Keep pauses and strategy switches as they are. Shadow observation does not require enabling or promoting a strategy. Compare recorded signals with your expected strategy behavior before advancing any implementation.

## Continuous observation on a development machine

Use the same environment and repository checkout as the dashboard, with Python 3.12 and `requirements-dashboard.txt`. Start the dashboard normally. In a second terminal, set `QE_SHADOW_TOKEN` privately to your development local access token or authenticated development Supabase user access token. This is not a broker key, service-role key, publishable key or Supabase password. For Supabase, obtain a registered user's access token through the development sign-in flow; the worker does not store or refresh passwords/sessions.

For local development, when the local token is already exported in that terminal:

```sh
export QE_SHADOW_TOKEN="$QE_LOCAL_TOKEN"
python -m quant_engine.shadow.worker \
  --base-url http://127.0.0.1:8765 \
  --run-id YOUR_COMPLETED_RESEARCH_RUN_ID \
  --once
```

Copy the run ID from the selected research report or complete cycle record. Remove `--once` for observation every 60 seconds. The server deduplicates by strategy, configuration version and five-minute window. The worker never requests a paid AI summary. Stop with Ctrl-C; no position or protective exit is owned by this worker. Network/authentication failures stop the process with a sanitized message. Refresh an expired user session explicitly before restarting. Do not install this loop inside a short-lived Vercel function; run it on a development machine or separately managed worker host.

Use HTTPS for remote development hosts; HTTP is allowed only on localhost. No redirects are followed. Do not give this worker a service-role token. It operates with the existing owner session, not a new least-privilege service identity; hardened machine identities and session refresh are future work.

## Optional AI CIO connection

Paid model calls are disabled by default and were not made during implementation. To enable them later, configure a development OpenAI project and its own spending controls, then set these server-side variables:

| Variable | Purpose |
| --- | --- |
| `QE_CIO_ENABLED` | Must be exactly `true`; otherwise no model request is made |
| `QE_CIO_API_KEY` | Development project API key, stored only in the host secret manager |
| `QE_CIO_MODEL` | Explicit model identifier available to your project and compatible with the Responses API |
| `QE_CIO_DAILY_LIMIT` | Optional positive integer cap on successful AI attempts per owner per UTC day (default `5`; invalid values log a warning and fall back to `5`). Shared between shadow summaries and research idea interpretation |

No model is selected automatically. Existing dashboard authentication and persistence variables are unchanged. With `QE_CIO_ENABLED`, `QE_CIO_API_KEY` and `QE_CIO_MODEL` present, Controls shows an **unchecked** optional paid-summary checkbox displaying the remaining daily allowance (for example, `5 of 5 AI attempts left today (UTC)`). Select it before starting a cycle if you want that specific summary. A cycle already recorded without AI is not retroactively billed; use a subsequent five-minute window. Before calling OpenAI, the server atomically reserves a `pending` row in `qe_cio_attempts` so concurrent requests cannot exceed `QE_CIO_DAILY_LIMIT`. Only a completed OpenAI response transitions the row to `succeeded` and counts toward the daily cap; failed, timed-out or errored OpenAI calls release the reservation without consuming an attempt, and orphaned `pending` rows from crashes expire automatically after a short TTL (120 seconds). Counts reset each UTC day. This is a request-count cap, not a dollar-budget guarantee. Output is capped at 600 tokens, input at 12,000 serialized characters; dollar cost remains unknown and token usage is recorded when returned.

The request sends only that cycle's symbol/template, market observations, selected research metrics and risk diagnostics to OpenAI. It does not send brokerage keys, dashboard tokens, account identifiers or account balances. `store:false` is requested and no tools are supplied. Review your provider project's data and retention settings separately. Model responses are untrusted advisory text displayed with escaping; missing, refused or incomplete responses fall back to visible deterministic agent evidence.

Implementation references: [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create) and [developer quickstart](https://developers.openai.com/api/docs/quickstart), checked November 29, 2026. The adapter uses existing `httpx`; no new runtime package or subscription was added.

## API

Authenticated `GET /api/shadow/status` returns latest history, current health, pending/incomplete claims, optional AI configuration presence (never keys), daily AI quota counts (`ai_daily_limit`, `ai_attempts_used`, `ai_attempts_remaining`), and `shadow_acknowledged_version`. Recent cycles expire from health after ten minutes. A recent cycle does not prove that a continuously running worker exists. Configuration acknowledgement does not mean market data is ready or execution is active. Refresh the dashboard to retrieve current status.

Authenticated `POST /api/shadow/cycles` accepts:

```json
{"run_id":"OWNED_COMPLETED_RESEARCH_RUN_ID","configuration_version":5,"ai_summary":false}
```

Extra execution/order fields are rejected. Stale configuration returns 409. Unknown or incompatible research returns 422. Duplicate requests return the stored result, or incomplete status if a claim exists without a result. Concurrent claim races can return 409; the owner can refresh/retry the same observation without duplicate records. The worker stops on HTTP failures rather than silently changing the selected strategy or widening authority.

## Validation and limits

- **408 Python tests passed, 1 optional VectorBT test skipped**, across relay, research and Quant Engine on local Python 3.15; target Python 3.12 remains a CI check. One existing Starlette/httpx deprecation warning remains.
- New tests cover authentication, owner isolation, provider GET-only restrictions, missing/stale/gapped data, daylight saving and early closes, future bars, rejected signals, replay availability, duplicate/concurrent claims, configuration races, missing-account risk rejection, AI opt-in/daily cap/failure sanitization and worker host/session restrictions.
- Actual migration executed in embedded PostgreSQL/PGlite: new kinds, duplicate prevention and owner isolation passed alongside all existing migration tests. No hosted Supabase migration or database advisor was run; hosted integration remains to be verified in a development project.
- New shadow DOM and existing recommendation DOM flows passed against disposable fixtures. Actual in-app browser verified desktop and 390px phone Controls, a manual shadow check, correct unavailable-provider state and configuration acknowledgement. No horizontal overflow or browser errors. This is not physical-iPhone or automated WebKit verification; the earlier environment's standalone browser restrictions remain.
- All market and AI requests in automated tests used mocks. No production credentials, real provider requests, paid model calls or brokerage orders were used.

```sh
python -m pytest -q tests research/tests quant_engine/tests
node quant_engine/tests/browser/migration.mjs
# In another terminal, disposable test server:
PYTHONPATH=. python quant_engine/tests/browser/serve_backtesting.py
node quant_engine/tests/browser/shadow-dom.mjs
node quant_engine/tests/browser/terminal-dom.mjs
```

## What still blocks paper trading

A reconciled paper account/positions/open-orders ledger, persistent portfolio-aware risk reservations, durable execution idempotency, order acknowledgement/fill reconciliation and protective-exit lifecycle integration must be implemented and reviewed before an execution worker can be activated. This milestone intentionally has no execution path, simulated fill engine, automatic promotion or risk-limit changes. The investment, alpha and tax agents retain their memo interfaces but are not newly connected workers. A production-grade regime classifier, broader strategy adapters, low-latency feeds and audited decision-time market snapshots are also outside this milestone.

## Files and screenshots

New: `quant_engine/shadow/{agents,api,cio,service,worker}.py`, package initializer, `test_shadow.py`, `shadow-dom.mjs`, shadow migration, this guide and screenshots. Updated: dashboard app/router wiring, terminal Controls and health display, migration tests and the terminal guide. No production relay, independent risk engine, existing strategy implementation or CI workflow was changed.

![Desktop shadow controls](screenshots/shadow-mode/desktop-controls.jpg)
![Phone shadow controls](screenshots/shadow-mode/phone-controls-viewport.jpg)
