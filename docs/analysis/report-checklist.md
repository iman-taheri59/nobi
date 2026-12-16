# Analysis report checklist

- [ ] Record contracts, select contract-specific sections and denominators, and exclude unknown-scale IRT; a mixed-contract aggregate is exploratory, not qualified contract evidence.
- [ ] Reject intervals with conflicting observed signal-log contract labels and report counts. Observed labels do not prove there was no unrecorded transition; signal labels do not prove outcome candle provenance.
- [ ] For every arm and k, report selected LONGs, present/missing outcome records and live-LONG vs shadow-only composition. Never infer live outcome k or compare different cohorts as matched.
- [ ] Use same-outcome paired gross/net and n for fee comparisons; missing values stay missing.

The C_gate audit is live/non-void and independent of price filtering. Shadow membership is computed from the selected live/non-void positive-entry rows **before** the IRT price filter; >=37 recorded symbols defines a full cycle, not independent universe proof. Pump depth quantiles are independently loaded and can include future/out-of-window observations; optional paper slippage is separately sourced. Compare windows and denominators. Gross close-to-close returns and fee-adjusted outcome R are distinct metrics.
