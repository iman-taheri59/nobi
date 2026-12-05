# Phase 2 draft: evidence and audit notes

The implementation is on this branch; `implementation-v7.fa.md` and
`independent-review-v7.fa.md` describe the latest local implementation and
independent review. `reproduce-v7.py` uses synthetic SQLite fixtures only and
intentionally checks the unresolved review findings as well as positive controls.
The label collision is now a positive regression control; the original
`reproduction-v7.log` records the historical failure, not the current result.
Run it from the repository root with `python3 docs/analysis/phase2-review/reproduce-v7.py`.

The CoinGecko file is **an unverified audit proposal, not a registry update**.
Prior reports under `history/` are historical snapshots, not current operational
instructions or claims about the current branch, CI, production, or deployment.
Some reference local paths and superseded patch artifacts not stored here.
The corrected phase-2 base is `12a402a5b07714f8deda8d9a7a0f68bd8d31a45e`.
