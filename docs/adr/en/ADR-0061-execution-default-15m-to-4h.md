# ADR-0061: Execution default moves from 15m to 4h; composite weights remain timeframe-blind pending evidence

[فارسی](../fa/ADR-0061-پیش‌فرض-اجرا-۴h.md) · **English**

- **Status:** Accepted 2026-12-30 — the production env change was executed the same day under operator approval; this ADR is documentation-only and changes no shipped defaults. The 4h proof window runs to 2026-01-06.
- **Date:** 2026-12-30
- **Decision owner:** the operator (approvals on 2026-12-30, after a read-only repricing)
- **Related:** ADR-0007 (composite = TA + FA + liquidity), ADR-0020 / ADR-0021 (per-timeframe thresholds: measured, never applied without out-of-sample evidence), ADR-0051 (shadow arms), ADR-0052 (fees in R, frozen holdout), ADR-0060 (paper auto-approval; untouched and still off)
- **Evidence/implementation:** `server/ta_engine.py` (`COMPONENT_WEIGHTS`, `RANGE_GATE`), `server/fa_engine.py` (`WEIGHTS`, market-cap buckets), `server/main.py` (`TA_W`/`FA_W`/`LIQ_W`), `server/journal.py` (`features.components`); live-journal analyses 2026-12-30 (repricing, overhead probes, `rank.py`, `decomp.py`, `parts.py`, `confound.py`) and the operator's findings summary of the same day

---

## Decision

1. **The production execution default timeframe moves from 15m to 4h** (env change + restart, operator-approved and executed 2026-12-30). 15m execution is stopped. Journal and shadow measurement continue on every timeframe; only execution moves.
2. **Scoring is frozen.** The composite weights (`TA_W 0.55 · FA_W 0.25 · LIQ_W 0.20`) stay identical in every timeframe. What is recorded here is a finding, not a fix:
   - `ta_score`'s within-symbol (timing) rank IC is negative at 15m (**−0.116**, 12,982 rows / 67 symbols) and stays **−0.109** when volatility is held fixed — so it is not a fixed-horizon artifact (timeouts actually *fall* as the score rises).
   - `fa_score`'s within-symbol IC is ≈ 0 in all three timeframes (+0.079 / −0.035 / −0.013), as expected from the code: its core inputs (market-cap buckets, `mcap/fdv`) are per-symbol constants. `fa` selects *which symbol*, never *when*.
   - The inputs fight each other: Spearman(`ta`, `fa`) = **−0.40** (15m), −0.63 (1h), −0.61 (4h), yet the composite adds them with positive weights. All four `ta` components are within-symbol negative at 15m, and `trend` (40% of the weight) is saturated — 60% of rows sit at exactly 100.
   - Recomputed scores from the stored components match the stored `ta_score` to 0.0 — the journal is faithful; the formula philosophy ("reward recent extension") is the problem.
3. **Reweighting and sign-flipping are rejected.** Out-of-sample rank tests at 15m left every ordering negative after the measured round trip (best case, `fa` only: top decile −0.007R gross, −0.687R after 0.68R cost), and the ordering that ranked best at 15m (`ta − fa`) ranked worst at 1h. Weights fitted per timeframe do not transfer; inverting `ta_score` on historical data is curve-fitting, not evidence.
4. **4h carries a proof rule registered before its data arrives** (window to 2026-01-06). Deployment beyond observation requires all three:
   - `real(4h) ≥ +0.15R` at `n ≥ 300` with a fresh overhead measurement;
   - top-decile minus bottom-decile separation `≥ +0.30R` with ≥ 30 trades per decile (rule out a good-period average masquerading as a filter);
   - within-symbol composite IC on 4h `≥ −0.05` (timing must not be materially negative).

   Until all three hold, 4h is an observation default: no size increase, the size flag stays off, and queue auto-approval stays off.

## Rationale

Every cost component is divided by the stop distance: `fee_r = fee% / d_pct`, `d_pct = K × ATR%` — a tight stop explodes the cost in R. The journal's `r_net` deducts fees only; spread and impact (50–70% of the true round trip) are absent from it. Repricing the live journal (K=3, H2) with measured overhead gave `real` = **−0.812R at 15m** (win rate 28%, n=13,473), **−0.057R at 1h** (n=318), **+0.218R at 4h** (n=99 — 95% CI ≈ ±0.24, so not yet proof of anything). Measured round-trip overhead (median): 0.68R / 0.41R / 0.28R.

15m therefore fails twice, independently: the cost alone exceeds any gross edge the ranking can produce, and the timing score is anti-predictive within the symbol itself. Stopping 15m execution does not depend on how the open 4h question resolves.

The pooled composite IC flips sign across timeframes (−0.06 at 15m vs +0.27 at 4h, n=115), but splitting it shows the pooled number mixes two different jobs: between-symbol selection (mostly `fa`, a constant) and timing (`ta`). The between-symbol column is not comparable across timeframes — the symbol sets and windows differ (67 symbols / 59 days vs 11 symbols / 2 days) — while the within-symbol column is, and it is negative in all three (the 1h and 4h samples are small and concentrated in two days, so they are directional only).

## Scope

Documentation only: this ADR (EN + FA), its index rows, and a CHANGELOG "Unreleased" note. The production env change of 2026-12-30 was executed under separate operator approval and is recorded here; no repository default changes with this entry. Untouched: product code, `RISK_K` default (2.0), the fee schedule (deliberate operator policy, not a bug), the size flag (off), queue auto-approval (off, ADR-0060), and thresholds — ADR-0020/0021 status is unchanged: measured, not applied.

## Consequences

- 15m stops executing but keeps journaling, so today's timing verdict stays falsifiable as fresh rows arrive.
- 4h accumulates roughly 50 rows/day; the proof decision lands on 2026-01-06 under the three-clause rule above. If clause (a) holds but (c) fails, the honest reading is "a good universe in a good window", and the rebuild branch applies.
- If the proof fails, timing must be rebuilt as a separate shadow arm in the ADR-0051 pattern, under its own ADR and approval. This ADR authorises neither reweighting the composite nor inverting `ta_score` on historical data.
- Until any rebuild, operators should read the live composite knowing its flaw: a timing score and a per-symbol constant, blended at fixed weights in every timeframe, with the timing part measured negative at 15m and unproven elsewhere.
- Reproduction (read-only, against the live journal): repricing script, `rank.py`, `decomp.py`, `parts.py`, `confound.py`; numbers summarised in the operator's findings document of 2026-12-30.
