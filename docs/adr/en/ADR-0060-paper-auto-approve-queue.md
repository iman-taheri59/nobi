# ADR-0060: Paper-only auto-approval of the Manual Trading Desk approval queue

[فارسی](../fa/ADR-0060-تأیید-خودکار-صف-تأیید-فقط-paper.md) · **English**

- **Status:** Accepted on the working branch `feature/paper-auto-approve`; not released or deployed
- **Date:** 2026-12-01
- **Decision owner:** the operator (request, 2026-12-01)
- **Related:** ADR-0013 (execution modes), ADR-0028 (bounded closed-candle approvals), ADR-0033 (live promotion), ADR-0038 / ADR-0042 (live path boundaries), ADR-0050 (operator-flag pattern)
- **Implementation/evidence:** `server/auto_approve.py`, `server/main.py` (`auto_approve_tick`, `/api/auto/approve`), `index.html` (`#autoApproveRow` on the desk queue card), `nbx-core.js` (`get/postAutoApprove`), `server/tests/test_auto_approve.py`

---

## Decision

The Manual Trading Desk shows **approval-queue** rows priced by `POST /api/risk/plan`. An operator asked for one switch: approve those rows automatically, so the outcomes of *ordered* paper signals can be evaluated continuously instead of only when somebody is at the button.

- A server-held switch with two levels: a default (`off` | `paper`) and optional per-symbol overrides, persisted in the journal KV under `auto_approve`. **OFF by default.** A missing or corrupt snapshot fails closed to `off`. The browser only flips and renders it (`GET/POST /api/auto/approve`; the POST is client-authenticated and audited).
- While armed, an always-alive supervised loop (`auto_approve_tick`, started next to the mode executor) reproduces the desk's own selection, in the same order: LONG signals for `NBX_AUTO_APPROVE_TF` (default `15m`), top 5 by composite, per-symbol `EXEC_MODE` still `semi` — then routes every candidate through **the same function the Approve button calls** (`_paper_order_impl`, `source="QUEUE"`).
- Everything that makes the human click safe applies unchanged: queue provenance and staleness checks (`_queue_context`), the drift guard at placement time, the ten broker gates, and the per-candle idempotency key (`nobi-q-…`) that makes a click/tick pair idempotent. A scan older than a 300 s hard ceiling refuses, regardless of the configured queue age.
- Outcomes are journalled like any control action: audit entries with actor `auto-approve`, paper orders with `source="QUEUE"`, refusals recorded as refused attempts with their named gate. An ambiguous submission is never auto-retried (same rule as the button).
- Per-symbol cooling: after any order-path attempt for a symbol, a further attempt is suppressed for `NBX_AUTO_APPROVE_COOLDOWN_S` (default 1800 s).
- Phase 2 (explicitly **not** in this ADR): user-configurable conditions (composite ≥ N, regime, veto-free, …) so only qualifying rows auto-approve. That phase gets shadow-measured first like every gate; this ADR grants nothing for it.

## Rationale

The purpose is measurement, not throughput: paper orders from the queue need outcomes attached to them, and a human cannot be the control for a 15-minute cadence indefinitely. Automating the *button* while keeping the *gates* — approve only what the desk would show, refuse through the identical path — keeps the system honest: the ten gates and the execution preview remain the final arbiter, and `source="QUEUE"` keeps the orders indistinguishable from human-approved ones in the ledger (as intended for outcome analysis).

What the operator gets is ability to ask "did the signals the desk surfaces actually win?" continuously. What they do not get is a new alpha source, a wider universe, or a live switch.

## Scope

The switch, the loop, the endpoint, the queue-card UI row, tests. **Live execution is out of scope by construction**: this repository holds no exchange key and has no `POST /market/orders` route; promotion to live is an ADR-0033 decision with its own evidence (≥30 dry runs / 5 days / zero unknowns) and owner sign-off. Scoring, gates, thresholds, universe, regime policy and the mode executor (`NBX_EXEC_MODE`) are untouched.

## Consequences

- With the switch OFF (the default), behaviour is bit-for-bit the 2.6.0 desk plus an inert row in the queue card.
- Fixture verification (2026-12-01, mock exchange): the loop ticked (two passes, `considered=10`), placed 0, refused 5 with the same named reasons the page's own diagnostics showed (`queue-price-moved`, `single-asset-cap`, `execution-rr-too-low`). Auto-approval presses the button; it does not widen it.
- Turning it on spends no money and places only paper orders; it can, however, fill the paper book faster than a human would. Disabling is instant (server state, not a page variable).
- The Telegram gap noted in the 2026-12-01 review still applies: an operator who enables this should watch the desk audit trail or the Orders page — there is no push notification yet.
