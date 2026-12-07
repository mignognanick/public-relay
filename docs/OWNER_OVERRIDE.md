# Owner override of the paper research gate (PAPER only)

On 2026-12-06 the owner (Nick Mignogna) approved Alpaca **paper** trading for two strategies whose 180-day research runs fail the normal gate:

| Symbol | Template | 180d held-out result | Gate failures |
| --- | --- | --- | --- |
| SPY | `orb_bear` | 32 trades, +$212, expectancy +$6.64, drawdown 2.33% | drawdown above 2%; holdout reused |
| QQQ | `vwap_bear` | 22 trades, +$460, expectancy +$20.90, drawdown 1.66% | fewer than 30 trades; holdout reused |

The allowlist is `quant_engine/owner_override.py::ALLOWLIST` (symbol + template, so it cannot widen to another symbol or direction). A pair is added only on the owner's explicit word.

## What it changes

Only three failures can be waived, and only for an allowlisted pair: the 30-trade minimum, the 2% held-out drawdown limit and "holdout already reserved". Each waiver also has its own bounds (SPY `orb_bear`: at least 30 trades and drawdown at most 3%; QQQ `vwap_bear`: at least 20 trades and drawdown at most 2%). Net profit and expectancy must still be positive.

Still enforced, unchanged: historical (non-synthetic) data, verified calendar, matching research implementation hash, human promotion to the paper stage with a named approver, the strategy switch, global/portfolio pauses, regime permissions, the one-share / one-entry-per-day pilot limits and every risk-engine limit (0.25% trade, 0.50% aggregate, 0.75% daily, 2% weekly). Exits are never blocked by this code. `State.execution` is the literal `PAPER`, the broker adapter is pinned to `paper-api.alpaca.markets`, and `owner_override.py` imports nothing from the broker, so live orders remain impossible.

## Audit trail

- `research_queue.complete` evaluates the override when a research job finishes. The job result and the research recommendation record the failed gates (`validation_reasons`) and an `owner_override` block. When applied, the strategy gets an immutable `owner_override` record (visible on the Strategies card and in `/api/state`). The stage stays `backtested`; nothing is promoted, enabled or approved.
- The dashboard's 30-held-out-trade stage rule uses the strategy's override minimum (20 for QQQ `vwap_bear`). The `owner_override` field cannot be set through a dashboard command.
- `paper.service.qualify` re-evaluates the override from the stored report each time (a changed report or removed allowlist entry stops it). `worker prepare` copies the record into the plan (so it is inside the approval hash) and writes an `owner_override` journal event.
- Each decision writes a `WARNING` log line starting `OWNER OVERRIDE PAPER ...`.

`owner_override.py` is outside the research implementation hash, so adding it does not invalidate research runs.
