# Trading & Signal-Logic Review Report — nobi

**Date:** 2026-12-24
**Scope:** Code review of the decision paths — signal generation (TA/FA/composite/regime/gates), the approval queue, automated paths, the risk engine, paper execution, and walk-forward backtesting.
**Method:** Full read-through of the critical paths in `server/` + `nbx-core.js`/`nbx-app.js`, plus a full test run.
**Repository state at review time:** no repository files were changed; tests were re-run at that moment:

```
2157 passed, 2 warnings in 88.86s
```

Key point: the findings below are **logic/design issues**, not failing tests — the repo is green.
*(A final section records the fixes that were subsequently applied to this repository — full suite then: **2172 passed**.)*

---

## Executive summary

| # | Severity | Finding |
|---|----------|---------|
| 1 | Medium | No composite-score floor anywhere in the queue or auto-approval; the related reason code (`score-low`) is dead |
| 2 | Medium | The backtest exit model diverges from paper (post-TP1 stop, slippage, TP1 price), and paper is systematically more optimistic |
| 3 | Medium/Low | The backtest entry gate is single-position and `max_open` is effectively dead; live portfolio-level risk effects (cross-symbol heat) are not modeled |
| 4 | Low | `side` parsing is inconsistent across two endpoints (the broker fails closed, but messages/behavior are inconsistent) |
| 5 | Low | Kill-switch thresholds are hardcoded in two places; not configurable |
| 6 | Low | Only the last 400 events are persisted → after a restart on an event-heavy day, the daily-loss calculation can under-count |
| 7 | Known | The asymmetric `min()` FA depth adjustment — previously documented (cache key fixed, core issue still open) |
| 8 | Design | Book gates and the regime gate do not stop orders in the default install (shadow) — intentional, but should be a known fact |

---

## Finding 1 — No composite floor in the queue or auto-approval (Medium)

**Current flow:** the `LONG` direction comes purely from the raw TA score:

- `server/ta_engine.py:24` — `LONG_SCORE_MIN = 68.0`
- `server/ta_engine.py:69-71` — `direction_for`: `score >= 68 → LONG`

The composite score (`composite = 0.55·TA + 0.25·FA + 0.20·LIQ`, or the renormalized no-FA version — `server/main.py:918-927`) is used **only as a sort key**, never as a threshold:

- `server/queue_policy.py:114-115` — the queue's only quality check: `direction != "LONG"` → error. The score is checked only for finiteness at L122, with no floor.
- `server/main.py:5065` — the `auto` path: `direction == "LONG"` only.
- `server/main.py:5199-5208` — the `auto-approve` path: sorts by composite and takes the top 5; **no floor**.

**Evidence of unfinished intent:** in `server/signal_cycles.py:60-63` the reasons `score-low`, `fa-veto`, `liquidity-low`, `regime-block` are defined in the `signal-quality` group, but a search across all of `server/` and `scripts/` found **no producer** for any of them — only the definitions. The codes that actually reach the ledger are just `gates.CODES` (`server/gates.py:39-46`: halted/no-data/stale-data/no-book/spread-wide/book-thin/ok). So the signal-quality gate that appears to have been designed was never wired up.

**Worked example:** TA=68 (so `direction=LONG`), FA=40, liquidity=50 → composite ≈ 53.9. Such a row is both displayed in the queue and a candidate in `auto-approve` — while the UI itself colors it red/amber (`nbx-app.js:928`: `≥60 emerald / ≥45 amber / else red`) and the automatic symbol picker prefers `composite >= 60` but falls back to `ranked[0]` (`nbx-app.js:601`) — i.e. even the UI has no hard floor.

**Only current constraints:** vetoes (score cap at 67/45 + direction demotion — `server/main.py:881-905`) and the regime gate, which defaults to shadow (item 8). So under default operation, "quality" is managed only by fundamental vetoes and that TA threshold.

**Recommendation:** a composite floor (e.g. ≥60, the UI's color threshold) in `queue_policy.describe` and `auto_approve_tick`, plus real production of the `score-low` reason — **or** remove the dead codes from `_GROUPS` if the design decision is that quality is only ever governed through vetoes.

---

## Finding 2 — Backtest exit model diverges from paper (Medium)

Three divergences, all of which make paper **more optimistic** than the backtest:

**(a) The post-TP1 stop — and the misleading "trailing" comment**

- Backtest: `server/backtest.py:350` — `tr.stop = tr.entry` (exact breakeven, comment: "break-even after TP1")
- Paper: `server/paper_trading.py:1031` — `pos.stop = max(pos.stop, pos.entry_price * 1.002)` (locks +0.2% profit)

Neither is a **real trailing stop**: the comment at `server/paper_trading.py:1027` says "trailing stop post-tp1", but because `entry_price * 1.002` is constant, the stop only ratchets once to breakeven+0.2% and never moves up with price. So the remaining half of the position after TP1 gives back all profit between entry+0.2% and TP2 on a pullback. Additionally, backtest and paper disagree on this exact number (0% vs +0.2%).

**(b) TP1 exit price and cost**

- Backtest: `server/backtest.py:348` + `_close_part` at L278 — fills at the `tp1` price **with** slippage (`px * (1 - slippage)`).
- Paper: `server/paper_trading.py:1008` — `notional_tp1 = exit_qty * mid`, i.e. fills at **mid**, with **no slippage** and **no book walk**.

Since the TP1 trigger for a buy is `mid >= tp1` (`paper_trading.py:1002`), paper always sells at `mid ≥ tp1` — i.e. better than the backtest's `tp1·(1−slip)` — without ever checking order-book depth for selling 50% of the position. Paper's full-close path (`_close` at L924) does walk the book but has no slippage; slippage is only applied on the market-entry path of `_execution_quote` (L601).

**(c) Net effect:** paper exits are systematically better than the backtest's → any live-vs-backtest comparison (including for promotion) is biased.

**Recommendation:** one unified model: either paper's TP1 goes through book walk + slip (the same `_execution_price`), or the backtest fills TP1 without slip; the post-TP1 stop must be the same number in both; fix the "trailing" comment or implement real trailing.

---

## Finding 3 — Backtest entry gate, dead `max_open`, and missing portfolio effects (Medium/Low)

`server/backtest.py:381`:

```python
and not self.positions and len(self.positions) < self.max_open
```

The first clause (`not self.positions`) already guarantees `len == 0`; so the second clause is only meaningful when `max_open = 0` (trading fully off). With the default `max_concurrent = 5` (`backtest.py:211`), this parameter — which is also displayed in outputs and config (`backtest.py:167, 871`) — is effectively **dead code**.

The backtest's one-position-per-symbol behavior is consistent with live behavior (one position per market); the problem is two things:

1. The `max_concurrent` parameter gives a false appearance (looks effective, isn't).
2. Live **portfolio-level** risk effects are not modeled in the single-symbol backtest: the 6% heat cap across symbols, the 5-concurrent-position cap, and their interactions. `BASIS_CAVEAT` (`backtest.py:86-91`) only covers the TA-only basis, not this gap. (The daily/weekly halt and the 25% single-asset cap *are* modeled — `backtest.py:265-272, 394-396`.)

**Recommendation:** either remove `max_open` and explicitly state "at most one position per run", or fix the condition; and add the portfolio-effects gap to `BASIS_CAVEAT`.

---

## Finding 4 — Inconsistent `side` parsing (Low)

- `server/main.py:3742` (`risk_whatif`): anything not `buy`/`long` → `"sell"`. A typo like `"banana"` in the projection shows the sell side.
- `server/main.py:4425` (`_paper_order_impl`): `side = (body.get("side") or "buy").lower()` — no enum validation, straight to the broker.

**However, the real order path is fail-closed:** `_execution_plan_error` (`server/paper_trading.py:63`) turns any side outside `{buy, sell}` into `execution-plan-invalid` and `place_limit` rejects it (L739); `execution_preview` does the same at L644; the QUEUE path only accepts `buy` (`_queue_context`); the frontend validates at `nbx-core.js:711` and payloads hardcode `side:'buy'`.

**So the risk of an order opening on the wrong side: zero.** The remaining problems: (1) inconsistency between the two endpoints (whatif maps "long" to buy while the broker rejects it), (2) `place_limit`'s error message for an invalid side is always about R:R (L740) and is misleading.

**Recommendation:** an explicit `side ∈ {buy, sell}` enum in both endpoints, with the existing reason.

---

## Finding 5 — Kill-switch thresholds hardcoded and duplicated (Low)

- `server/risk_engine.py:401-405` — `triggers()`: `-3` / `-6` / `3` as literals.
- `server/risk_engine.py:325` — a separate check inside `evaluate()`: `self.daily_pnl <= -3.0`.
- `server/risk_engine.py:93-107` — `RiskConfig` has no fields for the loss thresholds; an operator cannot change a threshold without editing code (in two places!).
- By contrast the backtest makes these configurable: `server/backtest.py:174-176, 226-228`.

**Recommendation:** move the thresholds into `RiskConfig`/ENV and remove the `-3.0` duplication between `evaluate` and `triggers`.

---

## Finding 6 — Persisting only the last 400 events (Low)

- `server/paper_trading.py:411` — on save only `self.orders[-400:]` is written; load returns the same (L313).
- `refresh_risk_triggers` (`paper_trading.py:253-271`) sums daily/weekly loss from exactly these events — and **reject** events occupy the same 400 slots.

**Risk:** on an event-heavy day, after a restart older `tp1/partial/close` events may fall outside the window → daily loss **under-counted** → the kill switch (`daily-loss-halt`) can be missed. The code itself is honest: the output includes `complete_account_history: False` and `basis: "retained-realized-exit-events"` (L276-279) — i.e. this is a **known limitation**, but it matters for a safety switch.

**Recommendation:** independent day/week window counters (realized kinds only, independent of the 400 cap), or raise the cap and monitor list size.

---

## Finding 7 — Asymmetric FA depth adjustment (known, previously documented)

`server/fa_engine.py:569`:

```python
score = min(score, score + (nobil_depth_score - 50) * 0.2)
```

Depth above 50 can never raise the score (`min` always picks the unboosted version) and only depth below 50 is penalized. This was documented in `docs/reviews/2026-11-02-external-audit-report.en.md` (sections F4/F5, lines 306-317 and 347-349) with a suggested fix:

- The **cache key** issue from that report has been fixed — the current key includes depth: `fa_engine.py:375` (`d{int(nobil_depth_score)}`).
- The **`min()` asymmetry** issue remains open.
- In the actual scan it is usually **inert**, because `nobil_depth_score = liquidity_score` is passed (`main.py:1550`) and `liquidity_score = 50 + 4·log₁₀(vol+1) ≥ 50` for non-negative volume — so the penalty is normally zero.

**Recommendation:** the same decision as the previous report — either an explicitly penalty-only adjustment with the right name, or a symmetric factor, or removal in favor of real order-book spread/impact.

---

## Finding 8 — Gates and regime do not stop orders in the default install (Design)

This is **not a bug** (ADR-0022 and ADR-0050 are deliberately shadow-first), but it matters for understanding the default protection level:

- **Book gates:** `gates.evaluate` runs only in `server/main.py:5777` for display/ledger; the depth label carries `applied: False` (L5783, `depth_warn` is only a yellow color in the UI). `NBX_GATES=0` turns the whole ledger off.
- **Regime gate:** `NBX_REGIME_GATE` defaults to `shadow` (`server/regime.py:63`); in shadow mode only the `would_block` flag is recorded and `direction`/`composite` are not changed — demotion only happens in `enforce` (`regime.py:189`) and for `risk-off`/`fx-shock` states (`regime.py:52`). So with a default install, **a broad bear market does not block new LONGs** (unless a veto fires or TA itself drops below 68).

**Recommendation:** if you expect active protection, explicitly set `NBX_REGIME_GATE=enforce` and `NBX_GATES=1`; otherwise know that the default protection level is only: fundamental vetoes + the TA threshold + the risk engine (halt/heat/caps) + queue clock/drift.

---

## Checked and **not a problem** (for transparency)

1. **ATR proxy in `risk_whatif`** (`main.py:3795` — `abs(entry−stop)/RISK_K`): since `evaluate` only uses ATR through `stop_dist = risk_k_multiplier · atr` (`risk_engine.py:305`), this value makes `stop_dist` exactly equal to the caller's stop distance — sizing is fully correct. Never a bug.
2. **Cooldown burn in `auto`** (`main.py:5094-5095` — `_AUTO_LAST` set before the `plan.blocked` check): **intentional and documented** — docstring at `main.py:4975-4977`: "After any attempt (placed or refused)…". (Small note: `auto-approve` burns after the blocked check instead — L5258-5262 — so the two paths have different semantics; both defensible, but worth knowing.)
3. **Queue contract vs broker:** two-candle expiry + drift (1.5% or 0.5 ATR — `main.py:3585-86`) + `signal_key` digest + `queue-signal-stale` rejection at submit — all correctly implemented.
4. **Shared execution chain, fail-closed:** all three paths — `auto` (L5094), `auto-approve` (L5258) and QUEUE (L3690) — go through `risk.evaluate(preview=True)` and then `broker.place_limit`; `place_limit` gate order: halted → concurrent-cap → no-cash → `_execution_quote` (book walk + slip + precision + TP2 geometry gate) → FX → 25% single-asset cap → shared preflight → `approval_guard` + `client_order_id`.
5. **Signal freshness on the automatic path:** `_auto_signal_refusal` (`main.py:4993-5014`) checks both scan age (`SIGNALS_TTL_S=90`, L743) and the candle separately — with scanning off it refuses rather than trading stale data (fail-closed).
6. **Single-source fees:** `FEE_PCT=0.002` on both sides from `server/fees.py`; `SLIP_BPS=6` in both files (`paper_trading.py:53`, `backtest.py:48`); a single-source test parses the JS code; a zero-fee run does not pass the promotion gate.
7. **Live path:** owner-only + `LIVE_CONFIRMATION` + Ed25519 signing; no keys in the repo.
8. **Walk-forward backtest:** grid only on train, signals causal (equality of `ta_score_series` with `ta_score` tested), ADR-0009 gate, `_objective` only on train.
9. **Paper exit model:** conservative ordering (stop beats TP2 on the same tick), 48h time-stop only when `|diff| < 1` (`paper_trading.py:1045`).
10. **Tests:** 2157 passed — the repo is healthy; the findings above are design/logic issues.

---

## Previously documented known issues (not re-litigated)

- **`nobi-desk-queue-review.md`** (Persian, 2026-11-02): the queue shows "signal candidates", not "executable orders"; the plan is built on `lastClose` while the broker gates on the executable order-book price; an approve may be immediately rejected with `execution-rr-too-low`; the UI prints R:TP1 while the broker's gate is TP2 R:R.
- **`docs/reviews/2026-11-02-external-audit-report.en.md`**: the FA depth asymmetry (finding 7 above).

---

## Prioritized recommendations

1. **Composite floor** in the queue and auto-approve (e.g. ≥60) + real production of `score-low` — or remove the dead codes from `_GROUPS` with the decision recorded. (Finding 1)
2. **Unify the backtest/paper exit model:** one model for TP1 (book walk and slip on both sides), one number for the post-TP1 stop, and fix the "trailing" comment or implement real trailing. (Finding 2)
3. **Make `max_open` honest** in the backtest and add the portfolio-effects gap to `BASIS_CAVEAT`. (Finding 3)
4. **Explicit `side` enum** in `risk_whatif` and `_paper_order_impl` with the right message. (Finding 4)
5. **Make the halt thresholds configurable** and remove the `-3.0` duplication. (Finding 5)
6. **Independent daily/weekly windows** not tied to the 400-event cap. (Finding 6)
7. **Decide on FA depth**: explicit penalty-only, symmetric, or removal. (Finding 7)
8. If you want active protection: set `NBX_REGIME_GATE=enforce` and `NBX_GATES=1` explicitly. (Finding 8)

---

## Fixes applied (2026-12-24)

All eight recommendations above were implemented in this repository. Full test suite: **2172 green** (2157 before the changes; 15 new tests added) + `ruff check` green on every changed file.

| # | Fix | File(s) |
|---|-----|---------|
| 1 | **Composite floor**: constant `MIN_COMPOSITE` (default 60, env `NBX_MIN_COMPOSITE`) with safe parsing; `queue_policy.describe` returns the new error `queue-signal-score-low`; a new `_composite_admissible` helper is enforced in `auto_tick` and filtered in `auto_approve_tick` (fail-closed: missing/junk values are rejected). Real reason production in `signal_cycles.complete` straight from the snapshot: `score-low` (below the floor), `fa-veto` (`veto_cap` present), `regime-block` (`regime_gate.would_block`); `liquidity-low` removed from `_GROUPS` (no threshold exists anywhere and book liquidity is in fact judged by the market gates `book-thin`/`spread` — decision recorded in a comment). The UI already colors ≥60 and displays `plan.ok===false` rows with the same error code — no JS change was needed. | `queue_policy.py`, `main.py`, `signal_cycles.py` |
| 2 | **Exit model alignment**: (a) paper's TP1 now goes through `_execution_price` (book walk), not `mid` — with the same one-attempt contract as `_close`: empty book = no fill and the ratchet is not armed (retried on the next scan); thin book = sells what it can, releases only that fraction of cost basis, and records `requested_exit_qty` on the event. (b) Backtest post-TP1 stop: `entry * (1 + fee_pct)` = the live `entry * 1.002` (the "trailing" comment was wrong — it is a fixed breakeven+fee ratchet, not price trailing; comment fixed and paper made explicit with `(1 ± FEE_PCT)`). (c) `BASIS_CAVEAT` now carries the portfolio-gap sentence. Test `test_post_tp1_stop...` updated to 100.2. | `paper_trading.py`, `backtest.py`, `tests/test_core.py` |
| 3 | **Honest backtest entry gate**: the dead `len(self.positions) < self.max_open` clause removed; `self.max_open` replaced with a comment explaining why (single-symbol runner = one position per market); `max_concurrent` remains only as provenance in `effective_config` (phase7 test untouched). | `backtest.py` |
| 4 | **Explicit `side` enum**: `risk_whatif` accepts only `buy/long/sell/short` and otherwise returns `invalid side ...` (previously any unknown input became a silently projected *sell*); `_paper_order_impl` rejects the side before any sizing (previously it reached `_execution_price`, which treats anything non-buy as a sell and walks the wrong side of the book). The QUEUE path was already closed via `queue-mode-or-side-changed`. | `main.py` |
| 5 | **Configurable kill-switch thresholds**: `RiskConfig` fields `daily_loss_pct=3.0`, `weekly_loss_pct=6.0`, `consecutive_sl=3`; all three read from cfg in `triggers()` and in `evaluate()`'s direct latch (the `-3.0` duplication removed); env vars `NBX_DAILY_LOSS_PCT` / `NBX_WEEKLY_LOSS_PCT` / `NBX_CONSECUTIVE_SL` parsed safely in `risk_config_from_env` (bad input = default + warning). The defaults reproduce the previous behavior digit for digit. | `risk_engine.py`, `main.py`, both `.env.example` |
| 6 | **Realized-event retention**: `save()` uses `_retained_orders()` instead of `orders[-400:]` — the last 400 events **plus** any `tp1/partial/close` event inside an 8-day window (shared `REALIZED_KINDS` constant, also used by `refresh_risk_triggers`) — so the daily/weekly windows no longer under-count after a restart. | `paper_trading.py` |
| 7 | **Explicit penalty-only FA depth**: `min(score, score+(depth-50)*0.2)` rewritten as `score += min(0.0, (depth-50)*0.2)` (numerically identical) + a decision comment (the scan path is always ≥50 so it is effectively inert there; a symmetric bonus remains an open product decision not slipped in behind this refactor) + a `depth_adjustment: "penalty-only"` key in `score_basis`. | `fa_engine.py` |
| 8 | **Explicit shadow-mode documentation**: both `.env.example` files now state that `NBX_REGIME_GATE=shadow` is deliberate (ADR-0050) and that `=enforce` requires journal evidence; and `NBX_GATES=1` (default, ADR-0022: reporting, non-blocking) is documented. No code defaults changed. | `server/.env.example`, `deploy/nobi.env.example` |

**New tests:** `test_composite_below_the_admission_floor_is_refused` (queue); `test_signal_quality_reasons_are_written_from_the_snapshot` (signal_cycles); `test_whatif_refuses_an_unknown_side...` and `test_an_unknown_side_is_refused_before_any_sizing` (side); `test_a_signal_below_the_composite_floor_is_never_a_candidate` and `test_auto_refuses_a_signal_below_the_composite_floor` (auto); `test_risk_thresholds.py` (5 tests: defaults, boundaries, direct latch, env, bad input); `test_order_retention.py` (2 tests: survival inside the tail and removal outside the window); `test_depth_adjustment_is_penalty_only_and_says_so` (FA).

**Deliberately not changed:** regime/gates defaults remain shadow/reporting (ADR-0022/0050 — documented only); `liquidity-low` was removed rather than inventing a threshold for it; no separate slip was added to paper exits (the book walk itself pays the spread cost; the backtest stays conservative); real price-trailing was not implemented (comment fixed, behavior remains the fixed ratchet).
