# ADR-0059: Fear & Greed threshold and severe-veto policy

[فارسی](../fa/ADR-0059-آستانهٔ-شدید-ترس-و-طمع.md) · **English**

- **Status:** Superseded by the 2026-12-24 suspension; F&G is informational-only on the working branch (not deployed)
- **Original date:** 2026-11-29
- **Decision owner:** the operator; the 2026-12-24 scope decision retains informational-only behavior
- **Related:** ADR-0006 (FA engine), ADR-0050 (the `NBX_RISK_K` pattern), ADR-0022 (shadow layer)
- **Implementation/evidence:** `server/fa_engine.py`, `docs/analysis/fng-filter-temporary-suspension.md`, `server/tests/test_fa_provenance.py`, `server/tests/test_fng_disabled_regression.py`, `server/tests/test_fng_informational_unit.py`

---

## Current decision — 2026-12-24

The 2026-11-29 configurable `extreme-fear` severe-veto policy is **suspended**. The current engine does not generate an `extreme-fear` veto from Fear & Greed, and the F&G sentiment value is excluded from the FA composite score.

- F&G is available as informational evidence only; `fear_greed_decision_use` is `informational-only`.
- `NBX_FNG_SEVERE_MAX` and `evidence.providers.fear_greed.severe_max` remain for diagnostic and compatibility purposes. They do not activate a veto.
- Other vetoes and gates, including thin-TVL, are unchanged.
- Historical records and historical `extreme-fear` flags are not rewritten. New results must not be confused with cached historical decisions.
- Re-enabling the severe veto requires a new owner decision, holdout/backtest evidence, and an ADR amendment; it is not implied by this document.

## Historical decision — 2026-11-29

The original ADR proposed moving the severe-veto threshold to `NBX_FNG_SEVERE_MAX` (integer 0–100, default 15), while preserving the severe cap (45) and forced EXIT. That proposal described the older active-veto policy and is superseded by the suspension above.

## Verification

The F&G regression tests assert that low, high, missing, and stale F&G values do not create an `extreme-fear` veto or change the FA score/veto inputs. The threshold parser and diagnostic `severe_max` reporting remain covered. No deployment, order, or exchange-side claim is made by this ADR.
