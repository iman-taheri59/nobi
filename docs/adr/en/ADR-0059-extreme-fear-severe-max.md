# ADR-0059: Configurable "extreme fear" severe-veto threshold (`NBX_FNG_SEVERE_MAX`)

[فارسی](../fa/ADR-0059-آستانهٔ-شدید-ترس-و-طمع.md) · **English**

- **Status:** Accepted and implemented on the working branch; not released or deployed
- **Date:** 2026-11-29
- **Decision owner:** the operator; option "ج" after weighing three options (A: keep fail-closed; B: demote to a normal veto)
- **Related:** ADR-0006 (FA engine), ADR-0050 (the `NBX_RISK_K` pattern), ADR-0022 (shadow layer)
- **Implementation/evidence:** `server/fa_engine.py` (`parse_fng_severe_max`, `FNG_SEVERE_MAX`, cache key `f{N}`, `severe_max` in evidence), `server/tests/test_fa_provenance.py`

---

## Decision

The threshold at which the `extreme-fear` severe veto fires moves from a code constant to an operator setting:

- `NBX_FNG_SEVERE_MAX` — integer 0–100, default **15** (the historical value). **Default behaviour changes not at all.**
- Severe semantics untouched: the `VETO_CAP_SEVERE` cap (45) and the forced EXIT. The setting only chooses how low Fear & Greed must print for the market to count as broken; it does **not** demote the veto to a normal one (67 cap). That demotion is a different question for this market window, with different evidence requirements.
- Evidence always reports the effective threshold (`evidence.providers.fear_greed.severe_max`), even when F&G is unavailable — the journal can see which policy produced each veto.
- The FA cache key carries the threshold; changing the setting never returns a result cached under the previous policy.
- Invalid value: a warning in the log and a fall back to 15 (the `NBX_RISK_K`/`NBX_RR_LEVELS` rule). `parse_fng_severe_max()` is pure and tested separately.
- Stale data (`stale-cache`) still vetoes — deliberately unchanged. During a real index outage, a silently-missing severe veto is more dangerous than being strict about a known-stale but valid reading.

## Rationale

The Fear & Greed index has been ≤15 since 2026-11-16 and every shown signal is EXIT (production snapshot 2026-11-29 via Status: of 3,746 rows in the last 24h only 4 were LONG, all timeouts). The evidence at hand does not support profitable LONGs in this window (24h means are negative across all shadow arms), so today's veto is not lying; the problem was that the policy was **invisible and unmeasurable**: evidence did not show the threshold, and there was no way to ask "what if it were 10?". This ADR makes that possible — without guessing, without a hidden behaviour change.

## Scope

Only the threshold source, evidence reporting and the cache key. The severe cap, the demotion logic, TA, the universe, the regime gate and the order path are explicitly out of scope. **This ADR grants no licence to change the default or to set the variable on the box** — that is a separate operational decision, backed by holdout evidence.

## Consequences

- Releasing/deploying this version does not, by itself, bring any panel back.
- The next Status run sees the default threshold in the evidence of new rows; a real before/after comparison only means something if the variable is explicitly set.
