# nobitrader changes

[فارسی](CHANGELOG.md) · **English**

## Unreleased

- **Decision record (no code or shipped-default change):** ADR-0061 records that the
  live server's execution-default timeframe moved from 15m to 4h on 2026-12-30 under
  operator approval: repricing the live journal put 15m `real` at −0.81R (28% win
  rate) against a measured 0.68R round trip — more than any gross edge the ranking
  can produce. The same ADR records the structural finding: the `composite` weights
  (TA 0.55 · FA 0.25 · LIQ 0.20) remain timeframe-blind pending out-of-sample evidence,
  because `ta`'s within-symbol timing IC measured negative at 15m (−0.11, even with
  volatility held fixed) and `fa` is inherently a per-symbol constant; reweighting and
  sign-flipping on historical data are explicitly rejected. The 4h proof is deferred
  to a window ending 2026-01-06 under the ADR's three-clause rule (clause 3:
  within-symbol composite IC on 4h ≥ −0.05). The size flag and queue auto-approval
  remain off; the fee schedule is untouched.

- **Volatility admission floor (`NBX_MIN_ATR_PCT`, default off):** a quiet market
  cannot carry its round-trip cost. Live bucketing over the shipped journal put the
  USDT arm at net **+0.20R** (n=942) and the IRT arm at **+0.09R** (n=2375) for
  signals with ATR ≥ 1.5%, against net **−0.47R to −1.35R** for ATR < 0.5%. The new
  floor applies that cut at every admission path — queue `describe`, `auto_tick`,
  and the auto-approve candidate filter — as a separate `atr-low` reason, so a
  rejected row records exactly why. The floor is **0.0 by default (off)**; a value
  is a per-installation trading decision, and a non-parsable/non-finite ATR% fails
  closed (it is an unknown, never a pass). The same threshold is the documented
  starting point for the 1h/4h + minimum-ATR% evaluation axis.

- **Auto-approve places a limit at the plan entry, not a market walk:** the
  auto-approve order body now carries `limit_price = plan.entry` and the paper
  broker accepts that server-generated field. A caller-supplied `price`/`qty` is
  still refused as a replay vector (the queue context owns sizing); the server
  field is not, because the plan's `signal_key` binds it to the current signal.
  Non-fill risk is the accepted trade, to be audited as no-cross / partial fill.
  Used with `NBX_EXEC_SIZE_TO_RR=1` so one risk unit sizes one order.

- **Clean-start ledger epoch:** `PaperBroker.start_ledger_epoch()` re-bases
  `start_equity` to the real balance, zeroes the peak/drawdown, and records a
  `ledger-reset` order event carrying the old start and a reason. `ledger_epoch`
  is persisted and survives restart, so a ledger whose `cash` and `start_equity`
  had drifted apart (the live book carried a −16,920.65 unexplained gap) can be
  re-based at real equity with the history kept as context instead of being
  silently erased. `scripts/paper_state_summary.py` reports the epoch.

## 3.3.5

This release **includes 3.3.4, which was never deployed on its own** — the
entries below cover both batches. Based on live measurement on 29 December 2026
over one 19-minute armed window (95 candidate evaluations, 8 refusals, 0 orders).

- **Every refusal now has its own name:** the four geometry faults shared one
  `execution-plan-invalid` sentence, so the log could not tell "the stop is on
  the wrong side of the fill" from "the price walked through TP1 before we paid
  for it". `execution-stop-behind-fill`, `execution-fill-past-tp1` and
  `execution-targets-inverted` are now separate, and `execution-plan-invalid` is
  kept for unusable numbers (zero/negative/NaN) only. The distinction matters
  because the second case is **drift**, not a malformed plan: in the live data
  all six plans were exactly 2.0R and the fill landed 0.56–1.88R past the plan
  entry. The JavaScript implementation (`nbx-core.js`) and the Python/JS parity
  test were updated in the same commit.
- **One refusal, one row:** blocked rows in `audit_log` are now written once per
  `(symbol, timeframe, code, candle)`. Before, a single stale candidate wrote a
  row every 60 seconds — 82 `queue-signal-expired` rows across 82 minutes, and
  8 real decisions that had become 119 rows. The count of ticks that agreed is
  not lost: it travels as `suppressed_repeats` on the next row that is written.
  `NBX_REFUSAL_AUDIT_REPEAT_S` (default 1800) sets the ceiling.
- **Size to the book, or an explicit refusal (off by default):** when the
  risk-sized quantity is deeper than the book, the order used to pay for the walk
  and then die at the TP2 floor. With `NBX_EXEC_SIZE_TO_RR=1` the quantity is
  reduced to the largest one that still clears `MIN_RR` on TP2, and when that
  quantity is below `NBX_EXEC_MIN_NOTIONAL_USD` (default 100 USD) the order is
  refused as `execution-depth-too-thin` with the numbers attached (`max_qty`,
  `max_notional`, `min_notional`). It is off by default because shrinking a
  position is a trading decision, not a bug fix.
- Limit orders are never resized (their price is already capped) and the queue
  preview reports the same reduction, so it cannot promise a size the broker
  will take back.

## 3.3.4

- **The update now keeps the units beside the service in step too:** on 29
  December 2026 release 3.3.3 added `--paper` to
  `deploy/nobi-state-backup.service`. The deploy log said `unit unchanged` and the
  box kept running the previous `ExecStart`, because step 7 of `update_arvan.sh`
  only ever compared `$SERVICE.service`. The same silent drift applies to the
  archive watchdog and every other timer in `deploy/`: the unit lives in `/etc`,
  not in the tree, so `git pull` never sees it. Every `*.service`/`*.timer` in
  `deploy/` that **is installed on this host** is now compared, its diff is shown
  before the decision, and it is replaced only with `--accept-unit-change` — the
  same gate the service unit has always had. A unit this host never installed is
  never created: enabling a timer is a decision, not a side effect of an update.
- Four behavioural tests on the existing `full_install` harness (a change is
  reported and not installed without the flag, installed with it and followed by
  `daemon-reload`, an uninstalled unit is never created, and an identical unit
  says `unchanged`).

## 3.3.3

Five fixes from the 29 December 2026 review of live data. All five share one
shape: something called a "backup" or a "history" was really a window of the last
few hours.

- **The paper account is in the archive now (format 3):** `state_backup.py`
  archived three SQLite databases and not `paper_state.json` — the file holding
  the equity, the open legs, the trade ledger and the kill-switch latch. The only
  copy of the account's history therefore lived on the machine being backed up,
  while `backup.state` in `/api/health` reported `ok` and `verified: true` the
  whole time, because nothing it checked was the account. `--paper` is now in the
  unit, the manifest records a `kind` per file, `verify` parses the JSON (instead
  of running `integrity_check` on it), and `restore` puts it back with the three
  databases. A missing file does not fail the run, but it is written down:
  `paper_state: {present: false}` in `backup-state.json` and in `/api/health`.
- **The trade ledger is no longer deleted by a flood of refusals:** retention was
  "the last 400 events + realized exits inside 8 days", and `record_refusal` calls
  `save()` on *every* refusal — 4,652 to 6,515 a day between 23 and 27 December.
  One busy day filled the whole 400-event tail with `reject`, so the next `save()`
  dropped every closed trade older than eight days. On the live file of 29
  December `cash` was down 20,684 USD and the surviving events explained 3,817 of
  it (14 surviving closes out of the ~81 that move of that size needs). Three
  separate budgets now: `tp1/partial/close` with **no age limit**, 500
  `submit/fill` events (the ones that move cash) and 300 `reject`.
- **Every event records the dollars it moved:** `fill`, `close` and `tp1` now
  carry `size_usd`, `quote_rate` and `fee_usd`. `fee` and `qty` are in the pair's
  quote currency, so reconciling `cash` against the ledger needed the FX rate of a
  past moment, which nothing stored.
- **One equity point a minute, not one every eight seconds:**
  `_mark_equity_minute` appended a point on every position tick (8 s) and `save()`
  kept 500 of them — about 67 minutes of history, which is why a 20.7 % drawdown
  read as "−0.06 %" off the curve. The mark still happens on every tick; the curve
  now appends at most one point per 60 s, capped at 2,000 points (~33 h).
- **`paper_state_summary.py` reads the peak from the file:** not from the curve.
  On the real file the script printed `drawdown -0.06%` for an account 20.7 % down.
  The stored `peak_equity` and `max_drawdown_pct` are now authoritative, the curve
  is a fallback for older files, and the source of the number is printed.

## 3.3.2

- **The archive watchdog's memory: 195 MB to 20 MB (WP-2.9):** the watchdog timer
  runs 96 times a day and almost never has anything to say, but it imported `notify`
  and `errorlog` at module level and peaked at 195 MB on the box. The check itself
  is 10 MB; importing those two modules cost another 112 MB. Both are now imported
  inside `_send` and `_capture`, at the moment of an alert: **a healthy run is
  20 MB**, an alerting run 109 MB, which is the only run that needs it
- **Archive watchdog (WP-2.8):** the archive timer wrote nothing between 25 November
  and 27 December 2026 and nothing said so — it was found with `du`, after ~9,600
  unrecoverable runs. `systemctl is-enabled` reported "enabled" the whole time.
  `server/archive_watch.py` now asks the filesystem how old the newest file is;
  `/api/health` publishes it as an `archive` block in the `backup_state` vocabulary
  (`ok`/`stale`/`empty`/`missing`/`unreadable`, and never a 500); and
  `scripts/archive_watchdog.py` runs every 15 minutes, alerts at 30 minutes of
  staleness, at most once an hour, sends a recovery message, and exits non-zero so
  `systemctl status` agrees with the message
- **The missing `scan_candidates.signal_id` index (WP-2.6):** pruning was effectively
  unrunnable. `scan_candidates.signal_id` is a foreign key with `ON DELETE SET NULL`
  and **no index**, so with `foreign_keys=ON` every deleted `signal_log` row triggered
  a full scan of the candidate table — twice (once to find children, once to apply the
  `SET NULL`). Measured on the live box (2026-12-28): 5,882 rows in eleven minutes,
  456 GB read through the page cache and 99.7% of a core, while the delete's own plan
  was `SEARCH signal_log USING INDEX ix_signal_ts`. On a synthetic journal with 40,000
  rows and 100,000 candidates: **438 s without the index, 0.36 s with it**. The index
  now lives in `signal_cycles.SCHEMA`. Deletes also use keyset pagination
  (`AND s.id > ?`) instead of restarting from the top of the table every batch, and
  progress is logged to stderr every 15 s so a long run stops looking hung.
- **A locked journal now retries instead of losing a bar (WP-2.7):** on 2026-12-28 a
  maintenance run kept each batch transaction open for ~2 minutes (a missing
  foreign-key index, fixed in #155). The app waited 10 s, gave up, and logged only a
  warning — `13:00:30 scheduled scan failed: database is locked` — and the 15m bar at
  13:00 never reached the journal. Three changes: (1) `journal.connect` waits 30 s
  instead of 10, (2) `retry_locked` retries three times with 0.5/1/2 s backoff, only
  for lock errors, around `journal_scan`, `journal_resolve`, `signal_drift.run_due`
  and `_scan_loop_tick` — anything else propagates immediately and `CancelledError`
  is never delayed, (3) the maintenance unit's `--batch` drops from 2000 to 500, so
  the ceiling on how long one statement can block the writer is four times shorter
- **Two-tier prune: dead rows and never-scored rows (WP-2.5):** the old policy only
  knew age and "has an outcome", so it kept two populations forever: (1) 110,552 rows
  the system itself froze with a `void_reason` (`mark_orphaned`/`mark_void`) and
  (2) 192,594 `EXIT` + 13,100 `NEUTRAL` rows that `resolve_symbol` never scores
  (87.8% of the table, ~200 MB). `--void-days` (default 7) and `--not-scored-days`
  (default 30) are new; neither deletes a row that carries an outcome, and both
  thresholds are protected by `MIN_AGE_DAYS=7`. The execution order is deliberate so
  no row is counted twice, and `deleted_pct` counts all three classes for the
  `VACUUM` gate.
- **The scan loop covers every timeframe (`NBX_SCAN_LOOP_TFS`):** it used to take
  one timeframe (`NBX_SCAN_LOOP_TF`, default `15m`), so `journal_scan` ran for
  `1h`/`4h`/`D` only when a browser opened those boards. Measured on the box: the
  entire 1h history over fifty days was four bars (39 symbols x 4) — and those four
  bars produced the only two H3 outcomes once the resolver was fixed, which says H3
  on 1h was always measurable and simply had no supply. The setting is a list now and
  each timeframe is scheduled against **its own** bar (15m quarterly, 1h on the hour,
  4h every four hours, D daily). The single-timeframe `NBX_SCAN_LOOP_TF` still works;
  an unknown name raises and turns the loop off instead of being dropped silently.
- **The "resolvable" bucket now counts from the first horizon the timeframe can
  express:** 4h never produces H1 (one hour is shorter than its bar) and neither does
  D, but the report measured both against H1. On the box that showed as
  `4h … resolvable-now 9 · 0 resolved`, sitting there forever and looking like a
  resolver bug. `youngest_supported_bars(tf)` is the yardstick now (4h: 6 bars = 24h,
  15m: 4, D: 1) and a test pins this script's `horizon_supported` to the app's.
- **The report separates the population that can be scored — "94% unresolved" was a
  wrong denominator:** the 15m direction mix on the box (2026-12-28) was `EXIT`
  192,594 (0 resolved), `NEUTRAL` 13,100 (0), `LONG` 13,738 (**13,663 = 99.5%**), and
  inside the 6.9-day window 3,924 of 3,935. `resolve_symbol` only scores
  `direction='LONG'`, but `journal_scan` journals every symbol on every bar; so a
  percentage over all rows measures the scanner's emit mix, not the resolver's
  health. The `resolution` block now counts `LONG` apart
  (`long_rows`/`long_resolved`/`long_resolution_pct`), non-LONG rows land in
  `not_scored`, and the `resolvable` bucket only sees LONG (a false 23,275 became a
  real 11). Side effect: the "no pruning until resolution is fixed" condition has
  expired — freeing disk now means deleting old `EXIT`/`NEUTRAL` rows, because no
  metric reads them.
- **The resolve window is per timeframe (WP-2.1/2.2 report fix):** the report
  applied one number, `666`, to every timeframe, and was wrong in both directions.
  A fresh box measurement (2026-12-28, `get_candles_ex(pair, tf, 1200)`): `15m` 666
  bars (6.9 d), `1h` 1200 (50.0 d), `4h` 1200 (200.0 d), `D` 987 (2.7 y). So H3,
  which needs 673 bars, is impossible on 15m **only** and is produced on
  `1h`/`4h`/`D`; the report had been calling `1h` rows older than 6.9 days
  unreachable and H3 unreachable on all three coarse timeframes too.
  `RETENTION_BARS` plus `resolve_window_bars(tf)` replaced the single number and
  every bucket now prints its `window_bars`. (`page` does work — the 666 comes from
  two pages — but it is not a way around retention: Nobitex documents 7 days for
  1/5/15/30m and clamps `countback` above 500 to 500.)
- **Outcome resolution: every timeframe, and honesty about what the source cannot
  give (WP-2.1/2.2):** three defects with one root cause were measured on the box
  journal. (1) The scheduled loop only ever called `journal_resolve("15m")`, so 273
  rows on `1h`/`4h`/`D` produced **zero** outcomes in two months; the journal now
  reports which timeframes have rows waiting and all of them are resolved. (2) The
  venue retains ~666 fifteen-minute bars while H3 needs 673, so H3 on 15m was
  **structurally impossible** and nobody knew (13,633 H1, 11,489 H2, zero H3 across
  60 days). `horizon_reachable()` now computes that, unreachable horizons are skipped
  and one warning per timeframe/window says why. (3) Rows older than the venue's
  window are no longer left "pending": `mark_orphaned()` freezes them with
  `void_reason='beyond-retention'` — but only rows with **no** resolved outcome; a
  row that already has H1/H2 is evidence and stays. Side effect: the `pending` query
  no longer scans 205,457 rows every five minutes. The maintenance report uses the
  measured 666-bar window (not the requested 1200) and prints `h3_reachable`.
- **The report now counts *why* a row is unresolved (WP-2.1/2.2 groundwork):** on the
  box 94% of signals had no resolved outcome, and a resolution percentage alone does
  not say why. The `resolution` block in `report` puts every unresolved row in
  exactly one bucket: `hidden_by_view` (an IRT row whose `price_contract` is not the
  current one, so `signal_evidence` hides it from the resolver), `beyond_window` (the
  row's bar is older than the resolver's 1200-candle window — this is the `orphaned`
  population that is silent today), `resolvable` (horizon matured and the bar is
  still inside the window — a scheduling defect) and `too_young` (H3 not matured).
  The resolve window is printed per timeframe (15m: 6.9 days = 666 bars, 1h: 50,
  4h: 200, D: 987 bars),
  because a resolution percentage without a window misleads. The horizon table is
  duplicated so the script stays standalone; a test asserts it matches
  `journal.HORIZONS` and `journal.TF_SECONDS`.
- **The journal gets pruned, finally (WP-2.4 / R-03):** the journal was measured at
  450,228,224 bytes on the box, and until today `server/journal.py` had **no**
  `DELETE` and **no** `VACUUM` anywhere. `scripts/journal_maintenance.py` adds three
  subcommands: `report` (read-only: free pages, bytes per table/index, rows per
  month, and how many rows the current policy would delete right now), `prune`
  (batched, committed, safe while the service runs) and `vacuum` (two
  triggers: free pages >= 15% **or** a run that deleted >= 10% of the table; plus two
  safety gates: at least 7 days since the last full vacuum, and disk free >= 1.2x the
  file size). Why two triggers: on a synthetic 120k-row journal, deleting 25% of the
  rows raised the freelist by 0.5% while a VACUUM shrank the file by 27.8%
  (20.02 -> 14.46 MB). The policy: `signal_log` older than 90 days **with no resolved
  outcome** is deleted (H1/H2/H3 horizons are hours to seven days, so such a row
  will never resolve); **resolved** rows are the measurement corpus and stay unless
  someone passes an explicit `--resolved-days`; `signal_shadow_outcomes` declares no
  foreign key, so its orphans are collected separately; `audit_log` gets a one-year
  policy. Every run that changes something writes one `audit_log` row
  (`journal.prune`) and two `journal_meta` markers. Two units,
  `deploy/nobi-journal-maintenance.{service,timer}`, run it daily at 02:50 — ten
  minutes after the 02:40 backup.
- **Shutdown no longer leaves background tasks behind:** `lifespan` cancelled every
  loop but awaited only three of them (metadata, options, fear-greed) before closing
  the exchange client. The rest — rescan, scan-loop, position-tick, price alerts,
  digest, drift schedule, auto-exec, auto-approve, market-stream — stayed
  cancelled-but-unawaited, took their next turn after `client.aclose()`
  (`code=CLOSED GET /market/stats`) and, in a test client whose loop is torn down at
  once, surfaced as `RuntimeError: Event loop is closed` during teardown — which is
  what turned the `python` check on `main` red right after #147 merged. Shutdown now
  does `asyncio.wait(tasks, timeout=SHUTDOWN_GRACE_S)` (10 s ceiling), every task is
  named (`nobi:<loop>`), and a loop that ignores cancellation is named in the log
  instead of holding a restart hostage.
- **A daily backup that is verified and pruned (R‑12):** `scripts/state_backup.py`
  existed and the guide told operators to run it by hand — nobody runs a thing
  daily by hand, and the journal has passed 400 MB. Two units ship:
  `deploy/nobi-state-backup.service` and `.timer`. It runs at 02:40 local (before
  the 03:00–04:00 window in which Nobitex recomputes the fee tier), with
  `Persistent=true` so a run missed while the box was down happens on boot, and
  it does not depend on `nobi.service`.
- **The archive is proved, not assumed:** every run re-opens the archive it just
  wrote, checks each database against the manifest's SHA-256 and size, and runs
  `PRAGMA integrity_check` on the extracted copy (`verify_archive()` plus a
  `verify` subcommand). A backup nobody has opened is a hypothesis.
- **Retention is 7 daily / 4 weekly:** `prune()` is the *union* of the two sets
  (not two independent deletions), always protects the archive of the current
  run, and only ever deletes files it named itself
  (`nobitrader-state-YYYYmmddTHHMMSSZ.zip`) — an operator's hand copy is never
  touched. `NBX_BACKUP_DIR` sets the deployment's default path.
- **A failed backup is visible without Telegram:** every run — success or failure —
  atomically writes `backup-state.json` next to the archives, and three places read
  it: `GET /api/health` (a `backup` block: `ok`/`failed`/`stale`/`missing` plus age
  and size), a `backup` row in `scripts/check_deploy.py`, and a new
  `state_backup.py status` subcommand (exit 1 when the last run failed). The reason:
  the first version's only failure channel was a Telegram bot that does not exist
  yet, and a backup that can fail silently is R‑12 in a different coat. `missing` is
  a signal too — no timer, or the timer never ran.
- **Verified on the box (2026-12-27):** the timer was installed and one real run
  produced a **73 MB** archive from a 430 MB journal (5.9×), `verified=3db`, in
  22 s with a 525 MB peak RSS. Retention saw 65 archives, kept 10 (7 daily +
  3 weekly) and deleted 55 ⇒ **2.1 GB freed**; steady state ≈ 730 MB. The host is
  UTC, so `OnCalendar=02:40` fires at 02:44 UTC (the unit says so and shows how to
  pin it).
- **Telegram alert from the job itself:** failures (or successes, with
  `--notify-success`) go out through `NBX_TELEGRAM_TOKEN`/`NBX_TELEGRAM_CHAT_ID`
  using the standard library and *without* importing `server/notify.py` — this
  job has to run when the app is down. Missing keys are not a failure:
  `alert: not-configured`.
- **Machine-readable result:** `backup --json` prints one JSON object with the
  verification and retention outcome and exits non-zero on failure; the existing
  plain output (the archive path) is unchanged for `update_arvan.sh`.
- **Docs and tests:** a new "الف‑۲" section in `docs/deploy-arvan-cloud.md`
  (install, `systemctl list-timers`, run-it-now, the three stages) and
  `test_state_backup_job.py` (25 tests: verification, tampering, retention, the
  alert, exit codes, a real restore from the archive that run wrote, and the unit
  files themselves).

- **Fees are per-market and configurable:** Nobitex does not charge a flat rate.
  The per-leg fee depends on the quote market (toman/USDT), on maker vs taker,
  and on the 30-day volume tier — and **only the rates** are configurable, not
  the tier. The official schedule is transcribed in
  `server/fees.py` (source: `https://nobitex.ir/pricing/`, 2026-12-27): USDT
  base 0.10 % maker / 0.13 % taker, IRT 0.25 % either way, plus six VIP tiers.
  The previous `FEE_PCT = 0.002` was wrong in **both** directions (35 % too high
  for the USDT book, 25 % too low for the toman book).
- **Configuration: four rates, no tier.** `NBX_FEE_USDT_TAKER` /
  `NBX_FEE_USDT_MAKER` / `NBX_FEE_IRT_TAKER` / `NBX_FEE_IRT_MAKER` set each cell
  directly (a fraction of notional, e.g. `0.0011` for 0.11 %). There is
  **every rate defaults to the published `base` row** (USDT 0.10/0.13, IRT
  0.25/0.25), so a stock install charges the base-tier fee. There is
  deliberately no tier setting: the tier follows the account's 30-day volume and
  moves daily, so the operator writes down the rate actually charged. The
  published seven-tier table remains reference only (`fees.PUBLISHED` /
  `published_schedule()`). Any invalid value (negative, non-finite, ≥ 5 %) is
  refused with a warning and the previous value kept; `fees.defaulted()` says
  which rates are still the published base figure.
- **Charged, not just declared:** the journal takes each row's fee from that
  symbol's quote market and stores it in the row's own `fee_pct`
  (`simulate_long(fee_pct=…)`); the paper broker charges the order symbol's
  market; the browser bundle models the USDT rate for its backend-free preview.
- **Visibility:** `/api/settings` now returns a `fees` block with the four live
  rates, each market's round-trip percent, `defaulted` (which rates are still the
  base figure), a `source` and the `pricing_url`. There is deliberately no
  runtime write: the rate follows the account's tier, so changing it is an env
  change — which keeps `config_hash` and every backtest/live comparison
  meaningful.
- **Reporting split per market:** `journal.summary` now returns a `by_market`
  block — per quote market: `n`, `hit`, `exp_gross`, `exp_net`, `coverage`,
  `vpf_gross`, the rate in force, and `fee_pct_seen` (the fee values actually
  stored on those rows — the honest answer to R‑29). The performance page's
  expectancy card prints both net numbers under the blended one. Reason: a toman
  row pays 0.50 % round trip against 0.26 %, so one blended number hid a 0.22 R
  difference — the same size as the effects being measured.
- **Tests:** `server/tests/test_fee_schedule.py` (21 tests) pins the published
  schedule (as reference), the absence of a tier key, override precedence, env
  re-read, validation, symbol→market detection, and the
  actual charge in journal and broker; four earlier tests that hardcoded 0.4 %
  now derive the number from the same table so the next schedule change does not
  break them.

## 3.3.1

- **The scan-age ceiling is derived, not fixed (root cause of 63 % of refusals):**
  `QUEUE_SCAN_MAX_AGE_S` was 300 s against a 900 s scan cadence, so a healthy scan
  was "stale" for two thirds of every cycle. The ceiling is now
  `max(SIGNALS_TTL_S, explicit ceiling, cadence + grace + slack)` → 1040 s for
  15m@300 s, 3740 s for 1h, and 300 s when the scan loop is off. The ceiling in
  force is recorded in each refusal detail.
- **Stale-input refresh is decided per candidate:** one expired bar no longer
  cancels the whole pass; merely-stale candidates are refreshed too.
- **An armed kill switch no longer floods the audit log:** one global condition
  stopped writing one row per symbol per minute (2 173 identical rows in 24 h);
  it writes one row per 10 minutes.
- **`scripts/nobi_digest.py` — read-only execution digest:** attempt-weighted
  placed/refused counts with the right denominator from `journal.db` and
  `paper_state.json`, five sections, stable codes in both languages,
  order-independent alerts, `--json` / `--telegram` / `--send` /
  `--quiet-when-calm`. A missing file is reported, never treated as zero.
- **Risk page — why the halt is armed, and until when:** the page said "Armed"
  and nothing else; `triggerReasons`, the consecutive-stop expiry (absolute UTC
  plus hours left), the daily/weekly halt and the risk tier with its multiplier
  and effective risk are now rendered. An expired latch reads "expired"; a
  missing field reads "unknown", never "off".
- **Auto-approval refusal distribution:** `/api/auto/approve` counts every
  refusal code (`refused_by_reason`, the 24 heaviest) with `counters_since`,
  because those counters are process-local and reset on restart; the Desk row
  shows the heaviest code next to the last one.
- **Performance page:** the age of the stored Stage (hours/days) next to the
  recorded time, and a funnel note saying the stage counts are not co-scoped
  with the symbol/timeframe/horizon filters.
- **Unchanged:** risk policy, thresholds, the order path and Live (real ordering
  is disabled). No deployment status is claimed in this entry.

## 3.3.0

- **Deployment status documentation:** after the successful `v3.2.1` deploy, the
  "last deployed version" in the READMEs and release guide is updated to
  `3.2.1`. The working version for this cycle is `3.3.0`; the last deployed
  version remains `3.2.1`.
- **Risk-control and auto-approval reconciliation:** aligned backtest, risk engine, paper trading, and auto-approve paths with ADR-0008 and added regression coverage for fail-closed gates and persistence.
- **Read-only auto-approval audit evidence:** the Status workflow in
  `.github/workflows/status.yml` collects production status, auto-approval audit
  events, and journal metadata using SQLite read-only mode without writing to the
  server; it does not deploy or modify production.
- **CI fixes:** explicit scan-age narrowing in `server/main.py` and removal of unused assignments/variables in `nbx-core.js` for mypy and ESLint.

## 3.2.1

- **Deploys with zero server acts (design C):** `deploy.yml` no longer needs a
  hand-installed per-tag sudoers pin on the box for every release. The workflow
  asks the box what sudo actually admits (`sudo -n -l`) before any root call:
  pin present → the previous precise path with `--ref`; pin absent — the normal
  state for a tag's first deploy, since the pins ship inside the release — the
  guarded path proves via `--check` that the box's origin/main IS this tag and
  installs only on an exact match with the commit this run validated, refusing
  before the install otherwise. The post-deploy proof stays; `deploy` still
  cannot become root except through the pinned sudoers rules; `--reset`/
  `--force` stay dead; sudo-rs compatible (no argv globs). The exact-tag pins
  are still added every release (precise path + manual root runs on the box).
- **Includes the 3.2.0 changes as well;** because the workflow reads from
  `main`, production goes straight from 3.1.0 to 3.2.1 with this release (3.2.0
  was never deployed — its published Release stays as is).

## 3.2.0

- **Gzip for everything over 1 KB (quick win):** `GZipMiddleware(minimum_size=1024)` —
  the dashboard's ~660 KB `index.html` + ~113 KB `nbx-core.js` and the wide JSON
  answers (universe, signals, reports) now travel compressed to any client that
  advertises gzip; `Accept-Encoding: identity` still gets the original bytes.
- **WAL on every writer database:** `auth`, `gate_ledger` and `live_execution`
  now open with `journal_mode=WAL` + `synchronous=NORMAL` — the same tradeoff
  `journal.py` already documented (readers no longer queue behind a writer; a
  crash mid-write cannot corrupt the file; a power cut can lose the last commit,
  never the file). `price_alerts`/`signal_cycles` inherit WAL through
  `journal.connect`. Backups needed no change: `state_backup` snapshots with
  SQLite's online backup API and restore already checks `-wal`/`-shm` sidecars.
- **Closed-bar windows keep their bytes longer:** `closed_candle_ttl_s(tf_s)` =
  `max(1800, tf_s + 600)` replaces the cache-wide 30-minute TTL for
  `forming=False` reads — one bar plus a correction buffer, and the old window
  key is never read again after the next boundary anyway. 1m/15m behave exactly
  as before (1800 s); 1h becomes 4200 s and D 87000 s, so a second caller
  (journal, backtest, another scan) inside the same window no longer refetches
  identical closed bytes from the exchange. Forming reads keep `LIVE_CANDLE_TTL_S`.
- **Scan baseline in the log:** every `_scan_loop_tick` now writes
  `scan: <tf> ok|FAILED in <s>s (scored=N, runs=N)` — `/api/health` only keeps
  the last duration, the log keeps the history, so "is the scan getting slower?"
  is answerable from grep instead of from somebody watching the endpoint.
- **Composite admission floor for every order path (review fix, PR #134):** a LONG
  whose composite is below `NBX_MIN_COMPOSITE` (default **60** — the dashboard's
  emerald threshold) is no longer an order candidate anywhere: `queue_policy.describe`
  refuses with the new `queue-signal-score-low`, `auto_tick` skips it, and
  `auto_approve_tick` never considers it (fail-closed on missing/junk values). The
  journal's `signal_cycles.complete` now actually writes the `score-low`, `fa-veto`
  and `regime-block` reasons it always advertised (read from the snapshot), and the
  dead `liquidity-low` taxonomy entry was removed — book liquidity is already judged
  by the market gates.
- **Backtest/paper exit-model parity (review fix):** paper TP1 now fills through the
  book (`_execution_price`) with the same one-attempt contract as a full close — an
  empty book retries on the next scan instead of pretending a mid fill, and a thin
  book sells only what it can. The backtest's post-TP1 stop is now `entry × (1 + fee)`
  — the same number the live paper broker ratchets to (`entry × 1.002`) — instead of
  plain breakeven; the misleading "trailing stop" comment was corrected (it is a fixed
  breakeven+fee ratchet, not price trailing) and `BASIS_CAVEAT` now states that
  portfolio-level limits are not modeled by the single-symbol runner.
- **Honest backtest entry gate:** the dead `len(positions) < max_open` clause is gone;
  a run holds at most one position per market, and `max_concurrent` remains
  provenance-only in `effective_config`.
- **Strict `side` enum:** `/api/risk/whatif` accepts only `buy`/`long`/`sell`/`short`
  (anything else used to be silently projected as a *sell*) and `/api/paper/order`
  refuses an unknown side before any sizing.
- **Kill-switch thresholds are configuration:** `RiskConfig.daily_loss_pct` /
  `weekly_loss_pct` / `consecutive_sl` (defaults 3 / 6 / 3 — byte-identical to the
  old literals) with `NBX_DAILY_LOSS_PCT`, `NBX_WEEKLY_LOSS_PCT`, `NBX_CONSECUTIVE_SL`;
  the duplicated `-3.0` inside `evaluate()` now reads the same field as `triggers()`.
- **Realized exits survive restarts:** `save()` keeps every `tp1`/`partial`/`close`
  event inside an 8-day window in addition to the last 400 events, so the daily/weekly
  kill-switch windows no longer under-count after a restart on an event-heavy day.
- **FA depth adjustment is explicit penalty-only:** the `min(score, score + …)` idiom
  was rewritten as `score += min(0, …)` (numerically identical) and `score_basis`
  now publishes `depth_adjustment: "penalty-only"`; a symmetric bonus remains an open
  product decision.
- **Shadow defaults documented:** both `.env.example` files now say that
  `NBX_REGIME_GATE=shadow` (ADR-0050) and `NBX_GATES=1` (ADR-0022, reporting-only)
  are deliberate and how to enable enforcement.
- **Repository hygiene (PR #135):** removed the orphaned `deploy/transfer-2.2.*`
  source bundles (~5.9 MB, unreferenced) from the tree (blobs stay in history), added
  `*.log` to `.gitignore` (the phase-2 review logs stay tracked as cited evidence),
  and deleted 47 merged stale branches.
- **Documentation pass:** changelog entries retro-filled for PRs #134/#135, the
  ADR-0008 amendment (kill-switch thresholds configurable), `AGENTS.md` working
  version fixed (2.5.7 → 3.1.0), ADR index counts corrected (60/60), review reports
  archived under `docs/reviews/`, `server/README.md` module map updated.
- **Review:** full-suite **2172 passed** (2157 before; +15 tests) plus mypy/ruff
  clean; the review itself is archived at
  [`docs/reviews/2026-12-24-trading-signal-review.en.md`](docs/reviews/2026-12-24-trading-signal-review.en.md).

## 3.1.0

- **Fear & Greed is informational only:** fresh readings no longer affect FA scoring or generate a new `extreme-fear` veto. The value and source time remain diagnostic evidence, and `NBX_FNG_SEVERE_MAX` is retained only for compatibility/diagnostics; explicit or historical `extreme-fear` handling and independent vetoes such as `thin-tvl` and `premium-stretched` remain.
- **Non-blocking refresh:** scoring reads only the local cache; a background worker refreshes F&G with single-flight requests and a provider-local cooldown, so a slow or failing F&G source does not delay scoring or trip other providers' circuits.
- **Trading-risk behavior changes:** new signals may differ. This change alone does not establish profitability, backtest/holdout results, or permission for live execution.
- **Deployment prerequisite:** before Deploy, an administrator must separately install and validate the exact `v3.1.0` pins from `deploy/nobi-deploy.sudoers` on the host with `visudo -cf`; the workflow does not install this file.

## 3.0.0

- **Paper-only auto-approval of the desk approval queue — OFF by default (ADR-0060):** the queue card on the Manual Trading Desk gains a switch, «Queue auto-approval (paper only)». While armed, a server-side loop replays the desk's own selection (LONG, top 5 by composite, per-symbol execution mode `semi`) and routes each candidate through the exact function the Approve button calls (`/api/paper/order`, `source=QUEUE`): queue provenance/staleness, the drift guard at placement time, the ten broker gates and the per-candle idempotency key (`nobi-q-…`) all apply unchanged. An ambiguous submission is never auto-retried; every decision is journalled with actor `auto-approve`. There is no live path (the repo holds no Nobitex key and has no `POST /market/orders`); user-configurable condition filters are phase 2 and will be shadow-measured first. `GET/POST /api/auto/approve`, journal KV `auto_approve`, `NBX_AUTO_APPROVE_*` knobs. 14 new tests.

- **Phase 2 diagnostics:** correct regime audit and price-contract error reporting, round-trip fee reporting and sample counts; the void/backfill policy is unchanged. **Breaking JSON output change:** `price_contract_quality.contracts_before_filter` changes from an object to a list of `{contract,count}`; machine consumers must adapt.
- **Login UI:** fix the focus race that could interrupt credential entry.
- **Dependencies:** update FastAPI, NumPy, Pydantic and CI tooling from the changes merged after 2.6.0.
- **Deployment:** an administrator must separately validate and install the exact v3.0.0 sudoers pin before deployment.

## 2.6.0

_This release only makes the `extreme-fear` severe-veto threshold configurable; **the default behaviour changes not at all.** The bump from 2.5.10 to 2.6.0 is forced by the PATCH ceiling (10), not by a behaviour change — see the ceiling rule in [docs/releases.en.md](docs/releases.en.md)._

- **`NBX_FNG_SEVERE_MAX` (default 15):** `extreme-fear` used to fire only on the hard-coded `fgi <= 15`; the same comparison now reads one setting (integer 0–100). The default 15 is exactly the 2.5.10 behaviour. Severe semantics are untouched: the 45 cap and the forced EXIT stay put; the setting only chooses how low fear must print for the market to count as broken — it never demotes the veto to a normal one (67 cap).
- **Transparency in evidence:** `evidence.providers.fear_greed` now also reports `severe_max` (live/stale/unavailable), so the panel and the journal show which policy produced each veto.
- **The FA cache key carries the threshold:** `cache_key` includes `f{FNG_SEVERE_MAX}`; tightening the setting never returns a result cached before the change (same rule the premium bucket already followed).
- **A bad value is not fatal:** a warning in the log and a fall back to the default 15 (the `NBX_RISK_K`/`NBX_RR_LEVELS` rule). `parse_fng_severe_max()` is pure and tested separately.
- **Why:** the Fear & Greed index has been ≤15 since 2026-11-16 and every signal shown is EXIT (production snapshot 2026-11-29 via Status: out of 3,746 rows in the last 24h only 4 were LONG). The evidence at hand does not support profitable LONGs in this window (all shadow arms are negative on the 24h mean), so today's veto reports the market truth; the problem was only that the policy was invisible and unmeasurable — there was no way to ask “what if it were 10?”. This release makes that possible, without guessing and without a hidden behaviour change.
- **Deploy note:** the deploy sudoers rules for `v2.6.0` ship in this release; `/etc/sudoers.d/nobi-deploy` still has to be installed on the box by hand, or Deploy stops loudly before touching the machine. With the variable unset on the box, behaviour is byte-for-byte that of 2.5.10 — meaning this release does not by itself “bring the panel back”. That is an operational decision made separately, with holdout evidence.

## 2.5.10

_This release only bumps the Python runtime dependencies and the dev toolchain — no change to the trading logic, scoring, gates, universe or the UI._

- **Two latent test bugs, surfaced by jsdom 31 (PR #93):** jsdom moved from 30.1.3 to 31.0.1 (dev-only). jsdom 31's selector engine implements the descendant combinator correctly and serializes CSS percentages at limited precision — together those broke two tests that had stayed green on jsdom ≤30. No app change was needed: the filtered-row metric selector in `scripts/test_queue_filtered.cjs` moved from `.grid > div .num` (which matched every `.num` under the page-level grid's direct-child glass card too) to `.grid > div > .num` (direct children only, i.e. the metric cells), and in `scripts/test_review_phase6.cjs` the JS-read `style.width` tolerance widened to 1e-3 (CSS round-trips at ~6 significant digits); `dataset.w` is still asserted at 1e-6. Both were verified locally on Node 24 + jsdom 31 and in CI (the full js test chain).
- **Python runtime dependencies:** pydantic 2.14.2→2.14.3, pandas 3.1.0→3.1.1, pyarrow 26.0.0→26.0.1, websockets 17.3→17.4 (#61, #63, #65, #66), and ruff 0.17.3→0.17.6 (dev, #67 — dependabot rebased it onto 0.17.6 before merge).
- **Deploy note:** `server/requirements.txt` changed, so the box must actually deploy this release to install the new dependencies — pushing the tag alone is not enough.

## 2.5.9

_This release only updates deployment and reporting tooling — no change to the trading logic, scoring, gates, universe or the UI._

- **The deploy sudoers moved to exact pins (PR #103):** the `--ref` rule accepted a `v*` wildcard; sudo-rs rejected it during install on 2026-11-24 ("wildcards are not allowed in command arguments"). The pins are exact now, and two new tests (`test_sudoers_has_no_argument_globs`, `test_sudoers_has_ref_rules_for_current_version`) hold the line permanently.
- **The Status workflow reports again (PR #104):** the green 2026-11-26 run carried nothing but /api/health — every sudo step answered "I'm sorry deploy" because `nobi-status.sudoers` used argv globs, which sudo-rs refuses for the whole file (same failure class, now in the reporting path). Every rule is an exact argv; the time windows moved into the scripts as flags (`--last-hours 24` for `journal_diagnostic.py`, `--last-days 17` for both backfills); the `log_lines` and `since` workflow inputs were removed so no argv widens after the pin; `test_status_sudoers.py` pins workflow↔sudoers agreement. The box must install `nobi-status.sudoers` once (`sudo install -m 440 ... && sudo visudo -cf ...`) or a green Status still only proves liveness.

## 2.5.8

_Deployed 14 Nov 2026._

A correction pass after the 12–13 November review. Most of it is about things the
system **said** it had done and had not. None of it changes the strategy, the
scoring, R:R or the universe; what changes is whether what was displayed was true.

- **A limit order no longer fills at its own price:** `_execution_quote` set `fill_price = price` and `filled_qty = qty` for a limit without reading the book. A buy below the market and a sell above it filled instantly, completely, at the better price — the mechanism that manufactured the paper book's reported edge. Both paths now walk the same book, the fill is at the book price, a limit the market never reached returns `no-cross`, and size the book does not hold is left unfilled. The same rule went into `nbx-core.js` so the parity test cannot disagree. 8 new tests.
- **The kill switch can be released:** risk triggers are recomputed from retained exit events, so `resume` cleared the latch and the next scan re-armed it from the same three closed stops. `resumed_at` now moves the daily/weekly/streak window forward and is persisted, so a restart is not a way around the button. `POST /api/paper/resume` returns it.
- **`halt?flat=true` actually flattens:** the flag was audited and sent to Telegram and closed nothing. `PaperBroker.flatten()` returns `requested/closed/failed/still_open`. Switch first, then close; a thin exit book leaves the position open and says so; leaving uses the entry rate, not the live one.
- **`/api/health` shows an outage:** added `process` (`uptime_s`, `started_at`) and `disk` (`free_gb`, `used_pct`, `ok`). The one-hour outage on 13 November left no trace in the API, so the machine could die and every panel still reported the exchange as fine.
- **The candle cache prunes itself:** there was no eviction at all. Measured growth of 0.27–0.32 GB/day on a 25 GB disk fills it in 62–73 days. `prune()` enforces a byte budget and an age cap from inside `store()`, at most once a minute.
- **Drawdown survives a restart:** the figure was derived from `equity_curve`, which `save()` truncates to 500 points (~67 minutes), so an account 20% down could report 2%. `peak_equity` and `max_drawdown_pct` are persisted, and `max_drawdown_curve_window` is published alongside so the difference is visible. Migrating an old state file never invents a 0% drawdown.
- **`C_gate` is measured, not asserted:** section `3c` of `journal_diagnostic.py` compares each row's recorded regime against the engine's `BLOCKING_STATES` and gives five distinct verdicts (`NO EVIDENCE`, `NOT MEASURABLE`, `BROKEN`/`LEAKING`, `GATE HOLDS, SECOND FILTER ACTIVE`, `CONSISTENT`). A quiet day can no longer read as "the gate works". `shadow_arms` now uses `BLOCKING_STATES` instead of `== "risk-off"`, which blocked nothing during an `fx-shock`.
- **The execution mode is configurable, but `auto` is not the default:** `NBX_EXEC_MODE` (`semi` by default) refuses an invalid value at startup. `/api/exec/mode` reports `default_source` and `built_in_default` and always keeps `executor: "paper"` and `sends_to_exchange: false`.
- **Root installs from the service-writable checkout are closed:** `update_arvan.sh` copied the systemd unit out of `$APP_DIR` (owned by the service user) into `/etc` and immediately ran `daemon-reload` — the exact privilege escalation `deploy_arvan.sh` documents. It now prints the diff and refuses without `--accept-unit-change`; the same gate covers the installer templates and `nobi-privileged-helper`. A fresh host is not deadlocked.
- **The deploy installs the tag, not `origin/main`:** the workflow validated tag `vX` and the script checked out `origin/$BRANCH`. Added `--ref` (detached checkout, verified with `NEW_SHA == REMOTE_SHA`) and removed the `|| true` from the `VERSION` check.
- **Operational gates:** `status.yml` moved from `ls | head -40` to `ls -lt | head -40 | tac` (an oldest-first listing truncated the newest files away, which is how a healthy nightly backup was read as a stalled one) and the sudoers rule was aligned to `-lt`, because sudo compares the whole argv. `journalctl -u nobi *` is pinned to `-n [0-9]*`. `immutable 7d` on non-hashed assets became `max-age=0, must-revalidate`.
- **The chart library is self-hosted:** moved from unpkg on the parse path to `assets/js/` (v4.2.0, Apache-2.0). On a network that filters unpkg the dashboard silently degraded to a local shim; one third party is also gone.
- **`is_outage` vs `_trip_circuit`:** one missing symbol opened the breaker for every market for two minutes. Only a real outage trips it now.
- **The deploy workflow no longer hands a new flag to an old script.** `deploy.yml`
  invoked `update_arvan.sh` with `--accept-unit-change` and `--ref`, but the script
  that runs is the one **on the box** — the previous release's copy. v2.5.6 knows
  neither flag and its argument loop answers with `die "unknown argument"`, so the
  first release to add a flag could never deploy: the step died before it read the
  tag. The flag set is now chosen at run time from the installed file itself
  (`grep` for the `case` arm, not for the word in a comment), and the old path says
  it fell back. Because that path cannot pass `--ref` and therefore installs
  `origin/$BRANCH`, a new step compares the box's `git -C /opt/nobi rev-parse HEAD`
  with the commit this run validated — a version string alone cannot tell a tagged
  commit from a merge that carries the same `VERSION`. Four tests, which execute the
  remote script for real with `sudo` stubbed out.
- **The sidebar wait is no longer pinned to one frame.** The `ui` job went red four
  times (9, 9, 10 and 14 November) on this same wait — 60–70 s inside a step whose
  ceiling is 30 s, every time on `ltr … ADMIN … via button`, every time at a
  different width (375, 390, 480 px). `matrix(1, 0, 0, 1, 0, 0)` exists only on the
  final frame of a 300 ms transition, and `getComputedStyle` mid-transition returns
  the interpolated matrix, so a sample on a loaded runner can keep landing between
  frames. The predicate is now "open and in place", which holds throughout; and a
  failure prints the matrix, class, direction and transition duration it was stuck
  on — the thing three of those runs could not show, because the job log needed
  admin rights to read. The rerun then made that report earn its keep: it showed
  the panel **closed** (`matrix(1, 0, 0, 1, -288, 0)`, `side-open=False`), which
  replaced "which frame?" with "why did the click not open it?". The report now
  also prints the button's box, the element that actually receives the pointer
  (`elementFromPoint`), the viewport width and which side of the 1024 breakpoint
  it is on. The next run (768 px) then showed exactly what that report was built
  to see: the button in its normal box, the svg icon under the pointer (a working
  hit), focus on the button, and the panel **exactly closed** — the press had no
  effect, the layout was fine. `locator.click()` scrolls first, then presses; if
  the class has changed when the press lands, the press does nothing. The test
  now presses again the way a person would (up to three attempts, each printed),
  and only a panel that will not open after several presses is a failure. The
  attempt count is reported so a shaky green is not invisible. Five tests.

- **A manual deploy died in its first step:** the version check read `${GITHUB_REF_NAME#v}`, but this workflow runs on `workflow_dispatch`, where that variable holds the *branch* ("main"), not the tag. The 14 Nov `Deploy v2.5.8` run failed before SSH with `VERSION says 2.5.8 but the tag is main`, so no manual deploy could start at all. The tag now comes from the `tag` input, which is passed into that step's environment. One test.

- **The `Update` step died with `TAG: unbound variable`:** the workflow handed the tag to the step through `env: TAG` and read `tag="$TAG"` inside the remote script. ssh starts a fresh environment on the host, so with `set -u` the second line killed the step; the update script never ran, the box was never touched, and the failure read as "the release is broken". The tag now travels as the remote script's **first argument** (`ssh prod "bash -s -- '$TAG'"`, `tag="$1"`), which is the one channel ssh actually carries, and it is validated against the release-tag shape before it is sent. `Dry run` got the same treatment. Five tests: they run the remote body with a stubbed `sudo` and **no** `TAG` in the environment, and reproduce the old shape so `TAG: unbound variable` really happens.

- **A hand edit on the server blocks a deploy — but only when it is really at risk:** on 14 Nov `/opt/nobi` held `M server/paper_trading.py`, and the old guard refused any modified tracked file; that same box was accumulating `server/backtest_reports/*.json`, which under the same rule would have blocked every future deploy for nothing. The guard now asks the incoming diff: a file that is edited here **and** rewritten by this update blocks (named, with the way out); a modified file the update does not touch is only reported. `--keep-local-edits` is the unattended path: it writes the diff to `/srv/nobi-data/local-edits-<stamp>.patch`, prints it into the deploy log, and stashes it — so nothing is discarded and the deploy is not stopped. `deploy.yml` adds that flag only when the installed script has the `case` arm for it (the bootstrap question). Two new tests run against a real clone: one blocks a product edit the update rewrites and then checks the patch and the stash, the other proves a committed backtest report stops nothing.

- **`--keep-local-edits` was sent to the old script too:** the `Update` step built its flag list as `--yes --backup --verify --keep-local-edits` and only *then* ran a single check. On a host with the older script the log said "predates --ref" while the command line still carried the new flag, and the old parser died on `unknown argument: --keep-local-edits` — the same failure as `--ref`, one flag later. Each flag is now decided on its own from the `case` arm of the installed file, and the warning and the command line cannot disagree. The installed file is read with `sudo -n -u nobi cat`, because the checkout belongs to the service user and a bare `grep` can answer a permissions error as "old script". Two tests.

- **The dirty-checkout guard guessed from a diff instead of asking git:** it diffed `origin/main` against `HEAD` and called every changed path a path this update rewrites. On capoy.ir that turned a single modified file into a 760-file list (the whole 2.5.6..2.5.8 range) — a message that sends the operator to a file nobody touched. It now runs `git merge --ff-only --no-commit --no-stat` (the operation the update performs) followed by `merge --abort`; the decision and the file names come from git, and `--check` can no longer move HEAD while claiming nothing changed. The hand-written untracked/collision scan is gone: git already answers that. Three tests rewritten.

- **A re-pointed tag broke the deploy, and the error named the wrong cause:** the script ran `git fetch --tags`. On capoy.ir the remote's `v2.5.8` had been re-pointed, so git refused with `would clobber existing tag` — and the script's message said "if the repository is private, add credentials", sending the operator to fix the one thing that was already fine. `fetch_or_die` now keeps git's own output, prints it, and names the cause (diverged tag / network and credentials / anything else) with the command that actually applies. The tag is also fetched by name instead of with `--tags`. Separately, `git describe --always` answers `v2.5.8-8-ga5d559b` where no tag is reachable, and comparing that string with the service version called a healthy install "half-applied"; a `-N-g<sha>` suffix is now recognised as a commit, not a version. Two tests.

- **`deploy.yml` assembled the flag list before asking the script on the box:** the same shape failed three times. A separate one-line `ssh` now asks only "which `case` arms does this file have?", the runner turns the answer into `CAP_REF`/`CAP_UNIT`/`CAP_KEEP`, and passes them to the remote script as arguments. No flag reaches the command line that the probe did not say `yes` to. It also exposed a real bug: `--keep-local-edits` was appended *after* `--ref` in the `Update` step, so it became `--ref`'s argument. `--ref` is last now. The eight behavioural tests were reworked around a real probe run (readable and unreadable file).

- **The manual deploy path has no root — and should not have:** the 17 Nov run died with `sudo: a password is required` after passing the probe. Two layers: the workflow ran `sudo -n bash -c` (so sudo's own command was `bash`, not any script), and the executable script had been staged inside the deploy account's home — a file that account writes, which no pre-installed sudoers rule can match; a rule that root-ran a deploy-staged file would itself be a root-install path. The script only runs as uid 0, and that boundary is correct and stays. Now the executed file is the SYSTEM `/opt/nobi/scripts/update_arvan.sh`, probed with a plain `cat`, and the only privileged call is `sudo -n` directly on that path. `deploy/nobi-deploy.sudoers` (installed once, by hand, root-side) enumerates exactly the 16 argv shapes the workflow can construct — `--check` or `--yes --backup --verify` plus any subsequence of `--keep-local-edits` / `--ref v*` / `--accept-unit-change` in that fixed order. The destructive reset/force paths are in no rule. If the box does not have the file installed, the step keeps failing with the same "a password is required" — the boundary holds, with the reason now named and the exact install commands in the file. 10 tests.

`pytest`: 1,911 -> 1,972 (unchanged). `ruff` and `mypy` clean. Each new test was run against the previous commit first and failed there.
- **The script is run from the deploy account's own directory, not installed with `sudo install`:** the 17 Nov run answered `sudo: a password is required` and the new script was never installed. `deploy` is deliberately unable to rewrite a root-owned file; the script from this run's checkout is now staged at `~/nobi-deploy/scripts/`, the same file is probed and run (`bash $HOME/nobi-deploy/scripts/update_arvan.sh`), and the previous one stays beside it as `previous-update_arvan.sh`. That closes the four red runs in a row: `/opt/nobi` only changes with a *successful* deploy. Two end-to-end tests.
- **The `npm audit` gate can no longer be pinned by an unfixable advisory:** `picomatch <=4.0.7` (GHSA-fc5q-39xc-vjpf) turned CI red; `npm audit fix` moved the tree to `picomatch@4.0.7` — the newest published version — and the advisory was widened to `picomatch *` in the same window, so the only remaining "fix" was to uninstall the toolchain. The full report always goes to the log now, and only an advisory that is **written down** as unfixable (with a reason and a re-check version, in `scripts/audit_gate.py`) passes; any other high one still fails the run. `npm audit fix` was applied too: 7 vulnerabilities → 3, all the same one.
- **The root cause of four red runs: the script on the box is the previous release's.** `deploy.yml` is read from `main` on every run; `update_arvan.sh` comes from `/opt/nobi`, which only a successful deploy will change. So every fix to the script was invisible. Both steps now install the script from the runner's own checkout (checksummed, previous copy kept as `.bak`) before calling it, and carry on with a warning if that fails. The `git fetch` failure message also stopped answering "unreachable" with "add credentials": network and authentication are different causes with different fixes. Two tests.
- **`\$CAP_*` on the `ssh` line was a literal backslash:** the probe's answer (`yes yes yes`) was right, but `bash -s -- '$TAG' \$CAP_REF …` glued the three answers into one argument and the box died two lines later with `$2: unbound variable`. A backslash cannot escape anything inside `$(...)`; it is gone. A new end-to-end test runs the **text of the step itself** with `ssh` and `sudo` stubbed — the one thing eight unit tests could not see.

## 2.5.7

_Tag `v2.5.7` (11 Nov 2026)._

- **One responsive HTML source (ADR-0058):** `index.html` is the only page, and `/` plus `/index.html` serve that same file. Removed `nobitex-mobile.html`, its builder and route, the HTML freshness gate, and the Release attachment. Removed parity tests while retaining real responsive tests against `index.html`. Trading logic and WebSocket behavior are unchanged.

## 2.5.6

_Tagged and deployed 10 Nov 2026 (soak day 2, evening); one server timing fix plus the dashboard freshness text. Scoring, gates, R:R, queue policy and the universe untouched (ADR-0057)._

- **Scan loop locked to the bar close (ADR-0057):** `sleep(900)` after a 35 s scan drifted ~35 s per cycle, until the scan ran just before a bar closed and the signal card trailed the chart by up to ~30 min. The scan now runs at "next boundary + `NBX_SCAN_LOOP_GRACE_S`" (default 20 s, 5–300, a bad value is refused); never two scans of one bar; an unknown timeframe falls back to the fixed cadence. 6 new tests.
- **Signal-card freshness counts from the bar close:** "bar 19:45 · closed 5 min ago" instead of "last candle: 20 min ago" (which counted from the bar open). "Stale" = two missed bars after the close.

## 2.5.5

_Tagged and deployed 10 Nov 2026 (soak day 2); dashboard only, two read-only server fields and one proposed ADR. No change to scoring, gates, R:R, queue policy or the scan universe; the soak/holdout series is untouched._

- **Performance page: "holdout only" window:** a new selector next to the recording filter. `window=holdout` on `/api/journal/summary` counts only rows issued at or after the frozen ADR-0052 cutoff (KPIs, horizons, families, calibration, table — all of it). When no holdout is frozen the server answers `holdout.applied=false` and the page says "whole window" explicitly; no clean split is faked. The answer always carries `holdout.cutoff_ts`. Tests: `test_summary_holdout_window_applies_only_a_frozen_cutoff`, `npm run test:perf-window`.
- **Approval-queue card: TP2 and level distances:** the card now shows price, stop, TP1, **TP2** and risk % side by side, each level with its distance from the plan entry (−5.00 % / +6.00 % / +10.00 %). The base is the server plan price, not the live mid, because the levels were derived from it; while editing, the percentages follow the edited value. Display only; `R:TP2` and the editor are unchanged.
- **Orders page: events instead of raw JSON:** "Retained event details" is now a readable timeline — each event with its kind (submitted, filled, TP1, partial exit, closed, rejected), local time, quantity at price, fee and coloured PnL; known reasons (`sl-hit`, `trail`, `tp2-hit`, `time-stop`, `no-depth`, `no-cash`, …) are translated with the raw code kept beside them; record kind / position link / PnL basis are worded too. Anything unknown prints verbatim, never guessed or hidden. The raw payload stays behind a "Raw data" (LTR) toggle. Test: `npm run test:orders-timeline`.
- **Performance page: "Entry price" column and chart legend:** the signal-slice table gained an entry-price column (the server now ships `entry/stop/tp1/tp2` in `signals`; a missing value prints "—", not 0). Under the price-path chart a legend explains: white line = entry price, vertical dashes = entry candle, the dot at the end of the path = the H2 exit in the OHLC model (green TP1, red stop, grey timeout). The entry line is drawn slightly heavier.
- **Performance page: exit-dot legend above the table and above the chart, colour per outcome:** the dot at the end of the price path now uses the table chip vocabulary (same derivation as `journal._outcome_view`: stored `exit_reason` first, flags otherwise): green = TP2 or TP1 then timeout, **blue = TP1 then stop (breakeven)**, grey = timeout, red = stop, amber = ambiguous. The colour legend prints once under the table title and once above each row chart.

## 2.5.4

_Tagged and deployed 9 Nov 2026 (evening of soak day 1); one read-only server route + dashboard. No change to what signals are scored on._

- **The browser backtest (offline mode) drops the forming bar** so it stays equivalent to the server's.

- **The chart shows the forming candle — the real root of "the chart does not update":** the browser-side refresh in 2.5.3 was necessary but not sufficient. For `/api/candles` the server returned the same series the scan reads: requested up to the **start** of the current bar (`to` = floor) → the exchange sends closed bars only, and the answer was cached for 30 minutes. So the last candle on screen was always 15–30 minutes old, however often the browser asked (9 Nov 22:39 local: last bar 22:15). Now **only the chart route** asks with `forming=True`: `to` = now, the current bar is in the answer, kept in its own cache namespace with a 60 s TTL (`NBX_LIVE_CANDLE_TTL_S`). **The scan, the journal, backtests and the shadow arms still read closed bars only** — same 30-minute cache, no change to what signals are scored on (locked by `test_only_the_chart_route_asks_for_the_forming_bar`). Cost: at most ~13 UDF requests per minute while a dashboard is open. Tests: `test_candles_forming.py` (4).

## 2.5.3

_Tagged and deployed 9 Nov 2026 17:50Z (end of day 1 of the 2.5.2 soak); production via the "Deploy" Action with tag `v2.5.3`. **No change to trading logic, risk, shadow arms or the holdout** — dashboard (live refresh) and deploy/release tooling only, so soak days 1 and 2 count as one series._

- **Release guard, fixed after its first real run (10 Nov):** the tag push re-triggered `ci.yml`, and the guard looked at "the newest run on this commit", which was still running → the first `v2.5.3` tag was refused correctly but for the wrong reason. `ci.yml` no longer runs on tags and the guard counts "at least one successful run on this sha". The failure mode stayed safe: no Release was built.
- **The other pages refresh with the scan too:** Performance, Signal intelligence, Orders, Risk audit and the Desk allocation were read only when their tab was opened (Performance only the first time). Every scan now re-reads the **visible** page once its copy is older than its window (Orders 30 s, audit 60 s, performance/intelligence/allocation 120 s). Never for a hidden tab or a hidden browser window, never while the user is typing in a field of that page, and on Signal intelligence never while a detail panel is open. Test: `npm run test:page-refresh` (20 checks).
- **Charts update without a page reload:** in backend mode the candle cache (`engine.candles`) was filled once and never refreshed; the overview chart, the last price under it and the signal-list sparklines stayed at minute one until a reload. Receipt time is now recorded per entry (`engine.candleAt`); the active symbol is refetched on the next scan once older than 45 s and repainted in place with `series.update` (only a symbol/timeframe switch calls `setData`); list rows refresh after 90 s. All answers come from the server cache; no extra load on Nobitex. Test: `npm run test:live-candles` (17 checks).
- **Exchange probe in `check_deploy` like the service itself (lesson 4):** `httpx` with the same UA (urllib only if httpx is missing); when the probe is refused, a second opinion is taken from the local `/api/health`, and with `upstream.ok=true` and `stats.ok>0` the row is **ok** with "probe refused but service says…", not FAIL. On 9 Nov that 403 turned a completed update red while the service stood at 3483/0. Tests: `test_check_deploy_reads.py` (+2).
- **"Post-deploy proof" always runs (lesson 5):** `if: !dry_run && !cancelled()` — a red `--verify` no longer hides the version proof.
- **Release guard (lesson 3):** `release.yml` first checks that the tag is on `main` and that CI on that exact commit is **success** (via the API, `actions: read`); otherwise no Release is built. Tagging right after a merge (CI still running) is blocked too — wait for green, then tag.

## 2.5.2

_Tagged and deployed to production 9 November 2026 (~07:27Z, `a8635f5` → `55bb9ea`); deploy via the "Deploy" Actions workflow with tag `v2.5.2`. Every trading-adjacent item is record-only or restrictive — no change to scores, thresholds, stop k or enforcement (ADR-0054)._

- **Performance table: the real outcome per horizon instead of a tick:** the H1/H2/H3 columns showed "✓" for `R > 0` at the horizon's end, which readers took for "target hit" — a +0.1R timeout and a TP2 looked the same. `summary()` now returns per-horizon objects `o1/o2/o3 = {kind, r, tp1, tp2, sl, ambiguous}` (`kind` from the resolver's `exit_reason`: `tp2` · `tp1_trail` · `tp1_timeout` · `timeout` · `stop` · `ambiguous`; derived from the flags for rows written before `exit_reason` existed) plus `r1` (H1 model R). The table shows a named chip with R ("Target 2 +1.60R", "Timeout +0.12R", "Stop −1.00R"), an "H1 model R" column next to "H2 model R", headers now read "+1 hour / +1 day / +7 days", and a one-line legend sits under the table title. The boolean `h1/h2/h3` stay for compatibility and the page falls back to the tick against an older server. Tests: `test_review_phase9_regressions.py` (+11), `test_review_phase9.cjs`.
- **`journal_resolve` no longer asks for `USDTIRT` candles:** the scan never scores that pair (`NOT_A_TA_SYMBOL`), yet the journal resolver spent one 403 request on it every five minutes and logged an `info` line. The same set is now skipped at the top of the `journal_resolve` loop.
- **Nobitex 401/403 is no longer called `AUTH`:** this client reads public endpoints only and sends no key, so the `AUTH` label sent operators checking credentials that were never used. The error code is now `BLOCKED`, with the message "no API key was sent; the pair/endpoint is not public or this IP is blocked" and `meta.public=True`. Breaker behaviour is unchanged (`is_outage` decides by status).
- **Day-of-week slice in the backfill scripts:** `shadow_backfill.py` and `pump_chase_backfill.py` gained `--weekdays-only` (Sat–Wed), `--weekend-only` (Thu–Fri) and `--days 1..7` (ISO), plus `--tz` (default `Asia/Tehran`; the day boundary follows Tehran's clock, not UTC). The slice label appears in the report header and in the JSON (`day_filter`). Test: `test_shadow_backfill.py::test_day_filter_splits_iranian_week_without_mutating_rows`.
- **Approval queue: a stale plan is badged and locked (ADR-0054):** the candle window (`expires_at`) only says the source bar is still the latest closed one; it says nothing about whether anybody re-scored it since. When the page stops polling (hidden tab, lost network) the scan stops too, and a 15m plan could sit "fresh" for up to half an hour. The automatic path refused that (`_auto_signal_refusal`); the human path did not. `queue_policy.describe` now also reports the scan's age (`scanned_at`, `scan_age_s`, `max_scan_age_s`, `stale`, `stale_reason`); budget `NBX_QUEUE_SCAN_MAX_AGE_S` (default 300 s, never below `SIGNALS_TTL_S`). A missing scan clock is stale (fail closed). The preview is still shown, but `POST /api/paper/order` with source QUEUE refuses a stale plan with `queue-signal-stale` — on entry and again in the guard just before the fill. On the page: a "scanned N min ago" chip next to the rank (amber with "stale ·" once over budget), the approve button disabled with a red sentence under the row, the age advancing on the one-second tick (a row goes stale between refreshes too), a server refusal with this code keeps the row locked instead of dismissing the candle; the candle TTL is never extended. An older server without these fields locks nothing. Tests: `test_queue_policy.py` (+4), `scripts/test_queue_stale_plan.cjs` (in `npm run test:queue`).
- **Approval queue: second staleness yardstick = price drift from the plan + «Rescan» button:** a fresh scan does not make a plan current; between two scans a thin pair moves 3 % and the row still says "enter at 100". `GET /api/risk/plan?approval=true` now returns `drift`: `mid` (from the same order book the execution preview read — no extra request), signed `drift_pct`, `drift_atr`, the limits and `exceeded`/`reason`. Limits: `NBX_QUEUE_DRIFT_PCT` (1.5 %) **or** `NBX_QUEUE_DRIFT_ATR` (0.5×ATR), whichever trips first — in a flat market ATR speaks first. Unknown mid = locked (`mid-unavailable`). `POST /api/paper/order` with source QUEUE repeats the same computation before `place_limit` and refuses with `queue-price-moved`. On the page: the same amber chip («price +2.20% (+1.10×ATR) from plan»), the same lock, and a «Rescan» button that appears only on a stale row: `GET /api/signals?refresh=true` (forced background rescan, not sooner than `NBX_SIGNALS_FORCE_MIN_AGE_S`=20 s after the previous one and never alongside a running one), wait for it to land (max 30 s), then the page's normal scan and a queue rebuild. Companion fix: when a queue refresh keeps the older deadline clocks, it now takes the *newer* scan provenance (age rebased onto the kept clocks) so a fresh scan can unlock the row; the TTL is still never extended. Tests: `test_queue_policy.py` (+5, 51 PASS), `scripts/test_queue_stale_plan.cjs` extended.
- **Rejects counted by reason (item 7):** `scripts/journal_diagnostic.py --paper paper_state.json` adds section 6: a reason × source table (QUEUE/AUTO/SEMI/MANUAL), "approvals that never became orders" (and how many were refused before reaching the broker), and a per-day count; the in-process `check_paper` now also reports `rejects_24h` in `data` and a one-line summary in `detail` (`diagnostics.reject_counts`). Two fixes were needed for the count to be honest: (a) all ten broker rejects now carry `source` (previously two did); (b) **pre-broker** refusals on the QUEUE path — queue clock, `queue-signal-stale`, `queue-price-moved`, missing levels — which left no trace in the paper book, are now recorded via `PaperBroker.record_refusal` as `reject` events with `pre_broker: true`. Old events without `source` are counted under "?". Test: `test_queue_policy.py` (+2).
- **Yellow thin-depth label on the card and in the queue (item 10):** `gates_block` adds an advisory label beside the shadow gate: `depth_warn = {usd: 562, applied: false, basis}` and `depth_thin` (`true/false/null`) per symbol. The threshold is the p10 of depth in the 2026-11-08 pump-chase backfill (`NBX_DEPTH_WARN_USD`, default 562); below it the 1h R̄ of LONGs was −0.83 vs −0.25 overall. The signal card writes "thin book: 410 $ (under 562 $)" on the "last candle" line and the approval-queue row gets the same amber chip next to "scanned N ago". `min_depth_usd` stays None, no row is removed or reordered, the approve button is never locked by it; unknown depth = no label, no invented number; an older server without `depth_thin` = no label. Tests: `test_depth_warn.py` (new), `test_signal_card.cjs` (196 checks), `test_queue_stale_plan.cjs`.
- **Shadow arm `E_nochase` (item 8, record only; ADR-0054):** the live verdict, but a LONG is refused when the bar is a chase: `run4h_atr ≥ 2` or `%B ≥ 1.0` (thresholds fixed in `shadow_arms`, not env; `VERSION=2`). So the arm judges the same bar the live verdict did, `ta_score` now records `diagnostics.run4h_pct/run4h_atr` at issue (`ta_engine.run_up` by candle time stamps, not bar count, hence right on every timeframe; short history or zero ATR = None). Unknown inputs cannot refuse: the arm equals the live row and says so with `chase: null`. The arm never promotes and never touches the composite; `signal_shadow_outcomes` and section 5 of the daily diagnostic pick it up unchanged (arm names are read from `features.shadow_arms`). `shadow_backfill` gained `E_nochase` too (rows from before 2.5.2 are judged on `%B` alone). The journal config hash is untouched. Test: `test_shadow_arms.py` (+9).
- **Stop slippage (item 9, record only):** every paper `close/partial` event now carries `stop_model`, `stop_slip_pct` (relative to the stop price; positive = filled worse than the stop) and `stop_slip_r` (relative to the entry→stop distance) (`paper_trading.stop_slip`). `journal_diagnostic.py --paper` adds section 7 (n, mean/median/p90 in % and in R, worse-than-stop share, by `sl-hit`/`trail`; older events without the field are counted and skipped) and `shadow_backfill.py --paper` prints the same block under the arm table with the reminder that "every stop in the table above cost 1 R + this slip, not 1 R". Test: `test_stop_slip.py` (new).
- **Signal explorer card redesign (ADR-0055):** the default row now follows a beginner's questions in order: symbol, direction, composite score, regime, **price, stop, target 1, target 2** (with distance %), and **freshness** (age of that symbol's last cached candle; scan age when no candle is cached), plus a "level ladder" that draws the real distances of stop and targets. Levels are *model* levels (stop = 2×ATR of the scan; targets = the R:R ladder the server publishes at `/api/risk/state` → `caps.rrLevels`) and the card says "not an order"; without the server ladder targets stay "—" instead of a private 1.5/2.5 copy; no targets for non-LONG rows. The engineering evidence — shadow-gate verdict with spread/depth, FA provenance, liquidity (the "turnover proxy" wording lives only here), four weighted TA component bars, RSI/ADX/ATR%/%B and the neutral cached price curve — moved behind a **"Details"** button (`aria-expanded`; open state survives repaints). Clicking the row itself still opens the candle chart. Layout follows the card's own width via container queries (mobile: stacked; ~560px: four-column level table; ~960px: one full line like the guide's old schematic). New jsdom test `scripts/test_signal_card.cjs` (CI and release): level maths, refused targets without ladder/ATR/LONG, freshness, Details toggle, scan rows never mutated.  **Row candle chart (click on the row):** the same model levels are drawn as dashed lines on the price (stop red, targets green; name at the line start, price on the axis; the axis range widens so no level falls off) and the chart gained a **crosshair and tooltip**: hovering or touching a candle shows its time, O/H/L/C with change %, and the price under the cursor (desktop: a box on the side away from the cursor; phone: one line under the plot, a tap elsewhere clears it). On narrow screens the svg canvas shrinks so labels are not squashed; the unit is named once in the header and the axis carries bare numbers. The last published R:R ladder is kept in `live.rrLevels` so a transient failure of the `/api/risk/state` read does not blank the targets. No change to scores, ordering, server or policy.
- **"Status" workflow (read-only):** `workflow_dispatch` with the same secrets and the same `production` approval gate: version/commit, `systemctl show` (NRestarts), a `/api/health` summary (`ok`, `upstream.ok`, `stats`, `scan_loop`, regime) with a warning when false, the last 80 `journalctl` lines, and optionally the daily `journal_diagnostic.py --paper` report (24h) as an artifact. No sudo, no write, no restart. Deploy log: `docs/releases/2.5.2-deploy-log.md`.

## 2.5.1

_Tagged and deployed 8 November 2026 after a clean three-day soak (0 restarts, 0 real upstream errors, 842 scan cycles)._

- **UI fix (after the 2.5.1 deploy):** the mobile bottom-nav icons rendered as empty circles. Cause: once `lucide` left the CDN, the inline icon pass did not keep the icon's name on the `<svg>` (the library used to set `class="lucide lucide-<name>"`), and the bottom bar — which derives its icons from the sidebar — found no name and fell back to a circle. The name is now kept in both the class and `data-icon`. New jsdom test `scripts/test_mobile_nav_icons.cjs` (CI and release) loads the real page and requires a named, non-fallback icon on every tab plus the four timeframe chips — in `index.html` and the inlined build. No server behaviour change.
- **Manual deploy from GitHub Actions (`.github/workflows/deploy.yml`):** `workflow_dispatch` only, with a tag input and a `dry_run` switch; the tag must be on `main`; with three secrets (`DEPLOY_HOST`, `DEPLOY_SSH_KEY`, `DEPLOY_KNOWN_HOSTS`) it runs the same `update_arvan.sh --yes --backup --verify` as the `deploy` user and finally requires `/api/health` to report the tag's version. No push ever deploys. Server prerequisite: `sudoers.d/nobi-deploy` for that one script only. `docs/analysis/shadow-backfill-2026-11-08-soak.md`: three-day soak re-read — 799 LONGs / 174 episodes (~58 per day); the positive live 24h is entirely the ONEIRT pump (305→640); without ONE, H1 R̄ −0.40.
- **ADR-0053 — readiness for an FX shock, a connectivity cut and a restart:** (1) new `fx-shock` regime in `regime.py` — `|premium| ≥ 6 %` (`NBX_REGIME_FX_PREMIUM_PCT`) or `|USDTIRT 24h change| ≥ 3 %` (`NBX_REGIME_FX_MOVE_24H_PCT`), checked before breadth and treated like `risk-off` in `apply`; default mode is still `shadow` (recording only). (2) A `fallback` FA profile no longer carries weight in the composite: `fa_weighted:false`, basis `ta+liq`; the number stays for display, vetoes still apply. (3) **Fix:** a manual kill switch was lost on restart; `halted/halt_reasons` are now persisted in `paper_state.json` and restored into both the broker and the risk engine; `paper_halt/resume` save immediately. Tests: `test_regime.py` (+2), `test_fa_fallback_unweighted.py`, `test_halt_survives_restart.py`. The 12 Nov decision criteria and "no real money before 17 Nov" are written in the roadmap.
- **`scripts/shadow_backfill.py` (read-only) + `docs/analysis/shadow-backfill-2026-11-07.{md,en.md}`:** re-scores the ADR-0051 arms (B/D), a TA-only arm and two baselines (all rows, live EXIT) over the existing journal and takes 1h/4h/24h forward returns from the journal's own price series (per price contract so the rial→toman seam cannot fake a return; ±20 min; |return| > 50 % dropped). Twelve-day result: no arm beats the baseline (live LONG 24h −2.27 % vs −1.35 % for all rows), D_comp ≈ live, B less bad, and 88 % of k=2 stops would have survived k=3 but their 24h return is −2.75 %. The shadow-layer decision date is pulled from 24 to **12 November** (roadmap). Test `test_shadow_backfill.py`. `--since/--until` to compare windows (e.g. post-deploy or the holdout). No behaviour change.
- **External review — round two:** version bumped to 2.5.1 and the AGENTS rule made realistic (one bump at the start of each release cycle; later commits accumulate under the same heading; the tag goes on the cycle's last commit). The review archive note was corrected: **40 was right** — the universe cache holds 60 symbols but the scan scores the top 40; that number is now the explicit constant `SCAN_TOP`. `docs/analysis/universe-churn-2026-11-07.md`: a query on the journal shows the count is fixed (40) but membership is not — only 17 symbols in ≥90 % of cycles, 79 transient ones, and transient LONGs at H1 R̄ −0.148 vs −0.089 for the core; input to the 24 Nov decision, no behaviour change. **`lucide` left the CDN:** the 13 missing icons were added to the inline set and `test_inline_icons.py` keeps it complete; no icon script is loaded from outside any more (the only remaining external script is `lightweight-charts@4.2.0`, with a local fallback). **windows (advisory) is no longer always red:** two persistent Windows-only failures fixed (a temp directory name with illegal characters in `test_build_info`; the 0o640 permission test, meaningless on Windows, now skips). `test_git_exec_bits.py` derives its list from every tracked file with a shebang (45 files, all 100755 now).
- **External review of 7 Nov (`docs/analysis/external-review-2026-11-07.en.md`) — the "this week" items:** fixed the four mypy errors that ADR-0051/0052 introduced in two test files and that turned CI on `main` red. The script exec bits — whose "restored" claim in ADR-0052 was wrong (the restore read a `HEAD` that was already empty) — are now recorded in the git index (`git update-index --chmod=+x`; 12 files incl. `update_arvan.sh`, `deploy_arvan.sh`, the install helpers), and a new `test_git_exec_bits.py` asks `git ls-files -s` instead of `os.stat`, so a local `chmod` cannot silence it. Docs aligned: `README.md` (52 ADRs, not 20), `server/README.md` rewritten (the real flat layout instead of the `src/…` package that was never built), the `nbx-core.js` header no longer claims "100% standalone". A decision date for the three shadow layers (regime, stop geometry, weight arms) is now written in the roadmap: **24 November 2026**. No behaviour change.
- **Approval queue — why it is empty:** "filtered" cards with `execution-rr-too-low` now carry a plain-language line: stop distance from the plan price, how far the real fill sits above the plan, and the maximum that keeps `R:R ≥ 1.5` (20 % of the stop distance for the default ladder). This was the cause of two days of empty queue: on a calm tape ATR(15m) — and so the 2×ATR stop — shrinks until one ordinary spread pushes execution R:R under the minimum. The gate was right; it just did not explain itself. No threshold changed.
- **ADR-0052 (no behaviour change):** round-trip fee (`2×fees.FEE_PCT` = 0.4 %) in new columns `return_net_pct`, `r_net`, `fee_pct` on `signal_outcomes` and `signal_shadow_outcomes`; historical rows stay NULL and gross numbers are untouched. Frozen holdout in `journal_meta` (`journal.freeze_holdout`, CLI `scripts/journal_holdout.py`; moving it needs `--force` and keeps the previous value). Read-only weekly timer `deploy/nobi-journal-diagnostic.{service,timer}` → `/srv/nobi-data/reports/`. `journal_diagnostic.py`: holdout header, `R̄net` in §3, tolerates a DB without the shadow table. Script exec bits accidentally dropped in `c4a2b73` restored.
- **ADR-0051 (recording only, no production change):** `server/shadow_arms.py` scores three fixed arms (`B_fa_liq` weights 0.3/0.4/0.3, `C_gate` live verdict + regime gate, `D_comp` current weights thresholded on the composite) from the same inputs and records them in `features.shadow_arms`. The resolver fills a separate `signal_shadow_outcomes` table: production LONGs at alternative k (`NBX_SHADOW_RISK_K`, default 3) and shadow-only LONGs at the live and alternative k; `signal_outcomes` and the resolver count are untouched. `journal_diagnostic.py` §5 compares arms on identical bars. `NBX_SHADOW_ARMS=off` disables recording.
- **ADR-0050 (behind flags, no behaviour change):** `server/regime.py` classifies the tape from the same `market_overview()` (`risk-off/neutral/risk-on/unknown`); `NBX_REGIME_GATE` (`off|shadow|enforce`, default `shadow`) records `market_regime`/`regime_gate` on every snapshot, and in `enforce` a LONG in risk-off becomes NEUTRAL capped at 67 like a veto. The stop multiplier (`×2 ATR`), a literal in three modules, is now one setting `NBX_RISK_K` (default 2.0, bounds 1–5) parsed in `risk_engine.parse_risk_k`. The regime is visible in `/api/signals`, `/api/health`, `/api/market/overview`; `journal_diagnostic.py` §3b splits LONG returns by regime. Open note: `nbx-core.js` still shows `×2`.
- `scripts/journal_diagnostic.py` (read-only) + `docs/analysis/journal-diagnostic-2026-11-06.{md,en.md}`: diagnosis of the negative journal IC — the whole universe fell 3.5–4% in the clean window, TA anti-predictive / FA and liquidity positive at 1h, 93% stops at the 24h horizon with a 2×ATR(15m) stop; proposed 2.6.0 actions: market-regime gate, horizon-consistent stop, shadow A/B.
- **Order ticket listed only 6 symbols:** `initTicket()` filled the select once at page load — before `/api/universe` had answered — and stayed on the 6-symbol fallback while the scanner showed 60. It now refills whenever the universe arrives, keeps the user's pick and groups symbols by IRT/USDT.
- **Click feedback:** Tailwind v4 preflight left `cursor: default` on buttons, so nothing looked clickable. Now: pointer on every control, a visible press, a clear disabled state; plus an activity layer (`nbx-activity`): a 2px progress bar at the top and a spinner on the very button that started a request (`aria-busy`, also blocks double clicks) until it completes. Only click-triggered requests count; background polling never lights the bar.
- Native `<select>` popups opened with a light background and light text on desktop, so options were unreadable: `color-scheme: dark` on `html` + meta, explicit `option` colours.
- **Bug fix: the timeframe selector had not rendered since 2026-10-20.** `injectCandleSelector` located its anchor via the chart's `previousElementSibling`; commit `17be1af` wrapped the chart in `<div class="relative">`, the anchor became null and the function returned silently, pinning the dashboard to 15m. It now anchors on `#candleHeader` and a source test guards it.
- **Header:** name and role removed from the mobile header; the user icon opens a menu with "My account" (jumps to the Account tab) and "Sign out"; the loose sign-out button is gone (desktop shows name/role inside the same button). The language switch shows only the inactive language. `user-round`, `circle-user-round`, `log-out`, `search` added to the offline icon set.
- **Mobile package removed (user-facing):** header button, download dialog, `/download/nobitex-mobile.html`, `/download/nobitex-trader-robat.zip` and the `package_bundle` module are gone. A single file opened from `file://` has no API and is an empty dashboard — the "offline" promise was misleading. The service still serves the inlined page (ADR-0019); dropping the artifact itself and a real PWA are a separate ADR.
- **Signal scanner:** symbol search + direction filter (all/long/neutral/exit) above the list; view-only, shows an "n of t" counter; scan and queue untouched.
- Documentation reorganisation: the two external inputs, the comprehensive audit and the review-of-reviews (fa/en) moved into `docs/reviews/`; `docs/reviews/README*.md` added as the single living finding→status→commit matrix; the soak log split into `docs/ops/*/soak-2026-11.md`; roadmap status table rewritten (wrong B1 label fixed); illustrated user guide `docs/user-guide.fa.html`; README and HANDOFF updated.
- `/api/health` now carries `build {commit, commit_full, source}`: the commit the running process started from, read once at start-up from `NBX_BUILD_COMMIT` or `.git/HEAD` (no subprocess) and unaffected by a later checkout on disk; `null` when unknown, never guessed. Answers review P2 ("health proves the version, not the commit"). Visible on production after the soak.
- `scripts/market_archive.py` + `deploy/nobi-market-archive.*` units: an out-of-process raw market archiver (stats + orderbook/all every 5 minutes, gzip, day-level retention) so payload capture starts during the soak without a deploy.
- The stability soak on `capoy.ir` formally started at `2026-11-05T07:19:52Z`; baseline and daily checklist recorded in `docs/five-day-validation.md`.
- `live_evidence_snapshot.py` with `--url http://127.0.0.1` logged in and then got 401 on the host: the production session cookie is `Secure` and is not sent over http. The tool now detects that, logs out, and asks for the HTTPS entry point instead of a bare 401; the five-day guide was corrected. The v2/v3 × User-Agent matrix on the host returned 200 for all four, so the earlier preflight 403 was transient; aligning the probe with the service stays correct, but the agent was not the cause.
- `check_deploy.py` probed the exchange with `/v2/orderbook` and urllib's default User-Agent and got 403 on the host while the service itself was healthy. It now sends the same `/v3` route and the same `TraderBot/...` agent (`NBX_UA` honoured) as the product client, so a failure is about the network rather than the probe.
- `update_arvan.sh --backup` failed on the real host: a `tar` of the live data directory errored while the candle cache was being rewritten, and a raw copy of a SQLite file under write is not a consistent snapshot anyway. It now runs the guide's documented procedure, `state_backup.py` over SQLite's online backup API, for the three databases (paths from `nobi.env`, no cache, no `.env`). The spurious "half-applied" warning caused by the `v` prefix from `git describe` on every healthy install is fixed too; both are tested by executing the lifted bash fragments.

## 2.5.0

- `/api/health` now carries a `price_alerts` block (the ADR-0024 pattern used by `scan_loop`): tick interval, freshness cap, run count, last tick outcome/error, and the durable `sent/failed/pending` split with the oldest pending timestamp. Failed ticks and unconfirmed deliveries are recorded once in the errors tab under `task.price-alerts`, without the Telegram body.
- `scripts/live_evidence_snapshot.py` (ADR-0034) could not work against a real server: the live routes require an operator session and the tool only sent a token. It now logs in with `NBX_SNAPSHOT_USERNAME/PASSWORD`, logs out after reading, and adds scheduler/alert columns to the CSV; the new test runs the real session contract (no credentials, Viewer, Operator).
- FastAPI did not serve `/nbx-alerts.js`, so canonical mode with `NBX_SERVE_INLINE=0` returned 404; the route was added with a regression asserting every external dashboard module is served byte-exact. `ui_smoke_prep.py` inlines the third module too.
- Real price-alert end-to-end (`scripts/price_alerts_e2e_test.py`, 40 checks) with a scratch FastAPI, scratch SQLite, controlled exchange/Telegram and Chromium: three real role logins, 401/403, bell-only CRUD with CSRF, `baseline → armed → crossing → one event`, replay, `sent/failed/pending` with a sender crash after commit, stale/re-baseline, cache-clearing restart reading history from SQLite, zero trading mutations and zero server egress. Added to CI.
- Connected a bilingual A5 bell panel to the existing price/premium API: rule creation, enable/disable, two-step deletion, event history, and manual refresh are available in canonical and standalone builds. Only Owner/Operator opening or refreshing the panel issues GETs; Viewer/anonymous sessions make no alert request, and mutations consume the existing session/CSRF contract.
- Made arming/freshness, observed value/time, crossing, and `sent/failed/pending` delivery explicit. The badge counts enabled rules after a successful read rather than inventing unread state; identity changes invalidate cached data, late replies are discarded, and deleting a rule retains history.
- Added independent DOM and Chromium regressions for access, CSRF, escaping, races, mobile/desktop layout, and standalone parity. The final gate passed 1808 Python tests, 25 JS/DOM suites, Ruff/mypy, and `80 + 56 + 16` layouts. This change creates no Paper/Live order, risk change, or execution-mode change; no deployment or real activation occurred.

## 2.4.0

- Added the A5 backend phase for conditional price/premium alerts under ADR-0049. Owner/Operator can create `above`/`below` rules for any returned market's `last` price or the USDTIRT reference `premium_pct`, enable/disable or delete rules, and read events. Viewer receives no operational access and every mutation requires CSRF.
- The first fresh observation only arms a rule. A trigger requires a false→true crossing; remaining beyond the threshold or replaying a timestamp cannot repeat it. Missing, invalid, future, or stale data disarms the rule and recovery starts with a fresh baseline. Rules/events persist in `journal.db` and the existing backup, while deleting a rule retains event history.
- The scheduler refreshes `/market/stats` only while a rule is enabled and never calls Paper/Live or risk execution paths. A trigger is stored before Telegram delivery; the delivery result carries a bounded reason without an external error body, and failed delivery is not blindly retried. The bell/management UI is a later phase.
- Verified with 1800 Python tests, mypy/Ruff, and API/scheduler/freshness contracts. The MINOR bump reflects a compatible new capability. Production was not deployed and no real order or Live/Auto change occurred.

## 2.3.4

- Applied six patch-level Dependabot updates together: `pydantic 2.14.2` and `pydantic-settings 2.16.2` at runtime, plus `pytest 9.2.0`, `Ruff 0.17.3`, `mypy 2.4.1`, and `ESLint 10.14.0` in the development toolchain. The Pydantic update includes released fixes for two JSON/TypedDict validation advisories; the product API contract is unchanged.
- Compatibility is verified by 1788 Python tests, mypy/Ruff, `pip-audit`, and every JS/DOM suite on Node 24. `pip-audit` reports no known vulnerabilities and `npm audit` has no high/critical failure; five moderate advisories remain in the minimatch development-only dependency chain, and npm's incompatible forced fix was not applied.
- Runtime authentication, risk, trading, Live/Auto, and real-order behavior are unchanged. Production has not been deployed by this release.

## 2.3.3

- The “your role is read-only” notice is no longer conflated with the upstream-health banner. Previously `upShow(false)` hid it after a healthy scan and an upstream error overwrote its text. An independent `roleBanner` now survives both healthy and failed upstream states, while the Owner view is unchanged.
- A new regression executes the production `paintUser` and `upShow` functions for Viewer and Owner in both upstream states. A local authenticated Viewer integration also passed all 21 API/role checks and all 19 real-page UI checks without mutations or JavaScript errors. Verified with 1788 Python tests and every JS/DOM suite on Node 24. This release changes only role presentation; runtime authentication, risk, trading, Live/Auto, and real-order behavior are unchanged.

## 2.3.2

- Fixed the `--verify` traceback in `check_config`: on hosts where `/etc/nobi/nobi.env` is root-only to the service user, even `stat` raises PermissionError. The checker now retains an unknown mode without crashing and consumes the `NBX_*` values explicitly passed by `update_arvan.sh --verify`; without those values it returns a clear SKIP instead of a traceback or a false empty-config report.
- Added regressions reproducing the production 2.3.1 failure for both supplied values and an unreadable file without environment values. Verified with 1788 Python tests; runtime authentication, risk, trading, Live/Auto, and real-order behavior are unchanged.

## 2.3.1

- `check_deploy.py` now checks the configuration sources systemd actually reads: `/etc/nobi/nobi.env` is valid without `server/.env`, the optional override remains supported, and group/other access to secrets is checked. A placeholder empty `.env` is no longer needed to make preflight green.
- The read-access check now probes real anonymous GETs against positions/metrics/risk instead of guessing from the auth mode. `/api/health` remains public for monitoring; 401/403 on sensitive paths is OK and 200 for account data is FAIL. Large health payloads containing the whole symbol-freshness map are read without truncation.
- Expanded Viewer regressions across positions, metrics, risk, Journal, and Signal Evidence. Verified with 1786 Python tests, mypy, Ruff/ESLint, JS parity, and the DOM suites on Node 24; runtime authentication, risk, and trading behavior are unchanged, and this release enables neither Live/Auto nor real orders.

## 2.3.0

- Aligned the Python and JavaScript TA contracts: RMA/RSI/TR/Bollinger/DI/ADX, warm-up, component scores, direction, regime, and risk now have numerical parity and independent regressions. FA gains depth/premium-sensitive caching, provider provenance/freshness, reweighting of available components, and explicit TVL mappings; missing data is no longer fabricated neutral evidence.
- Universe ranking and liquidity scoring now use USD turnover; IRT without valid FX and unknown quote currencies receive no invented USD value. OHLC history above 500 candles is paginated, deduplicated, sorted, and trimmed, and daily H1 no longer collapses into H2.
- Corrected exits across Paper, Journal, and Backtest: gap-through-stop fills at the open, post-TP1 ambiguity is conservative and recorded, TP2 closes the remainder on both sides, and sell-side TP1 PnL is fixed. Journal return/R includes proceeds from both legs, with `hit_tp2` and `exit_reason` retained in evidence.
- Wired daily/weekly realized-loss and consecutive-stop triggers into Paper, order preflight, `/api/risk/state`, Python Backtest, and JS. A halt blocks only new entries while open-position management continues; a regression proves the third stop blocks a fourth otherwise-valid entry.
- The real-order route accepts only preflight backed by a real, fresh, timestamped account snapshot and fails closed with 503 without a provider. Dry runs and ambiguous executions no longer complete promotion evidence. Paper GETs no longer mutate state, and health reports the last probe with age/staleness semantics.
- Backtest now shares the 1.2R/2R default targets with Live/Paper/Journal, makes `fee_pct` configurable and recorded in the hash/report, and fails the gate for zero fees. Best-grid selection uses IS evidence only; reports also carry dataset/engine identity and execution assumptions.
- Portfolio correlates each pair only on that pair's shared timestamps and latest observations; asset volatility uses its own series, so one gapped asset no longer erases every other pair. Benchmark intentionally retains its previous intersection contract.
- Journal and Backtest carry more precise dataset hash/range and engine/config identity; the new outcome-column migration is idempotent. This identity does not replace original-data archival or prove profitability, complete replay, or Live readiness.
- Verified the remediation with 1776 Python tests, mypy, Ruff, ESLint, JS broker/intrabar, and every DOM suite on Node 22; regenerated `nobitex-mobile.html`. The MINOR bump reflects changed risk and trade-outcome behavior. This release does not itself enable Live/Auto or submit real orders.

## 2.2.2

- The approval queue no longer hides candidates refused by the execution preview: a separate “Filtered candidates (not approvable)” section shows the symbol, rank/score, plan entry, execution entry, execution `R:TP2`, minimum `R:R`, refusal reason (sanitized code plus translated label), absolute expiry, and remaining TTL. The section contains no buttons, inputs, links, or approve/reject/edit controls, and its ids never enter the approvable queue or the order-submission path.
- The “no approvable candidate right now” message now points at the filtered section so an empty queue is not mistaken for “no signals were produced”. Missing numbers render as `—` instead of fabricated zeros, and unsafe reason codes fall back to `execution-blocked`.
- Filtered rows repaint expiry and 20-second preview staleness on the queue tick; expired rows are kept visible as expired rather than pruned. Stale asynchronous responses cannot resurrect the section after a newer scan.
- Added `scripts/test_queue_filtered.cjs` to `test:queue`, covering both `index.html` and `nobitex-mobile.html` in Persian/English for non-actionability, absence of controls, missing numbers, hostile reason escaping, expiry, staleness, clearing, and response races.
- This release is diagnostic/UI only: `MIN_RR`, the execution preview, sizing, targets, server behavior, Live/Auto, and real orders are unchanged, and nothing was deployed.

## 2.2.1

- Added a text-only source transfer package under `deploy/transfer-2.2.1/` for operator-controlled server transfer when individual workspace files cannot be downloaded. It carries a base64 source archive, archive checksum, source manifest, and extraction instructions; it contains no live data, env, database, paper state, or private keys.
- Added `deploy/nginx-capoy.ir.conf`, merged from the operator-provided live `capoy.ir` site file: it preserves the upstream/TLS/ACME/log/timeouts, repeats the full `X-Forwarded-*` set in every proxied location, hides upstream security headers, and adds one edge copy with `always`.
- `location = /` and `/assets/` now repeat the full security-header and `proxy_hide_header` sets; dashboard `Cache-Control` is a single `no-store` value and assets are a single `public, max-age=604800, immutable` value. HSTS is added only in the HTTPS block.
- Added structural tests for the capoy.ir-specific config so nginx inheritance, duplicate-header removal, TLS/ACME preservation, and bearer-token non-stripping do not regress. This file is not installed on the server by this release.

## 2.2.0

- A partial exit in the paper broker no longer closes the whole position by mistake: when the order book can only buy/sell part of the open quantity, that fraction settles against its proportional cost basis and fee, and the residual stays open as `PARTIAL`.
- A new `partial` exit event is retained in order history; `remaining_open`, `retained_exit_qty`, recorded PnL, and open risk budget now agree with the quantity actually exited. A full close is recorded only when the residual is zero (or floating-point dust).
- Realized PnL accumulates across multi-stage exits instead of the final stage replacing earlier stages. The `/api/paper/orders` projection and paper metrics recognize `partial` as a retained exit event.
- Regression tests cover thin depth, full depth, sell-side exits, the next evaluation tick, restart, order projection, and metrics.
- The bump to `2.2.0` is due both to the PATCH ceiling on the `2.1.x` line and to the paper exit-accounting behavior change. This release places no real order, changes no Live/Auto mode, and performs no automatic deployment.

## 2.1.10

- Translated non-English code comments and docstrings across Python/JS/HTML/CSS/shell/systemd into English; UI strings, Persian user-facing messages, i18n tables, and Persian test expectations were left unchanged.
- Added English versions of the analysis/review reports (`nobi-review`, `capoy-review`, `capoy-auth-review`, `capoy-owner-probe-guide`, `nobi-desk-queue-review`, `capoy-owner-probe-analysis`) as `*.en.md` files, plus English twins for the technical/fundamental analysis catalogues under `docs/analysis/`.
- Added language switchers and structural parity tests for the translated reports/catalogues, and corrected the stale lint comment that still described code comments as Persian.
- Added a bilingual controlled-deployment checklist for `2.1.10` (`docs/upgrade-2.1.10*.md`) covering backup, env/nginx installation, restart, read-only verification, and rollback, plus a critical-file checksum manifest (`deploy/upgrade-2.1.10.files`). It authorizes no deployment by itself.
- This release makes no runtime behavior change, deployment, real order, or Live/Auto change.

## 2.1.9

- Session/CSRF cookies on public HTTPS deployments no longer depend on nginx header inheritance: `NBX_COOKIE_SECURE=always` keeps both cookies Secure even when the app sees plain HTTP on loopback; unknown values fail closed instead of weakening. `auto` remains for local HTTP development.
- Browser security headers (`X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options`, `Content-Security-Policy: frame-ancestors 'none'`, and HSTS on HTTPS) are applied by both app middleware and the nginx edge; nginx hides the upstream copy so headers are not duplicated. API/docs responses default to `private, no-store`.
- `deploy/nginx.conf` repeats the full `X-Forwarded-*` set in every proxied location, because nginx does not inherit server-level proxy headers into a location that defines its own `proxy_set_header`.
- Fixed `zip() argument 2 is longer than argument 1` on `/api/v1/signal-intelligence/drift/cohorts?mode=global`; dimensionless global mode also no longer emits a phantom empty cohort.
- The approval queue now receives a read-only execution preview from the same paper-broker quote path used at submit: execution price, depth, precision and TP2 geometry with the same `MIN_RR`. Queue reward/risk is now `R:TP2` at the execution entry, not `R:TP1` at the stale plan close.
- Rows whose execution preview is `executable:false` are not offered at scan time and their Approve button is disabled; the execution preview has a 20-second display TTL and the queue tick repaints staleness. Editing levels requests fresh capacity and execution previews with `tp1/tp2`.
- A definite broker refusal after submit retires that candle instead of inviting an immediate retry, while keeping the reason in audit/Orders; unknown outcomes remain locked and are not automatically retried.
- Added regression tests for cookies/headers, nginx, global drift, preview/submit parity, and queue behaviour. This release performs no deployment, real order, or Live/Auto change.

## 2.1.8

- The last piece of noise in the preflight is gone: after `--verify` read the NBX_* values from `/etc/nobi/nobi.env` and passed them along, the checker still opened that file itself and, because the `nobi` user could not, printed "unreadable config file" on an otherwise fully green preflight. When the values arrived through the environment, the note is now suppressed — nothing was missing.
- `NBX_UNIT_ENV` itself starts with `NBX_`, so it counted as "the values were supplied" and silenced the warning on **every** host. It is the path override for that same file, not configuration, and is now excluded.
- The logic moved into `_unreadable_note()` so it can be tested, and the test covers both cases. A first version of the test re-implemented the expression instead of exercising the code; it was removed.
- Measured on a live host: values passed → no warning and no traceback; not passed → the warning is named.
- No data, order, setting, account or Live/Auto path changed.

## 2.1.7

- My own Windows test assumed POSIX again: `chmod(0o000)` does not make a file unreadable on Windows, so the assertion failed. This is the **second time** I made that mistake — 2.1.1 believed it was fixed, two runs went green, and I took that as a lesson learned. It is now guarded with the same `skipif` `test_deploy_tls_order.py` uses.
- 2.1.3's diagnosis of the `ui` job was **wrong**, and it should be said plainly: I called it a slow runner and raised the ceilings 60s->180s and 30s->120s. A later run then timed out *at* 120s — the sidebar opened and never closed. Removing a class in JavaScript is synchronous, so a 120-second wait means the click never reached `closeSide`, not that the box was slow. Raising the number only made the failure four times slower.
- `mobile_header_test.py` now names every sidebar-close attempt as it runs — source, direction, width, and whether it was the button or the overlay. The log previously could not say which case failed, and raising a ceiling blind is the same mistake again. The ceiling is back to 30s.
- Three consecutive local runs passed completely (80 layouts, ~100s each) and **did not reproduce the CI failure**. So this release claims no fix — it claims diagnosability.
- No data, order, setting, account or Live/Auto path changed.

## 2.1.6

- The previous release's patch crashed on a live host: `--verify` runs the checker as the `nobi` user, but `/etc/nobi/nobi.env` was not readable by that user there, and `_read_env_file` died with `PermissionError` — the operator got a traceback instead of a verdict. `deploy_arvan.sh` writes that file 0640 root:nobi, but an older or hardened install at 0600 breaks that, and my assumption was wrong.
- Two fixes: reading the file can no longer be fatal (it degrades to "could not read" and **names** it, deduplicated so it is not repeated per check), and `--verify` reads the `NBX_*` values as root and hands them to the checker through `env` — `sudo` resets the environment but `env`'s arguments survive it, and `_cfg` puts an exported variable above the files, which is systemd's own precedence.
- Both paths were measured: an unreadable file produces no traceback and is named once; passed values turn `token` green with no unreadable line. An earlier attempt used `systemctl show -p Environment`, which could not be verified in an environment with no system bus and was dropped.
- No data, order, setting, account or Live/Auto path changed.

## 2.1.5

- `check_deploy.py` read only `server/.env`, but the service is actually configured from `/etc/nobi/nobi.env` — `deploy/nobi.service` says so outright: "systemd's environment outranks server/.env". On a live host that produced two FAILs, both false. One said the journal was "inside the checkout", when `Path.resolve()` does not need the file to exist and that path was only the *default* — the real file was 40 MB on the attached volume. The other said `NBX_API_TOKEN is empty` when the token was set in the unit file. The app was healthy throughout.
- The fix reads both files in the order systemd resolves them: `server/.env` first, the unit's file on top. `NBX_UNIT_ENV` overrides the path for a non-standard install.
- `update_arvan.sh --verify` is now explicit that it passes no environment: `sudo` resets it, and the checker reads the file itself. A first attempt used `systemctl show -p Environment`, but it could not be verified in the test environment (no system bus) and was not kept.
- Three tests: the unit file is read, it outranks `server/.env`, and its absence is not a failure.
- No data, order, setting, account or Live/Auto path changed; this release repairs a preflight that lied.

## 2.1.4

- A bug in `scripts/update_arvan.sh` that a real install exposed: the "dirty checkout" guard read `git status --porcelain` without splitting it, and `git pull --ff-only` **does not care about untracked files at all** unless the incoming commit would overwrite them. Measured on a scratch clone: a checkout holding `.cache/` and `untracked.txt` fast-forwards cleanly, while a *modified tracked* file aborts the merge with "Please commit your changes or stash them". So the guard was blocking a live install over exactly the thing it exists to protect: the first cache directory a server grows.
- The fix: tracked changes always block (they are the work that would be lost), and an untracked path blocks only when origin's tree already holds it (`cat-file -e`). Untracked leftovers are reported so an operator is not surprised later, but they do not stop the run.
- One behavioural test exercises all three cases against a real repository: `.cache/` alone does not block; a modified tracked file blocks and names the file; an untracked path origin would overwrite blocks too. On the previous guard the test fails with a readable reason.
- The `test_platform_portability` guard proved itself again: it caught `text=True` without `encoding=` in the new test — the same Windows failure seen earlier.
- No data, order, setting, account or Live/Auto path changed; this release stops the update script from swallowing real work.

## 2.1.3

- Three timeout ceilings that a slow Windows runner was exceeding, each backed by a measurement rather than a guess: `probe_live.py`'s wait for the `/auth/login` reply and for the login gate to clear went 60s -> 180s (the page it waits for is an 887 KB document plus a fresh scan); `mobile_header_test.py`'s sidebar transform, previously on Playwright's 30s default, is now an explicit 120s; and the `node -e` subprocess in `test_execution_plan.py` went 30s -> 180s, because that same test takes 1.16s on the Linux runner and exceeded 30s on Windows — a 26x outlier that is node.EXE startup on a freshly provisioned runner, not the arithmetic.
- The evidence that these are flaky rather than a regression is recorded in the code: two consecutive runs of one commit stalled at **two different points**, the third run of the same commit was green, and every one of the 68 measured layout values in the failing run was correct.
- No data, order, setting, account or Live/Auto path changed; this release only aligns the ceilings with what was actually measured.

## 2.1.2

- A bug a real install's data exposed: `counts()` in `gate_ledger` built its `ready` flag from the two thresholds alone and **never filtered `UNKNOWN_CODES`**. That install held 16,413 rows over 6 days, 11,144 of them `no-book` and the rest `ok` — zero `spread-wide`, zero `book-thin`. `no-book` means "no order book was read", which is "this row could not be judged": not a block, and not evidence for or against one. `ready` is now True only for `MEASURABLE` codes, and `judgeable` says why not.
- The dashboard was wrong the same way: it displayed whichever code had the most verdicts, which is exactly the unjudgeable one. It now filters on `judgeable` first, and when the ledger holds nothing but unjudgeable rows it says so instead of "evidence collected".
- Two tests reproduce that real ledger's exact shape. Both go red on the old code (`assert True is False`), so this is a bug, not a hypothesis.
- `assets/css/tailwind.css` was rebuilt and came out untouched — confirming this change added no new class to the markup.
- No data, order, setting, account or Live/Auto path changed; this release repairs a lie in a report.

## 2.1.1

- Five real failures in the advisory Windows job, all from tests I had written that assumed POSIX. `test_the_script_is_executable` checks the exec bit, which git does not carry on Windows; three others run `bash`, which Windows does not have (one of them also died with a `UnicodeDecodeError` in the output reader thread). All five are now guarded with the same `skipif` `test_deploy_tls_order.py` already uses. Measured with `bash` removed from PATH: 57 pass, 4 skip.
- The evidence for the transient `ui` redness is recorded too: two consecutive runs of one commit stalled at **two different points** (`probe_live.py:498` and `mobile_header_test.py:99`), every one of the 68 measured layout values was correct, and the third run of the same commit was green. So it is flaky, not a regression — but the 60s login wait and the 30s sidebar wait no longer have room.
- No data, order, setting, account or Live/Auto path changed; this release repairs tests.

## 2.1.0

- A real bug in `scripts/update_arvan.sh`, surfaced by a run against a live host: the service-existence check used `grep -q` inside a pipeline, and under `set -o pipefail` that means exit **141 (SIGPIPE)** — `grep -q` exits the moment it matches, the writer upstream dies, and `pipefail` promotes the 141 to the pipeline's status. The result: **a unit that exists was reported as missing.** It now asks `systemctl show <unit> -p Id --value` — no pipeline, and non-zero when systemd does not know the unit. That is the same call the successful 2.0.3 upgrade tool used; the pattern was learned from it.
- The second finding, also from the live host: the checkout was at `origin/main` but the service was still serving 2.0.3, having never been restarted — and the script said "already up to date" and exited 0. That answer is true and useless. The early exit is now conditional on the service agreeing with the checkout; when it does not, the update path continues and says what is actually needed.
- Two regression tests: no executable `grep -q` remains, and the stale-service case no longer reports "up to date". Both were measured against fake `systemctl` output with 3000 units and nobi last, because the bug only appears with large output.
- No data, order, setting, account or Live/Auto path changed; this release repairs one script.

## 2.0.10

- `scripts/update_arvan.sh` no longer answers a missing service with "is this the right host?". The message was true and useless: the operator has three things they can act on — the unit is named something else, it is not installed, or this is the wrong host — and it distinguished none of them. The check now looks in three places: unit files, loaded units, and the file in `UNIT_DIR`, because `list-unit-files` alone misses a unit installed as a symlink or loaded at runtime. When nothing matches, it prints the units that *do* look like nobi so the name can be passed as `SERVICE=<name>` rather than guessed at.
- Two new tests for it, and both branches measured against fake `systemctl` output: a host whose unit is `nobitrader.service` gets it named and the override suggested, and a host with nothing nobi-like gets the diagnostic pair. The override itself was run end to end.
- No data, order, setting, account or Live/Auto path changed; this release is a better error message.

## 2.0.9

- `scripts/update_arvan.sh` is added: the manual update path on the server. The installer leaves three commands in the guide; this script is those three commands plus the things a human forgets. The most important one: **the installed systemd unit does not update with `git pull`** — the running unit is the copy in /etc, not the one in the checkout, so a hardening change to `deploy/nobi.service` never reached a deployed host. The script compares both before the restart and installs if they differ. The other three guards each came from a measured run: a dirty checkout is refused (`pull --ff-only` breaks on one anyway), local commits are counted (`--reset` silently discarded a local commit, because `status --porcelain` only sees uncommitted work), and if the service does not come back the rollback command is printed with the previous SHA. Flags: `--check` (look only), `--yes`, `--reset` (fork/branch), `--backup`, `--verify`, `--public URL`. `/etc/nobi/nobi.env` is never written, the data directory is untouched, and no firewall is opened.
- 19 new tests (text checks plus `bash -n`) cover the guards, including that no line writes to the env file and that `git clean` cannot delete the data. The script itself was run against fake `sudo`/`systemctl`/`curl` on PATH and every path measured: `--check` unchanged, a full update, already-current, dirty tree, diverged history, `--reset`, and a service that does not come back with the rollback message.
- `docs/deploy-arvan.md` §۱۰ and `docs/deploy-arvan-cloud.md` §۱۳ both point at the script and explain why the "root-owned templates" step is no longer manual.
- No data, order, setting, account or Live/Auto path changed; this release is one command-line tool.

## 2.0.8

- A defect that the measurement itself exposed, now fixed: `--resolve` showed the first eight candidates and hid the rest. When `WBTC` was resolved, the search returned 25 rows — the first 24 are wrapped derivatives (`instadapp-wbtc`, `cWBTC`, `aave-wbtc`, …) and the coin Nobitex means, `wrapped-bitcoin`, is **row 14**. The correct answer was not on screen. Worse: the id a reader expects, `wbtc`, returns **HTTP 404** from `/coins/wbtc`; CoinGecko renamed the coin to `wrapped-bitcoin`, so even the "obvious" id is wrong. The eight-row limit was removed rather than warned about, because a warning can be scrolled past. A new test builds exactly that case: 25 candidates with the right answer at row 14.
- Three unmapped symbols closed, each one a human decision rather than the script's: `DOGS` → `dogs-2` (the first row was `cat-in-a-dogs-world`, a cat), `NOT` → `notcoin`, `WBTC` → `wrapped-bitcoin`. Mapped base assets 51 → **54**. `--check` returns 0 for all three, and the registry took only those three lines — the rest of the diff is sorting, because the file was not sorted before and the atomic write sorts keys.
- ADR-0025 now records this failure, as the reason "every candidate" is load-bearing and "never guess" is a contract rather than a slogan.

## 2.0.7

- `scripts/resolve_fa.py` is added: the offline half of deciding a symbol mapping. `fa_engine` needs a CoinGecko id for every base asset, and a market with no id is skipped — its score is built from five neutral values of 50 plus one global Fear & Greed reading, honestly reported as `profile: "none"`, but with no measurement in it at all. ADR-0025 refused to close that gap during a scan, because 2,626 of 17,425 symbols (15%) match more than one coin. This script closes it offline: `--check` (no network) says which market is unmapped, `--resolve` prints every candidate with its id, name, symbol and market-cap rank and **chooses none of them**, and `--add` writes only after a human has decided. Measured against the live API while writing this: `DOGS` returns seventeen candidates and the first is `cat-in-a-dogs-world` — a cat; `dogs-2` is the second row. The script never runs from the dashboard: `fa_engine` reads the registry, never this. 36 offline tests (network stubbed) cover the paths, including refusing to overwrite an existing mapping without `--force` and the registry surviving a half-finished write.
- Three stale figures in the living documents were corrected, and each now has a test so it cannot go stale again: the panel count (45 instead of 44, in both READMEs, the testing guide, the Windows guide and ADR-0016 — 13 places), the CI job count ("three jobs" instead of four, because the advisory Windows job had not been added to the sentence), and the test count (the "591 passed" line, removed because the suite had reached 1460 and any number would go stale again).
- Two references to scripts that had never existed were removed: `preflight_arvan.sh` in `docs/deploy-arvan.md`, and `scripts/resolve_fa.py` in ADR-0025 — the latter now exists, the former does not and the removal stands.
- No data, order, setting, account or Live/Auto path changed; this release is one command-line tool and a documentation fix.

## 2.0.6

- The "no panel stays blank" contract in `probe_live.py` is now actually enforced: a panel with no meaningful content no longer sits behind an em-dash but says why. Two panels that used to come up empty — paper profit factor (`kPf`) and performance statistics (`pHit`) — now state the not-recorded condition, and `rkAtr`, which has no element with that id in the page, was removed from the probe's list. The result: the probe checks **44 panels**, not 45.
- The panel count is no longer hardcoded in a step name. The name said "45 panels" while the probe verified 44 — an inconsistency left behind when `rkAtr` was removed in `0bc4d3d` without renaming the step. The step is now just `every panel explains itself`, and `probe_live.py --json probe-panels.json` writes structured output; the next step, with `if: always()`, publishes the real panel count, the API cross-checks and the list of broken panels to `$GITHUB_STEP_SUMMARY`. There is no number left to go stale.
- The probe's login wait now tells refusal apart from slowness. Run 183 went red on `#authGate` with a `TimeoutError`: a successful login calls `location.reload()`, and re-reading an 887 KB page on a loaded CI runner takes longer than 10 seconds — so "credentials refused" was indistinguishable from "the runner is slow". The probe now waits for the `/auth/login` reply first: a non-200 is reported immediately with the server's own detail, and the gate then gets 60 seconds, quoting the page's `#authMsg` if it is still up. Both paths were exercised locally.
- The regressions that the phase 1–13 test files themselves introduced were repaired (`f3f5d96`), and the development dependencies were refreshed: playwright 1.64.1, pydantic-settings 2.16.1, pytest 9.1.1, pyarrow 26.0.0, websockets 17.3.
- No data, order, real setting, account, execution policy or Live/Auto path changed; this release only fixes the probe tooling, the CI structure and the version number.

## 2.0.5

- CI red fixes: the two shadow-gate tests (ledger and prefetch) no longer depend on the exact number of spaces before the `except` comment in `server/main.py`; they match the guard's shape, so reformatting the file can no longer turn them red. The portability test now reads and writes the files in two test modules with `encoding="utf-8"` (cp1252 on Windows raised), and the execution-mode load test no longer counts the error log's own journal write as a retry — it failed only in a full-suite run, never alone.
- In the Performance report, when a read succeeds but no horizon has resolved yet, the hit-rate KPI now says "Performance data not recorded" instead of a bare em-dash: the same "no panel stays blank" contract `probe_live.py` checks. The phase 9 regression test covers that state too, and the standalone mobile build is regenerated from the same source.
- The Python floor now matches what actually installs: `numpy==2.5.4` publishes `Requires-Python >=3.12`, so the deploy preflight (`check_deploy.py`) and the Windows/cloud docs no longer accept 3.11. A new test keeps the two in step, and the ruff/mypy targets are 3.12 too. Version references in `AGENTS.md`, `SECURITY.md` and the release examples now say 2.0.5. The advisory Windows job also publishes every failing test name as a check annotation, so its red X is no longer anonymous. That is what surfaced this one: the read-only-journal test created a file whose name contained `?`, which Windows does not allow; that case is now skipped there with a reason, while the space and `#` cases still run everywhere. The mobile-header layout test now prints every case with its measured widths, so an intermittent failure there is traceable.
- No data, order, real setting, account or Live/Auto path changed; this release only fixes tests, one empty UI state, the Python floor and the release number.

## 2.0.4

- Twelfth reviewed-page fixes: on Overview, the Market State card separates ticker snapshot time from browser receipt time, reports ticker and selected-timeframe signal-mix age/staleness, refuses boolean/non-finite/negative-volume or late responses, and clears stale renders on error or invalid payloads. The capital-allocation donut hides zero-share arcs so 100% cash cannot render a false altcoin dot and refuses USD allocation when a valid USDT/IRT conversion rate is unavailable. The open-positions count badge and read-only paper-book refresh button now state their actual behaviour. Users/My Account and execution/account/server policies are unchanged.

- Eleventh reviewed-page fixes: additive read-only Signal Intelligence view shares filters and a read transaction across summary/cohorts/rows. Opt-in export declares actual scope, cap/truncation and read time without changing the default legacy export or removing audit. Selection changes invalidate evidence/export and late responses are refused. as_of bounds issuance, not historical outcomes. Gross model, count threshold 30 and independence caveats remain; invalid/N/A model observations are excluded from metrics, not rewritten. Users/My Account and execution/account/server policies are unchanged.

- Tenth reviewed-page fixes: consistent Error Log snapshot rows/counts with unpersisted-memory merge, explicit storage/scope, scoped export and stale-response/invalid-diagnostic refusal. Self-test verifies a unique SQLite marker, not ID collision; failed clear preserves memory evidence. Strengthen bounded best-effort structured/read-time redaction; journal diagnostics no longer evaluates/writes Stage. No real logs or history cleared/rewritten.

- Ninth reviewed-page fixes: distinguish failed/empty/server-required Performance reads and suppress stale responses; preserve NEUTRAL/EXIT and LONG-model N/A; expose per-horizon provenance, numeric calibration with n, and family/MSI/benchmark limitations. No-loss PF is JSON-safe and labeled as sample-infinite. Stage GET reads recorded state without evaluation or writes; the UI requires the paired summary capability before issuing Stage requests, so legacy mutating servers are not probed; the legacy policy is unchanged and an independently scheduled evaluator remains pending. Correct early modeled exit candle labels for new outcomes only, not historical rows or PnL. Users/My Account, baselines, weights and Live are unchanged.

- First reviewed-page fixes: separate effective/managed/default Settings values and submit edits only; reject controls with a shared loader/writer allowlist; make path probes non-creating; use effective backup paths, private archives and missing/empty-source refusal.
- Block online restore. CLI restore requires offline attestation and explicit destination paths, refuses SQLite sidecars and rolls back ordinary intermediate failures. It is not cross-DB crash atomicity or automatic writer shutdown.
- Release wizard locks on every path; show unknown instead of stale success/green zero for Settings/Error Log failures; escape Settings and error-source summary text and hide connection URLs; separate drift/cohort targets and remove duplicate Secrets.
- Protect journal evidence: top60 cannot authorize automatic VOID; suspend automatic retirement pending an authoritative lifecycle feed, without rewriting history. Retry execution-mode loading after an initial failure.
- Users/My account are excluded. No real configuration/order/Live/Auto/five-day test changes. Local uncommitted work only; version bump, publication and installation remain separate.

- Second reviewed-page fixes: failed server paper/risk reads no longer silently substitute the browser account; local provenance and unknown states are explicit. Label equity change since book start and retained exit-event PF truthfully; use actual initial-stop distance for R, the reported heat cap, and the full open-position count rather than a display slice.
- Avoid PF division by zero on break-even exits; expose undefined/capped PF without rewriting PnL/history. Signal Intelligence separates non-LONG/invalid-input observations from pending/due, explains nominal horizons, the count-only threshold, gross modeling and filter/export scope. Drift errors are not empty-run success; clear stale exports/rendering and suppress obsolete async responses. Canonical detail is flat; add defensive legacy-envelope compatibility, validation and escaping without changing the server contract.

- Third reviewed-page fixes: preserve rejected attempts independently of related position state; separate entry fills, retained exit events and model-reported remaining quantity. Remove arbitrary legacy-position matching; expose unknown/truncated-history scope, exit details, side-normalized adverse slippage, read time, refresh/failure state and escaping without repairing accounts.
- Manual submission is locally single-flight; missing responses mean unknown outcome, not proven non-placement, with no automatic retry. Record one local outcome instead of optimistic/duplicate success; preserve drafts and invalidate stale risk previews. Disable unsupported Market and make unsent TP1 explicitly read-only pending a full target contract. Use only prefills the ticket; owner/CSRF/preflight/Live policies remain unchanged.

- Phase 4: queue countdown patches deadline text only. Valid, unchanged signal identities retain edited nodes, incomplete numeric input, focus and selection through refresh; changed signal/timeframe or expiry cannot inherit the old draft/whatif. Local dismissal/success follows symbol+timeframe+candle, not a permanent symbol blacklist.
- Queue whatif is capacity-only; malformed responses no longer manufacture green zero risk. Same-candle in-flight and unknown-outcome locks survive refresh/material revisions on this page, within the proposal lifetime; this is neither durable idempotency nor resolution of uncertain submissions. Rejection audit is local only. Backend TTL/policy, owner/CSRF, caps and final gates remain unchanged. Standalone rebuilt; 516 offline checks cover both artifacts and languages.

- Phase 5, Risk & Controls: replace independent ATR/guessed-FX sizing and fixed below-25% tick with the server-sized plan, explicit units and no final-acceptance guarantee. Malformed, blocked or obsolete reads cannot retain valid-looking sizes. Missing caps/halt/feed values are neutral/unknown; raw engine P&L is not a reconciled day ledger or an automatic daily-stop guarantee.
- Halt/resume success requires a valid acknowledgement. Single-flight and unknown-result guards require explicit state reread; old polling cannot overwrite newer control results. Cancel/flatten remain unsupported with flatten disabled; scope is new-entry Paper halt, with no restart-persistence guarantee. Backend, unit conversion, strategy and real account unchanged. 1144 new offline UI checks and 234 selected private Python tests pass.

- Phase 6, Fundamentals: reuse complete scan FA snapshots; request only missing details within the existing six-call budget. Distinguish not-requested, failed, unmapped, static, cached and receipt-unverified records without calling unrequested rows provider failures. Covered-sample mean excludes unmapped defaults and scan-only numbers; bar and denominator agree. Veto symbols/replies and reason instances have separate counts.
- Show-all and language redraw do not refetch FA; obsolete scan/timeframe replies cannot repaint current data. Server live/fresh labels are not independent receipt evidence; premium uses the BTC cross reference and page receive time is not source observation age. Unconnected event feed is explicit. FA model/cache, vetoes, registry, weights, units and real account remain unchanged. 500 new JS checks and 256 selected private Python tests pass.

- Phase seven, Backtest Lab: settle each terminal curve point to cash/PnL, seed server MDD from initial capital and retain real zero endpoints. The experimental browser engine reconciles already-paid entry costs and EOD exit fees/slippage, then computes chained MDD over full internal curves before display truncation; entry rules, quantities and raw stop/target levels are unchanged.
- New runs gain distinct run IDs, collision-resistant same-second filenames, generation time and effective base settings. The legacy parameter hash is explicitly not complete run/dataset identity. History/gate readers share the writer's effective directory. Redraw retains freshness envelopes and generation time, names missing age metadata, avoids new-run notifications and separates trade timestamps from prices.
- Backend failure/malformed replies no longer silently invoke a different local execution model; explicit standalone mode remains experimental and labeled. Grid now transmits bars; other Grid/Multi form-contract differences, same-window winner selection and three preliminary checks are disclosed. Correct generic timeframe and factor-one clamp labels; disclose rather than repair the A/B formula/full-history factor-selection limitation. Users/My Account, live strategy, auth, TTL, units and real operations remain untouched.
- The expanded phase-seven icon gate exposed the earlier FA-row icon omission; restore the local logo only. Its structural assertion now checks the helper/size rather than the loop-variable name; update the older missing-age assertion to explicit unknown.

- Phase eight, Signals Explorer: align liquidity labels with the existing 24-hour turnover proxy. Per-row FA provenance and whole-snapshot coverage distinguish reported server/cache/static/unmapped/number-only/absent/mismatched inputs; backend fallback is not necessarily static. Weights, order and directions are unchanged.
- Separate page receipt, server-reported cache age and candle freshness. Read the polling preference used by the scheduler instead of fixed two minutes; name snapshot/selection timeframe drift and missing metadata. Make shadow unknowns, book coverage and overlapping stale-book counts visible; zero objections is not order approval. Empty/failed scans do not validate old evidence or establish an all-market outage.
- Signals sparklines are neutral and use only timeframe-keyed cache; missing prices do not become zero and bare-symbol cache cannot stand in for selected-timeframe data. Show-all retains missing-candle prefetch, without FA/score recomputation. Backend models/caps/TTL, real operations and Users/My Account are unchanged.

- Phase 13, Risk audit page: opt-in audit scope (`/api/audit?scope=all|control|preview`) reads from readonly SQLite within a transaction; the legacy default path without scope is preserved. `control` excludes only the two known preview actions (`risk.whatif`, `portfolio.allocate`); remaining events are not necessarily control actions. Output includes `ok, events, counts, n, total, limit, action, scope, days`. Audit failure is distinguished from empty; notify failure is distinguished from not-configured. Actor/client are displayed with escaping. Telegram `configured` does not mean delivery; standalone mode has a distinct message. The cap label is per-order nominal cap (not cumulative symbol). Audit data is cleared on identity/permission/language change and stale late replies are rejected. 12 VM checks and 40 JSDOM checks (phase 13) passed. Users/My Account out of scope. No settings/account/server/Live/Auto changes.

## 2.0.3

- Fix Paper plan acceptance after execution-price drift. Validate finite, positive, ordered stops/targets against the precision-rounded fill using signed distances: `stop < entry < tp1 <= tp2` for buys, reversed for sells. A target behind entry must not become a reward through an absolute value.
- Recheck the existing `MIN_RR=1.5` policy using TP2 and the final execution price, not the queue card's TP1. Tolerance only covers floating-point boundary noise. This PATCH corrects faulty behavior without introducing a strategy or threshold change; fees remain modelled separately.
- Persist `execution-plan-invalid` / `execution-rr-too-low` rejections with submitted levels and ratio diagnostics before mutating positions, cash or reserved risk. Never re-anchor targets to make an order pass. QUEUE requires all three explicit levels; missing/null levels cannot silently become defaults, and zero/NaN/Inf are invalid.
- Apply the same signed-geometry and RR guard to the browser broker, with deterministic Python/JavaScript parity coverage. Preserve each broker's existing omitted-level defaults for non-QUEUE orders; an invalid combination with a custom stop is rejected.
- Cover slippage crossing TP1, degraded TP2 RR, boundaries, valid TP1 at 1.2R, durable rejection, unchanged existing positions and a synthetic offline exit lifecycle. Independent gate-test fixtures now supply valid explicit TP2 levels. Preserve the original captured book unchanged: consistent units alone do not guarantee execution-price plan validity.
- Do not rewrite, delete or automatically close existing positions/history on load. Risk caps, scans, semi/Auto, Live and exit rules are unchanged. No formal five-day start or Live authorization; publication and installation are separate steps.

## 2.0.2

- Moved the connection badge and its details from a floating bottom-corner overlay into an in-flow disclosure above the main content. Expanded details reserve their own space instead of covering sidebar links or page content; the panel has an opaque background and supports RTL/LTR and mobile layouts.
- Preserved disclosure state and button focus across connection refreshes; added keyboard/Escape and `aria-expanded` support. Explicitly distinguished the last page update from the independent background server scan.
- Added offline browser regression coverage for source and standalone builds, widths 320–1920, short viewports, both directions, sidebar overlap, keyboard access, and long/untrusted strings. Trading behavior, scanning, APIs, caps, Live/Auto and account data are unchanged.
- Isolated the POSIX-absence simulation from the unrelated, newly auto-loaded `platformdirs` pytest plugin. Its Linux backend selection in a simulated environment must not masquerade as a Windows failure; all project modules still collect and helper assertions still run with those POSIX calls removed.

## 2.0.1

- Separate REST UDF Toman prices from raw Rial book/stats; add explicit UDF override and a versioned cache namespace without deleting/rescaling legacy data.
- Rebuild portfolio heat from restored open legs; reserve remaining entry risk proportionally after partial exits without releasing extra budget on stop moves. Historical entry risk remains intact for R-multiples.
- Report final capped risk separately from its allocation budget; avoid applying notional/heat reductions twice and preserve sub-cent USDT price precision.
- Normalize derived IRT reference candles to Toman while preserving reference-only promotion fences.
- Add a journal price contract and qualified-evidence view: preserve/export legacy IRT records, but do not resolve or score them against the new contract. Quality, MSI and drift consumers exclude unknown-scale IRT history; unchanged legacy USDT remains eligible.
- Persist numeric Paper rejection diagnostics for new events; never fabricate missing historical inputs.
- Risk caps, concurrency, Live/Auto, manual defaults and queue deadlines remain unchanged. No formal five-day start or Live authorization.
- Normalize raw IRT options price ticks from Rial to internal Toman exactly once, independently of the book override; preserve raw metadata, reject invalid ticks and use decimal half-up rounding consistently in Python and JavaScript (including `1.005 → 1.01`).
- Correct the WS candle default to Toman using the user’s 2026-10-28 public same-bar capture: DOGEIRT WS/REST OHLCV matches exactly without another division by ten; BTCUSDT stays unchanged. Preserve the raw fixture with a SHA256 regression test. Evidence covers those two 15m markets, not every channel or live execution. Keep an independent alternate-source `NBX_WS_CANDLE_PRICE_UNIT` override and observable invalid/mismatched-candle guards that preserve REST without guessing a scale.
- Document a code-and-state compatible upgrade/rollback plan and add two offline rehearsals for schema and Paper/.bak restoration while preserving post-upgrade snapshots. These are not systemd deployment tests. Run tick/rounding parity in Release validation as well as CI.

## 2.0.0

> Bounded closed-bar approvals and browser-independent validation setup.

- **QUEUE contract change:** plans explicitly request server approval context;
  QUEUE submissions require its timeframe and signal key. Old tabs must reload.
  Regular previews/manual tickets keep their existing request contract. Major
  version follows the incompatible approval contract and the documented MINOR
  ceiling (1.10.x); this is not a Live-trading enablement.
- Use the exact scan's closed source candle, not chart-cache time: validity ends
  at `source_open + 2*timeframe`, one execution candle after close. Refresh cannot
  renew it. Missing, unfinished, invalid, stale or changed sources fail closed.
- Recheck mode, signal and deadline server-side before broker work AND after
  book/FX awaits, immediately before account mutation. Stable persisted
  clientOrderId prevents repeat/concurrent approvals of a source bar, including
  after reload. Existing risk caps, Live settings and state schema are unchanged.
- Exclude unfinished candles before scanning; formulas are unchanged but rankings
  may differ when the prior input included a forming bar. Journal timestamps now
  use the same scored bar instead of another candle fetch.
- Display backend score/time and a server-relative elapsed-time countdown that
  catches up after suspended tabs. Health/plan responses are not cacheable.
- Add scheduled-scan count/freshness telemetry and a separately opted-in,
  backup/rollback-tested systemd helper for 300-second scans on 15m. The default
  remains off; the helper does not change modes or begin the formal five-day test.
- Correct the old integration fixture's milliseconds/seconds mistake and test
  closed/open bars, stale clocks, browser skew, expiry races, duplicate approvals,
  strict timeframe provenance and read-only evidence checks.

## 1.10.4

> Fix approval-queue updates and diagnostics, and the reported error-log issues.

- Refresh Desk approval proposals on the backend's actual `nbx:scan` event;
  load execution mode before picking candidates and ignore stale async replies.
  Pass the active timeframe to plan/edit previews; show queue timeframe and
  rejection reasons. Keep the five-plan budget, LONG/semi filtering, dismissal,
  expiry and order-submission rules. Add offline queue tests to CI and Release.

- Fix `already.remove is not a function` when closing journal signal details;
  add DOM tests for open/close/reopen, switching, caching and delegated clicks.
- Bound repeated known history-refusal warnings in scan/baseline by operation,
  symbol and timeframe: retain the first warning and a 15-minute repeat count.
  Successful retrieval resets the episode; outages and other errors remain visible.
- Add allowlisted public endpoint/symbol/resolution and HTTP status to client
  diagnostics, without adding full URLs, headers or response bodies to its log.
  A 403 remains an error; these fields do not establish its ultimate cause.
- Test bounded logging, diagnostic privacy and unchanged scan results. Existing
  error-log history is retained; no trading logic or Live-mode changes.

## 1.10.3

> Fix mobile horizontal overflow and the partially visible closed sidebar after sign-in.

- Allow authenticated header controls (account name, role and logout) to wrap
  on mobile without hiding or removing controls. Previously the single-row
  header exceeded the viewport; mobile RTL document scrolling exposed part of
  the closed drawer, and clicking close did not repair that document offset.
  The preview fix was confirmed on the reporting user's phone.
- Add `scripts/mobile_header_test.py` to the UI CI job: 80 offline browser cases
  cover source and standalone, ten widths from 320 to 1440, RTL/LTR, and short/long
  account labels. Check document/header overflow, horizontal offset, and drawer
  close via its button and overlay. Account controls are DOM fixtures, not
  authentication/API tests. The test reproduces the failure on the previous code.
- Correct the Arvancloud guide's preflight command to run as root: the `nobi`
  user cannot traverse the parent `/etc/nobi` directory.
- No trading logic, order requests or live-mode defaults changed.

## 1.10.2

> Fix the ArvanCloud installer's TLS ordering and add a full deployment runbook.

- `scripts/deploy_arvan.sh` no longer installs the TLS site before obtaining
  a certificate. Up to 1.10.1, `nginx -t` failed on a fresh host with
  `cannot load certificate ... No such file or directory`, and the
  `certbot --nginx` call that ran *after* it was never reached — so `--tls`
  could not work on a first install. The installer now runs
  `certbot certonly --webroot` over a temporary port-80 ACME site first,
  then writes the TLS site and runs `nginx -t` / `reload`.
- An existing certificate is reused, the script stays idempotent, certbot
  failures produce a clear DNS/CDN/firewall message without leaving a
  half-written config, and `--tls` combined with `--no-nginx` warns instead
  of being silently ignored.
- Six regression tests in `server/tests/test_deploy_tls_order.py` pin the
  order, the `certonly --webroot` choice, the port-80 fallback, and bash
  syntax. The `bash -n` check skips on Windows (no POSIX shell);
  the five text-based checks run on every platform.
- Added `docs/deploy-arvan-cloud.md`: a comprehensive ArvanCloud runbook
  (architecture, DNS/firewall, TLS, accounts, verification, backup,
  upgrades, troubleshooting and a checklist), linked from both docs maps
  and from the older `docs/deploy-arvan.md`.

## 1.10.1

> Dependency refresh and compatibility with the current toolchain, following
> the 1.10.0 release.

- Reviewed and merged all ten Dependabot PRs: `actions/checkout`,
  `actions/setup-python` and `actions/setup-node` to v7, `ruff 0.17.2`,
  `uvicorn 0.54.0`, `numpy 2.5.4`, `tenacity 9.2.1`, `eslint 10.13.0`,
  `jsdom 30.1.3` and `pandas 3.1.0`. No open PRs remain.
- CI and Release moved from Node 20 to **Node 24**: jsdom 30 pulls undici 8,
  which needs `zlib.createZstdDecompress` (Node >= 22.22.2). The requirement
  is documented in `CONTRIBUTING.md`.
- `@eslint/js` is now an explicit devDependency (ESLint 10 no longer brings
  it in transitively), and five dead initialisers flagged by the new
  `no-useless-assignment` rule were removed from `index.html`; the standalone
  build was regenerated.
- `ui_smoke_test.js` now bridges jsdom-realm `AbortSignal` objects into a
  Node-realm `AbortController`. Node >= 22's fetch rejects foreign signals
  with an `instanceof` check, silently breaking twenty requests and leaving
  the dashboard half-rendered.
- Added `journal.epoch_seconds()`. pandas 3 infers `datetime64[us]` (or `[s]`)
  where pandas 2 always used `[ns]`, so dividing `int64` by `10**9` produced
  1970 timestamps. It is used in `simulate_long`, `resolve_symbol` and the
  main backfill path, with a cross-unit regression test.
- 1011 Python tests pass on both pandas 3.1.0 and 2.2.3; ruff, mypy,
  pip-audit, npm audit, nine JS gates and the reproducible build are green.

## 1.10.0

> Deployment hardening and the gaps CI could not see.

- The installer's privileged helper moved from `sudo` to a **socket-activated
  root service**; `NoNewPrivileges=yes` and `ProtectSystem=strict` on the web
  unit no longer conflict with the browser installer.
- systemd/nginx templates are now `root:root 0444` outside the checkout and the
  helper validates their owner, mode and content. The domain comes from
  root-owned `/etc/nobi/domain`, not from a request body.
- The two incompatible helper protocols were unified: `/api/operations/*` uses
  the wizard's protocol 1, `apply-config` is retired (410) and `restart` maps to
  `restart-service`.
- Dependencies upgraded (FastAPI 0.162.0, Starlette 1.10.0, Pydantic 2.14.1,
  cryptography 50.0.2, python-dotenv 1.2.4, pyarrow 23.0.1); `pip-audit` is clean.
- `pip-audit`, `npm audit` and Dependabot are CI gates; the Windows job is
  genuinely advisory and workflow permissions are least-privilege.
- The stale committed ZIP was removed; the download route now builds a fresh
  archive from the running checkout (no `.env`, databases or caches).
- Central DOM escaping for server/exchange strings, fixed the IIFE-scoped
  `onclick="scanNow(true)"` retry button, and added `npm run test:escaping`.
- A read budget for expensive endpoints, bounded rate-limit counters, and no
  `Secure`-cookie downgrade via an untrusted `X-Forwarded-Proto` header.
- 500 responses no longer echo exception text; only a `log_id` is returned.
- Dockerfile sets its data paths via `ENV`, compose binds loopback only, the
  manifest has an icon, and `version-check.html` reads the live version.
- `package-lock.json` version/tarball mismatches fixed and gated by
  `npm run test:lock`; versions/docs aligned; `SECURITY.md` and
  `CONTRIBUTING.md` added. Added an **MIT `LICENSE`**.
- Helper tests are now Windows-safe (`os.name != "posix"`, `raising=False`);
  a regression test re-runs the module with POSIX-only attributes removed so
  the Windows job stays green. 1010 tests pass (1009 pass + 1 skip under the
  simulated-Windows run).
- The daemon's `CLI` is now a plain string: `Path("/usr/...")` renders as
  `\usr\...` on Windows and silently changed the helper's fixed argv.
- **End-to-end tested on a real systemd host** (systemd 257 + nginx 1.26):
  `root:nobi 0660` socket, root-service activation, `LISTEN_FDS`, `check`,
  `install-service`, `install-proxy` (with `nginx -t`), `restart-service`,
  `reload-proxy` and `rollback`, all invoked as an unprivileged user.
- Two bugs found by that test were fixed: `rollback` used to fail after a
  **first-ever** install (no backup existed) and silently restored only one of
  the two managed files. It now records `.absent` markers, removes a dangling
  nginx symlink and surfaces the real failure reason. World-writable,
  non-root-owned and symlinked templates, plus a hostile domain file, are all
  rejected.

## 1.9.0

- Added an owner-only, resumable browser server-installation state machine.
- Added non-mutating host preflight for OS, privileges, Python, disk, paths, ports, helper, systemd, and nginx.
- Added a protocol-versioned privileged helper with exact action/argv allowlists, fixed paths, atomic writes, backups, validation, restart/reload, and rollback.
- Added bounded secret-redacted output, mutation locking, confirmation gates, persisted run history, bilingual UI, and security tests.
- Live trading remains disabled/dry-run; the installer does not promote real trading.

## 1.8.0

> Operational hardening for Signal Intelligence drift monitoring.

- An owner-controlled, disabled-by-default 6/12/24-hour scheduler runs one due analysis without replay storms and records failures.
- Persistent schedule state and config inventory expose next/last run, active hashes and baseline/current continuity.
- The scheduler is supervised with the existing server lifecycle and keeps trading behavior unchanged.

## 1.7.0

> Signal Intelligence v1.2 adds immutable, statistically controlled drift evidence.

- Equal non-overlapping baseline/current windows compare outcome, score-distribution and linked pipeline metrics.
- Benjamini–Hochberg correction, unequal-variance expectancy intervals, PSI and explicit minimum samples prevent unsupported alerts.
- Auditable drift runs/findings, append-only review, role-gated execution and a bilingual dashboard panel were added.

## 1.6.8

> Signal Intelligence v1.1 with deterministic Scan→Gate→Signal linkage and auditable statistics.

- Cycles, candidates and normalized multi-cause gate reasons use an idempotent schema; old data stays explicitly `legacy-unlinked` without inference.
- Versioned summary/pipeline/reasons/cursor APIs and audited, 10,000-row bounded CSV/JSON export were added.
- Wilson 95%, approximate expectancy CI, linkage coverage, and pending-not-due versus resolver backlog are reported.
- The UI exposes coverage, intervals, linked funnel, taxonomy and export; migration, provenance, pagination and CSV-injection tests were added.

## 1.6.7

> Remove an accidentally staged empty runtime database from the 1.6.6 source tree.

- Runtime live databases, setup tokens and operations audit files are now explicitly ignored; no credential or live order existed in the removed empty fixture.

## 1.6.6

> Run both UI harnesses through the real authenticated session contract.

- jsdom now mirrors cookies through its cookie jar, submits the real login form, and validates protected pages with the same short-lived owner as Playwright.

## 1.6.5

> Isolate unauthenticated rendering smoke from the authenticated browser contract in CI.

- jsdom now validates the supported unclaimed local-install state before CI creates its temporary owner; the real-browser probe then logs in and validates protected panels.

## 1.6.4

> Preserve the authenticated API context for the final UI/API equity cross-check.

- Probe preflight now fetches risk state through its authenticated cookie jar and reuses that evidence instead of making one anonymous fallback request.

## 1.6.3

> Final CI correction after reading the authenticated GitHub job logs.

- The probe preflight now authenticates too, so it does not mistake protected 401 responses for an upstream outage after the browser has logged in.
- The remaining empty-snapshot and test SQLite handles are explicitly closed, and the operations audit mode assertion is POSIX-only.

## 1.6.2

> Complete the cross-platform CI repair with authenticated browser fixtures and fully closed SQLite test handles.

- Browser CI creates and signs in a short-lived fixture owner instead of inspecting an uninitialized dashboard behind the setup dialog.
- Every SQLite connection in backup tests and the empty-snapshot path is explicitly closed, allowing Windows replace/unlink semantics to pass.

## 1.6.1

> CI portability follow-up for the 1.6.0 release.

- SQLite backup and restore now explicitly close every connection, preventing Windows from retaining locks on temporary database snapshots.
- POSIX permission-bit assertions run only where POSIX modes exist; Windows still verifies token secrecy and allowlisted content.
- The browser panel probe can inspect the dashboard behind the intentional first-run owner dialog without bypassing any API authorization.

## 1.6.0

> Signal Intelligence v1 with real metrics, funnel, cohorts, detail and review.

- A new all-role tab reports summary, win rate, expectancy/average R, return and MFE/MAE.
- Judged/data-ready/gate-passed/generated/resolved funnel and real gate reasons were added.
- Cohorts group by symbol/timeframe/regime/config hash with day/horizon/symbol/TF filters.
- Detail exposes feature snapshots, contributions and H1/H2/H3 outcomes.
- Review/tag requires operator/owner+CSRF, fixed tags and central audit; viewers read only.
- Sample sufficiency below 30 is explicit and no synthetic metric/conversion is generated.
- Hardening makes resolved/unresolved/void mutually exclusive, names component scores honestly, exposes dedicated account capabilities, validates review bodies strictly, enables journal foreign keys, and persists all Docker state on one non-root data volume.

## 1.5.1

> My Account dashboard for viewer/operator/owner.

- Profile, role, state, creation and last-login details are visible.
- Backend-computed capabilities, read-only live policy and daily usage are shown.
- Personal session listing/revocation and logout-all require CSRF.
- Password change with CSRF and all-session invalidation is available in UI.
- Personal activity and allowlisted language/timezone/theme/default-page preferences were added.
- Public session IDs are double-hashed and personal endpoints accept no arbitrary user_id.

## 1.5.0

> Bounded `live_place` capability for selected operators with atomic financial limits.

- Owners grant/revoke per-order/day amount, daily count and symbol allowlists from Users.
- General operators still cannot place live orders; policy targets operators only and machine tokens are denied.
- Only limit orders are permitted; promotion, preflight, CSRF, confirmation and idempotency remain mandatory.
- Daily usage is atomically reserved under unique clientOrderId; identical retries do not consume twice.
- Authorized operators get the real-order form on the Trading Desk.
- Tests cover policy, limits, symbols, revocation, owner override and end-to-end operator submission.

## 1.4.4

> Full role review and explicit viewer/operator/owner/token matrix.

- Settings, cache internals and Telegram probe are owner-only; mutation requires CSRF.
- Operational audit, notification status and private live reads require operator/owner.
- `require_operator` models operational GETs without misusing a mutation dependency.
- Settings nav is owner-only and the audit panel operator/owner; backend enforces independently.
- Viewers retain market/paper/report reads; paper/backtest/journal operations remain operator-capable.
- Role-matrix and no-human-role-for-machine-token tests were added.

## 1.4.3

> Traceability and UX hardening after making troubleshooting owner-only.

- An explicit Owner-only chip was added to the tab header.
- Error self-test, diagnostics and devsuite execution now append central audit events.
- Audit stores only run id, gate names, check count and summary result; no output or secret.
- Tests pin CSRF on every troubleshooting mutation and self-test audit creation.

## 1.4.2

> The System Troubleshooting tab and all its data/controls are now owner-only.

- Troubleshooting navigation appears only for an owner session.
- Error logs, diagnostics and devsuite are independently owner-only in the backend.
- Run/clear/self-test mutations require owner+CSRF.
- Viewer/operators receive 403 and anonymous/bearer tokens receive 401.
- Automatic browser error ingestion remains; only owners can read or delete reports.

## 1.4.1

> Dedicated owner-only user management and activity tab.

- User role/state/session/invite management moved into its own tab.
- Append-only activity records login/logout/register and administrative actions.
- New owner-session-only `GET /api/auth/activity` endpoint.
- Bearer tokens are removed from user administration and mutations require CSRF.
- Viewer/operators cannot see the tab and independently receive API 403; no sensitive values are logged.

## 1.4.0

> Real placement endpoint added with owner/CSRF, promotion gate and explicit confirmation; not operationally enabled yet.

- `POST /api/live/place` works only for owners and only in confirmed live mode.
- The server enforces 30 dry runs over 5 days with zero ambiguous outcomes.
- Dry/live share preflight and reserve ledger/idempotency before network I/O.
- Ambiguous timeout is never blindly retried and requires reconciliation; responses contain no secret/raw request.
- Owner UI shows evidence and a real-order form disabled until the gate is ready.
- Tests pin the gate, exact confirmation and one mocked exchange submission.

## 1.3.3

> W3b: owner UI backup/restore and constrained systemd/nginx/restart management.

- Owner+CSRF API lists/creates backups, restores with exact confirmation, applies config and restarts.
- Archives are constrained to the managed directory/name, checksummed and SQLite-integrity checked, with no secrets.
- A separate root-owned helper exposes two schema-validated actions; no shell or free command/argument exists.
- systemd/nginx configuration is verified before reload and rolled back on failure.
- Audit is append-only mode 0600; helper execution has timeout and bounded output.
- A bilingual owner card exposes backup, restore, domain, apply and restart.

## 1.3.2

> W3 operations center: all Python/JS gates, build and deploy-check from UI, owner-only.

- ADR-0036 records the fixed allowlist and remote-shell refusal.
- Devsuite grows from 3 gates to 13 operations: pytest/ruff/mypy, two JS lints, broker, intrabar, display, adaptive, icons, preflight parity, build and deploy-check.
- Runners are fixed `python` or `npm` argv; no user command/argument and no `shell=True` exist.
- Status/run/result endpoints require an owner session; operator and API token are insufficient.
- Single-run locking, timeout, bounded output tail and isolated test databases remain.
- Four tests pin allowlist coverage, no metacharacters and role access.

## 1.3.1

> W2 web installation: owners probe and save non-secret data paths/settings without code.

- `install_api.py` accepts only allowlisted paths, scan, TTL and disabled/dry-run values; unknown keys and relative paths fail closed.
- `managed.env` is atomically written as 0600 and loads below real environment and `.env`; secrets are not accepted.
- Owner-only bilingual UI provides path fields, writable probe and save/restart feedback.
- Operators cannot even read installation paths; POST requires CSRF.
- Three tests cover owner probe/save, command/relative-path refusal and operator denial.

## 1.3.0

> W1 setup wizard: create the first owner in UI with a one-time console token.

- ADR-0035 records the three-stage wizard, installation settings and owner operations center.
- `/api/setup/status` reports setup need only; `/api/setup/claim` uses a strong token, rate limit and password policy to create owner and establish session/CSRF.
- The token lives in a 0600 file beside auth DB, is shown in the console and deleted after claim; it never returns through API/DB/audit.
- Before login the page checks setup status and shows a bilingual token/username/password/confirmation form; normal installation no longer needs CLI.
- Three tests cover token permissions/secrecy, owner session and wrong-token refusal.

## 1.2.7

> Soak operations pack: complete execution-ledger backup and secret-free daily snapshots.

- ADR-0034 defines backup format 2 and evidence CSV.
- `state_backup.py` now snapshots/restores journal, auth and live execution; legacy format 1 remains compatible and leaves the live destination untouched.
- Checksums and integrity for all three databases are verified before replacement.
- `live_evidence_snapshot.py` GETs health/status/evidence only and appends an aggregate CSV row; token comes only from the environment.
- Four new tests cover three-DB round-trip, legacy compatibility, secret-free CSV and no write on failure.

## 1.2.6

> B5: dry-run evidence for live promotion, with no automatic activation.

- ADR-0033 requires 30 samples over 5 days and zero ambiguous outcomes.
- The ledger reports state distribution, sample/day counts and refusal reasons.
- `/api/live/evidence` is private and remains `applied:false`.
- Two tests cover sample/day floors and the unknown-state veto.

## 1.2.5

> B4: dry-run placement only after real server preflight; no network submission or real-place route was added.

- ADR-0032 records mandatory preflight and responses without raw payloads.
- `POST /api/live/dry-run` requires `NBX_LIVE_MODE=dry-run` and `require_client`.
- Size and entry come from server `risk_whatif`; blocked gates fail before the ledger.
- IRT intent converts Toman entry to Rial at the order boundary; raw body and intent JSON are omitted from responses.
- Two route tests cover success and blocked preflight with no record.

## 1.2.4

> B3 routes: private list/cancel/reconcile controls are exposed; a real-placement route deliberately does not exist.

- ADR-0031 records the private-router contract and absence of `/api/live/place`.
- `server/live_api.py` protects status/orders/cancel/reconcile with `require_client`.
- Default mode is disabled and incomplete configuration fails closed; status reveals no credential or database path.
- The `httpx` sender transmits the exact signed raw body; transport failures expose only the exception class.
- Three tests cover OpenAPI, secret-free status and disabled-mode control refusal.

## 1.2.3

> First B3 slice: fail-closed observation and cancellation before exposing real placement routes.

- ADR-0030 requires exit/observation controls to precede entry routes.
- `list_orders` signs the full query path and sends a bodyless GET.
- `cancel` accepts only ledger-known IDs; timeout becomes `cancel-unknown` and is not sent again.
- Final cancellation becomes `canceled` or `cancel-rejected`; transport error text and secrets are not stored.
- Four tests cover listing, unknown IDs, no-retry timeout and durable cancellation.

## 1.2.2

> Stage B2: a recoverable execution client with dry-run and idempotency; no public route or signal-to-live wiring is added.

- ADR-0029 records unknown-state handling, no blind retry and `clientOrderId` reconciliation.
- `server/live_execution.py`: disabled/dry-run/live modes, mandatory live confirmation phrase and a durable SQLite ledger.
- Intent and raw body are recorded before networking; the same key/payload never sends twice and a changed payload fails closed.
- Timeout becomes `unknown`; repeating place does not call the network and only status reconciliation may resolve it.
- Seven tests cover the interlock, network-free dry-run, conflicts, unknown state and reconciliation.

## 1.2.1

> Live-trading stage B1: the Ed25519 signing boundary is implemented, but no route or real-order submission is enabled.

- Bilingual ADR-0028 records the signing contract, secret handling and separate live-client boundary.
- `server/nobitex_signing.py` creates the official `timestamp + METHOD + full_path + raw_body` payload and API-key headers without networking.
- The raw body is built once and those exact bytes must be signed and transmitted; the query string belongs to the signed path.
- Five tests cover real Ed25519 verification, payload mutation and secret-safe configuration failures.
- `cryptography==44.0.0` is pinned for signing; live remains disabled.

## 1.2.0

> Phased completion under ADR-0027: this is the stable analysis and paper-trading line; real trading remains off by default and belongs to phase 2.

- Bilingual ADR-0027 records stable-phase completion and the non-negotiable prerequisites for real trading.
- `docs/HANDOFF.md` and its English peer are living status, verification and next-action records.
- `scripts/state_backup.py` creates consistent online SQLite snapshots for journal/auth with a manifest and SHA-256, plus guarded atomic `--force` restore; environment files and keys are deliberately excluded.
- `scripts/fetch_history.py` adds paginated UDF ingestion, checkpoint/resume, deduplication, OHLCV-array validation and gap reporting; tests are network-free.
- Windows CI changes from advisory to a blocking release gate.
- Product version and release docs are aligned; adaptive gates remain shadow-only and `applied:false`.

## 1.1.4

> **A gate's threshold comes from the data, not from taste** (ADR-0026). This release is
> **measurement only**: no threshold is applied, no gate blocks anything, and `applied` stays `false`.

- **Why S2 was not enough.** Reviewing a real install produced two facts from the code: (1) `days` in
  the shadow ledger is derived from each verdict's `ts`, and `ts` is the close time of the bar it
  judged — so backfill would jump `days` from 2 to 5 without a day of market having passed, and if it
  stayed honest and excluded backfilled rows from the day count, the lock would not move at all.
  (2) `gates_block` calls `gates.evaluate(rows)` **without limits**, and `GateLimits` defaults
  `max_spread_bps`/`min_depth_usd` to `None` ("do not judge") — so `spread-wide` and `book-thin` can
  never fire and read zero forever. The bottleneck was not the sample size; it was **the absence of
  a number**.
- **The real distribution of the three gate inputs.** `gate_ledger.distributions()` reads the same
  ledger table and reports, for `spread_bps`, `depth_usd` and `age_bars`: `n`, `days`, median, `p05`,
  `p90`, `p95`, `min`, `max`, and `sufficient` (≥30 samples over ≥5 days). It ships in
  `/api/signals` under `gates.ledger.distribution` on the existing 30-second cache — one query, not
  one per row.
- **A proposal, named and labelled.** `max_spread_bps = p95(spread_bps)` and
  `min_depth_usd = p05(depth_usd)` — the gate would have removed roughly 5% of rows. Every proposal
  carries `applied: false`, `n`, `days` and its `basis`. When the sample is thin the proposal is
  **`None`** with a reason, not a number somebody copies into `.env`.
- **Two refusals, in the code itself:** rows with `source='backfilled'` are excluded from the
  distribution (a spread taken from reconstructed verdicts is not a measured spread), and percentiles
  are linearly interpolated rather than nearest-rank — with thirty samples a nearest-rank p95 *is*
  the maximum and puts the threshold on the single worst observation.
- **A distribution line in the gates chip's tooltip:** "spread median X and p95 Y bp over N samples ·
  depth p05 $Z", labelled "measurement only, no threshold applied", in both languages.
- **Thirteen new tests**, including one pinning that `GateLimits` defaults are still `None` and one
  pinning that `gates.py` never reads `propose_limits`.
- **And one defect found while testing live:** the shadow ledger stored `spread_bps`/`depth_usd`
  only inside the detail of a **failing** verdict. With the limits at `None` nothing failed, so every
  row was `ok`, its spread and depth columns were `NULL`, and the ADR-0026 distribution could never
  be built either. `gates.evaluate` now returns the measured inputs separately (`inputs`) and the
  ledger stores them; live run: `spread n=10, median 12 bp · depth n=10 · age n=16`.
- **Gates:** ruff 0 · mypy 0 (91 files) · pytest **890 passed** · eslint/dashboard/five JS gates · parity ·
  notes · build — all with exit code zero.

## 1.1.3

> **Fundamental coverage now counts honestly, the ID map is one map, and each coin's own Toman
> premium is measured in shadow.** No score, threshold, gate or ranking moved, and `applied` is still
> `false`.

- **An unmapped symbol is no longer "live".** `FAEngine.score()` wrote `profile: "live"` whenever the
  provider call had not failed; "no provider is mapped for this symbol" is never a failure, so an
  unmapped coin came out `live` and was counted in "live FA". Measured on this repository before the
  fix: `score 52.6 · fresh True · profile live` with `{'fear_greed': 51}` as its only evidence — a
  score built from five neutral 50s and one market-wide Fear&Greed value. There is now a third state,
  `profile: "none"`, `fresh` is `False` for it, and `/api/fa/{symbol}` answers
  `source: "no-provider"`. **The score did not change** — only the claim about it.
- **`fa_coverage` gained `unmapped`** so that `live + fallback + unmapped = total`. Note that the
  `live` number is **lower** than in 1.1.2, and that is correct: the old number was a lie.
- **The ID map went from 14 to 51 with no extra request.** The engine kept a private map of fourteen
  while `server/coin_registry.json` already held fifty verified IDs for coin icons. The engine now
  reads that file; the built-in literals remain only for the case where the file cannot be read. A
  test pins that every registry ID is present in the engine's map.
- **Dynamic symbol search at runtime was refused, with numbers:** 2,626 of 17,425 symbols (15%)
  match more than one coin on CoinGecko (`DOGS` matches four, `NOT` two) and the free tier answers
  429 after three calls in a row. Taking the first result is a guess, and a guess produces a
  fundamental score that gets read. New mappings are resolved offline with human confirmation
  (`scripts/resolve_fa.py` → `coin_registry.json` → commit).
- **Each coin's own Toman premium, as evidence.** Nobitex quotes a coin in two pairs; the ratio is
  that coin's premium: `(XIRT / XUSDT) / USDTIRT − 1`. Until today only the market-wide premium on
  the three BTC legs was computed and handed to everybody. Now `pair_premium` ships beside
  `/api/signals` and in `/api/gates/evidence`, with a median in basis points and counts for
  `pairs`/`outliers`/`missing_legs`; a premium above 5% is marked `outlier` and kept out of the
  median. **It takes no weight**; entering the score follows ADR-0021.
- **The fundamentals tab also drew six rows.** The same defect as the signals list (1.1.2), one tab
  over: an unnamed `.slice(0, 6)`. It now uses `SIG_ROW_LIMIT` and the same show-all control. And the
  message that said "the Nobitex server is unreachable" no longer accuses the exchange: "no
  fundamental provider is mapped for this coin" is now separate from "the provider did not answer".
- **Nineteen new tests** (13 + 6) pin all of it, including that the premium never reaches
  `composite`. One defect in the tests themselves was found and fixed too: `test_core` assigned its
  double to `main.FA_ENGINE.score` and never restored it, so every later test saw the fake answer.
- **Gates:** ruff 0 · mypy 0 (90 files) · pytest **874 passed** · eslint/dashboard/five JS gates ·
  parity · notes · build — all with exit code zero.

## 1.1.2

> Display only. No score, threshold, gate or ranking moved; `applied` is still `false`.

- **The signals list no longer stops at twelve rows.** `renderSignalsLive` carried an unnamed
  `.slice(0, 12)`: the strip above the list said "39 symbols scanned" while rows 13..39 had no row,
  no detail and no way to be seen — even though the engine had scored them and the shadow gates had
  already written verdicts about them. A reader could not tell a small scan from a short page.
- **The number has a name now:** `SIG_ROW_LIMIT = 15`, and below the list a **"show all (39)"**
  button brings the rest and turns into "show fewer". The total is printed on the button, because a
  control that only says "more" hides the same fact.
- **The sparklines follow.** Their candle prefetch was cut at the same twelve; it now uses
  `SIG_ROW_LIMIT` and, when "show all" is pressed, requests the newly visible rows too — a row with
  an empty chart is a half-drawn row.
- **Eight new tests** pin it: the size must be a named constant and not a literal, the renderer must
  not slice on a magic number, the hidden count must be computed and not guessed, the control must
  name the total, the prefetch must cover the rows it reveals, and both languages must be able to
  say it.
- **Gates:** ruff 0 · mypy 0 · pytest **855 passed** · eslint/dashboard/five JS gates · parity ·
  notes · build — all with exit code zero.

## 1.1.1

> Evidence must not need an open tab (ADR-0024). The content is **collection and display** only:
> no threshold, weight, risk gate or ranking moved, and `applied` is still `false`.

- **The server can scan by itself.** Until 1.1.0 the only trigger after startup was
  `GET /api/signals`, which only an open dashboard tab calls — so the ledger's `days` count (the
  binding constraint of the S2 decision in ADR-0023) depended on the habit of leaving a tab open.
  There is now a light, supervised loop that scans every `NBX_SCAN_LOOP_S` seconds; **default 0 =
  off**, because turning it on spends the ADR-0003 rate budget and that is the user's decision, not
  an upgrade's side effect. The floor is 60 s and a smaller value is **refused** (one error in the
  log, loop off, service healthy) — the rule ADR-0023 set for N.
- **The loop's state is visible:** `scan_loop` in `/api/health` (on/off, interval, last run, run
  count, success). A loop that died silently is worse than no loop, and `off` next to a rising `days`
  means a browser is still doing the work.
- **Two ages, not one.** `gates.inputs.oldest_book_s` is the age of the oldest book **in the cache**,
  including books dropped in the same pass for exceeding the TTL; on a real install it printed
  `499.6` while `BOOK_GATE_TTL_S = 300` — a number that contradicted itself. The new
  `oldest_usable_s` is the age of the oldest book that can actually judge a bar and is bounded by
  the TTL by construction. The old key was not removed (no consumer is broken), but it is no longer
  the number to quote.
- **The same six numbers, in the gates chip's tooltip.** `books`, `stale_books`, `oldest_usable_s`
  and `prefetch(ok/asked)` were API-only and needed a Python one-liner to see. They now live in the
  title of the "gates (shadow)" chip on the Signals tab. **No new chip, no new card** (ADR-0019).
- **The measurement tool is in the repository:** `server/tools/daily_snapshot.py` — one CSV row per
  run with `days`, `ready`, `books`/`stale_books`, the prefetch pass and the loop state. `GET` only,
  writes no secret, and when the server does not answer it **refuses to write a row**.
- **Eighteen new tests** pin all of it: off by default, an invalid value refused without taking the
  service down, a successful tick and a failing one, `oldest_usable_s <= BOOK_GATE_TTL_S` even with
  hours of stale books, two runs producing two rows under one header, and the tool issuing `GET`
  only.
- **Gates:** ruff 0 · mypy 0 (87 files) · pytest **847 passed** · eslint/dashboard/five JS gates ·
  parity · notes · build — all with exit code zero.

## 1.1.0

> **This release is a MINOR because the number ceiling forced it, not because behaviour changed.**
> `1.0.30` was the last PATCH on the `1.0.x` line (`docs/releases.md`). The content here is PATCH
> work — two test fixes and one new guard — and no trading behaviour moved.

- **The tests no longer depend on the network.** Three tests failed on a machine that can reach
  Nobitex and were green on CI, which cannot: `test_js_parity::test_both_brokers…` and two
  `test_paper_order_route` tests that expect a below-minimum order to be refused. Cause: two other
  tests start the app with `with TestClient(main.app)`; the lifespan reads `/v2/options` and
  `units.apply_options()` writes the exchange's **live** minimums (100,000 Rial / 1 USDT) over the
  **documented** ones (3,000,000 Rial / 11 USDT) — process-wide. With 1 USDT as the floor a $7.30
  order is legal, so the broker filled it and three tests broke three files away.
- **The fix has two halves:** `units.reset_documented_defaults()` restores the shipped tables from a
  frozen copy, and `conftest` runs it **before and after** every test. The "before" half matters: a
  pollution that happened prior to the first test would otherwise still reach it. Every test now
  starts from the documented numbers, and order no longer matters.
- **Five new tests** pin it: the shipped numbers are the documented SmallOrder, the exchange can
  still override them, the restore really restores, the same $7.30 order is refused under the
  documented floor and legal under the live one (the exact trap), and the `min-notional` gate
  judges with the documented numbers.
- **The codec guard no longer walks the venv.** `test_no_file_is_read_or_written_with_the_locale_codec`
  used to report fifty offenders inside `server\.venv\Lib\site-packages` (pip, numpy, pytest) on
  Windows, where the venv lives inside the checkout. `.venv`, `site-packages`, `node_modules`,
  `build`, `dist` and the caches are skipped now.
- **Gates:** ruff 0 · mypy 0 (84 files) · pytest **829 passed** · eslint/dashboard/five JS gates 0 ·
  parity 0 · release_notes v1.1.0 0 · build 0.
- **One honest note:** `test_diagnostics::test_a_real_gate_run_leaves_the_configured_database_untouched`
  runs the `ruff` gate from `PATH`; if `ruff` is installed in the interpreter but not on `PATH`, that
  test fails — correctly and honestly. I saw it once in a full run, green in the three after.

## 1.0.30

- **A stale book is not evidence any more.** `gates_block` judged every book in the cache
  regardless of its age, and the cache was never pruned. So a symbol that dropped out of the top N
  kept its last book for hours, and that book **wrote a fresh verdict on every bar**: `ok`, from a
  price that no longer existed. A book older than `BOOK_GATE_TTL_S` (default 300s,
  `NBX_BOOK_GATE_TTL_S`) now counts as unseen — the row is `no-book`, not `ok`.
- **Two TTLs that were being confused.** `BOOK_PREFETCH_TTL_S` answers "when to fetch again";
  `BOOK_GATE_TTL_S` answers "may this book still judge a bar". Collapsing them meant any book kept
  to save a request also counted as current — which is exactly the bug.
- **The card now says how many books it refused.** `gates.inputs` gained `stale_books`,
  `book_gate_ttl_s` and `oldest_book_s`; without them "11 books" could not tell a fresh scan from an
  hour-old cache.
- **The cache is pruned too.** At the end of each prefetch, books older than `BOOK_EVICT_TTL_S`
  (default 3600s, `NBX_BOOK_KEEP_S`) are dropped and counted in `prefetch.evicted`, so a symbol that
  left the list does not sit in memory.
- **The error direction is under-counting.** Doubt about an old book produces "no verdict from this
  symbol", never "a fresh verdict from an old price". An under-count can be seen and fixed later;
  polluted evidence cannot.
- **Five new tests** cover it: past the gate TTL ⇒ `no-book` and `stale_books`; inside it ⇒ still
  judged; the two TTLs in the right order; eviction; and that books going stale still cannot move
  `applied` off `false`.
- **The number ceiling is now full.** Per `docs/releases.md`, `1.0.30` is the last PATCH on the
  `1.0.x` line; the next release, whatever it contains, will be `1.1.0`.
- **The dashboard's "project tests" card now runs on Windows too.**
  `server/tests/test_deploy_hardening.py` called `os.geteuid()` at line 79 — an attribute that does
  not exist on Windows — and because a `skipif` condition is evaluated **at import**, the whole
  suite stopped with `AttributeError`: one error and zero tests. The card went red and said nothing
  about the other 816 tests. The condition is now read with `getattr`, and the test that reproduces
  `ProtectSystem=strict` (which has no Windows equivalent) is skipped with a stated reason instead of
  taking the module down. The hand-written `:` in `PYTHONPATH` became `os.pathsep`.
- **A new guard, running on the machine CI actually has.**
  `server/tests/test_platform_portability.py` removes `os.geteuid`/`getegid`/`fork`/`forkpty`/
  `killpg`/`setsid` in a subprocess and asks pytest to collect the suite; if any module touches one
  at import it fails here, on Linux, with the message a Windows user would have seen. The real cause
  of this bug was that CI only ran Linux.
- **And a `windows` job in CI.** `.github/workflows/ci.yml` now runs the same python gate on
  `windows-latest` (ruff, mypy, pytest). It is **advisory** for now (`continue-on-error`) so one
  small Windows difference cannot lock the repository on day one; it becomes blocking once it has
  run green.
- **A 403 on one pair no longer paints the log red every five minutes.** The errors export of a
  real install carried two fresh lines every five minutes: `error nbx-client … 403` and
  `warning nbx-app resolve USDTIRT skipped`. The cause is real and **already known** — Nobitex does
  not publish `USDTIRT`'s public history — but the client had no memory: every `resolve` pass sent
  the same doomed request again. A tab that is always red is a tab nobody opens, and that is where a
  real failure gets lost. A per-symbol refusal is now remembered for `UDF_REFUSAL_TTL_S` (default
  6h, `NBX_UDF_REFUSAL_TTL_S`): the request is not repeated, the request counter does not climb, and
  the message is logged once at `info`.
- **The memory lives only as long as its evidence.** A success clears it, and after the TTL the
  client tries again — so a pair that becomes public is seen the same day. A network error or timeout
  is **never** recorded as a refusal: an outage says nothing about that pair.
- **`warning` stays reserved for something to act on.** `resolve` logs `info` for a known refusal
  and `warning` for everything else; the `refused` key in `meta` separates the two.
- **Five new tests** (`test_udf_refusal_memory.py`): the refusal is not repeated, the client breaker
  stays closed and other symbols keep working, the memory expires, success clears it, and a timeout
  is not recorded as a refusal.

- **The Windows job found three more real defects on its first run.** None of them could be seen
  on Linux, and all of them happen on the machine `docs/run-windows.md` describes:
  - **The locale codec instead of UTF-8:** reading the CHANGELOG or a Persian page with
    `read_text()` and no `encoding` used cp1252 on Windows and raised `UnicodeDecodeError: 'charmap'
    codec can't decode byte 0x81`. The same defect sat in `subprocess(text=True)` (a UTF-8 em dash
    came back as mojibake). Twenty files fixed.
  - **Printing Persian to a cp1252 console:** `scripts/release_notes.py` died with
    `UnicodeEncodeError`, so "release validation failed" for a reason that had nothing to do with the
    release. Every script that prints non-ASCII output now reconfigures `stdout`/`stderr` to UTF-8
    (twelve scripts).
  - **A test id longer than an environment variable may be:** the `PNG * 50000` parameter in
    `test_coin_metadata` pushed the test's *id* past 32 767 characters, and pytest then raised
    `ValueError` while writing `PYTEST_CURRENT_TEST`. The oversized payload is now built inside the
    test and the id stays short.
- **A guard for the whole class.** `test_no_file_is_read_or_written_with_the_locale_codec` walks
  `server/` and `scripts/` with `ast` and finds any `read_text`/`write_text` or
  `subprocess(text=True)` without `encoding`. `test_docs_bilingual` now decodes file names out of
  their surrogate escapes, so it also holds under `LANG=C`.

## 1.0.29

- **The version rule is now numeric and tested.** It used to say "PATCH for a fix, MINOR for a
  feature", but in practice shadow-period capabilities (the shadow ledger in 1.0.26, the book
  prefetch in 1.0.28) also took a PATCH and nobody said why. The rule is now explicit: as long as no
  gate actually rejects a row, it is the shadow period and a PATCH is enough; the first gate that
  filters is a MINOR — in this project, step S6 of ADR-0023.
- **A numeric ceiling, so the number stays readable.** PATCH runs up to **30** before the `1.0.x`
  line is crossed: `1.0.30` is allowed and the release after it is `1.1.0`. From `1.1.0` on every
  field tops out at **10**: `1.1.10` → `1.2.0` and `1.10.4` → `2.0.0`.
- **A ceiling is the highest value, not a count of releases.** So we do not spend thirty releases to
  get there; `1.0.30` is still inside the rule and the next step is forced.
- **The ceiling is enforced by a test, not by memory.**
  `test_the_release_number_stays_inside_its_ceiling` reads the current `VERSION` and makes CI reject a
  number outside the rule; a second test keeps the documented tables (fa and en) identical to the
  numbers the test enforces.
- **A PATCH-to-MINOR jump means the change was not large.** When a ceiling fills and forces a MINOR,
  that version's CHANGELOG says "bumped because of the ceiling, not because behaviour changed" — so
  the project's history does not lie later.

## 1.0.28

- **Step S1 of ADR-0023 shipped: the scan reads the order book.** Until now a book was only read
  when somebody opened the book panel for one symbol, so most rows stayed `no-book` and the shadow
  ledger built in stage 2 of ADR-0022 was effectively empty. Every scan now fills the books of the
  **top N symbols** before it writes the ledger.
- **The ceiling is a refusal, not a trim.** `gate_prefetch_n()` rejects a value above
  `GATE_PREFETCH_MAX=20`, a negative number, and non-numeric input with `ValueError`. Trimming
  silently was the worst option: the gates card would look populated while nobody could see why the
  sample was not growing. Default `10`; `0` means off.
- **One broken symbol neither kills the scan nor lies in the counts.** A symbol's error only lands
  in `failed`, and that symbol stays out of the cache — so its gate keeps saying `no-book`. An empty
  book (no bids or no asks) counts as a failure, not as zero depth.
- **The ranking is untouched.** This step only fills the input cache: no row is removed, added or
  reordered, and `applied` stays `false`. A test compares the list's order and length before and
  after the pass.
- **One arithmetic, two consumers.** `book_stats()` and `book_record()` were lifted out of the
  `/api/orderbook/{symbol}` route and the prefetch uses the same functions, so the panel and the gate
  cannot disagree about one book. Depth of a toman-quoted symbol is converted with the live rate, and
  stays `None` when there is no rate — tomans are never reported as dollars.
- **Reuse and a time budget.** A book newer than `BOOK_PREFETCH_TTL_S` (default 120s) is not read
  again, and a pass stays inside `GATE_PREFETCH_BUDGET_S` (default 8s); both are settable through
  `NBX_BOOK_TTL_S` and `NBX_BOOK_BUDGET_S`. Concurrency is 4.
- **Visible in the output.** `/api/signals` reports the last pass under `gates.inputs.prefetch`
  (`asked/ok/failed/fresh/budget_s/at`), so “there is no book” is distinguishable from “nobody ever
  asked”.
- **17 new tests** cover exactly this step: the ceiling, the TTL, one failing symbol, an empty book,
  an unchanged order, route/prefetch arithmetic agreement, and `unknown` shrinking once the books
  land.

## 1.0.27

- **ADR-0023 is written: “Smarter only with evidence”.** The fifth document in this series, and
  instead of a list of tools it defines an **admission filter**: any change claiming intelligence
  must (1) produce a number that does not exist today, (2) have a state in which it is wrong, and
  (3) not change behaviour in its first step. Anything failing that is rejected, however modern it
  looks.
- **Six steps, in dependency order:** prefetch the order book on every scan (without it the shadow
  ledger stays empty), an honest backfill (candle-derived codes only, labelled `backfilled`), score
  calibration (from number to probability, with a minimum sample per bucket), multi-timeframe
  confluence, the correlation gate (wiring `portfolio.py` into the ranking), and finally applying
  thresholds with evidence (executing ADR-0021, under its own ADR).
- **Five explicit refusals, with reasons:** a machine-learning ranker without out-of-sample
  evidence, reinforcement learning for sizing (a decision that cannot be audited), lowering the 68
  threshold for “more signals”, price prediction with a single number, and enabling order submission
  to feel “complete”.
- **A hard boundary on the backfill:** `spread-wide` and `book-thin` are never reconstructed — past
  order books do not exist and inventing them is fabricating data (ADR-0014). Nor can a backfill
  move any gate's verdict from `insufficient` to `supports`.
- **Acceptance for the document:** the ADR becomes “accepted” when S1 and S2 ship and, within one
  working week, the shadow ledger brings at least one gate to ≥30 verdicts over ≥5 days. Until then
  it is **Proposed**.
- **Zero behaviour change:** this version is documentation only. No executable line was touched, and
  `test_docs_bilingual` (5 tests) is green.

## 1.0.26

- **The gates now have a memory.** Stage 2 of ADR-0022: `server/gate_ledger.py` records each
  symbol's verdict **once per bar** (keyed on symbol + timeframe + the bar's close time) and
  only reads afterwards. The scan runs every 90 seconds; a repeated verdict is never written,
  so the sample grows with the *market*, not with the *polling rate*.
- **The exit rule is now code:** one gate, **≥30 verdicts**, **≥5 days**, and the blocked
  names must have done worse than the ones that passed. `MIN_VERDICTS`, `MIN_DAYS`,
  `DELTA_BP=25` and `MIN_SHARE=0.6` are constants, not numbers chosen in a report.
- **The comparison is paired inside each bar:** blocked mean minus allowed mean at the
  **same** timestamp and the **same** horizon, averaged over bars afterwards. Comparing
  against the market mean measures whether the market rose, not whether the gate helps.
- **"Not known yet" is not zero:** a row whose future bar does not exist is counted in
  `unresolved` and kept out of the means. Imputing zero drags every mean toward the centre
  and makes a gate look innocent.
- **"I do not know" is not evidence for a block:** asking about `no-data`/`no-book` is
  refused by name (`refused`). Verdicts: `insufficient` · `inconclusive` · `supports` ·
  `contradicts` — with **`applied: false` on all of them**, including the one that favours the
  gate. Reference data (ADR-0009/ADR-0014) can never promote it.
- **New route:** `GET /api/gates/evidence?tf=4h&horizon=4` — joins the ledger against the
  candles that came *after* and returns one verdict per gate with its own sample size. It
  only reads.
- **`/api/signals` stayed cheap:** only the counts (`gates.ledger`) were added; the expensive
  join lives elsewhere. The dashboard chip says them in its title: "evidence so far:
  spread-wide — 12 verdicts over 2 day(s) (needs 30 over 5)" — and when the sample is ready
  the sentence changes, not the chip.
- **Tests:** 31 in `test_gate_ledger.py` (rescanning does not inflate the sample, the first
  verdict for a bar stands, 29 verdicts are `insufficient`, 30 verdicts in one day are too,
  the comparison is paired, unknown is not zero, reference cannot promote, the evidence route
  never writes) + jsdom scenario 13. Four deliberate mutations — allowing duplicate rows,
  dropping the days rule, unpaired means, counting unknown as a zero return — each turned the
  suite red.

## 1.0.25

- **Five hard gates now have named verdicts — and still none of them blocks anything.** Stage 1
  of ADR-0022 is implemented: `server/gates.py` judges every row with seven codes (`halted`,
  `no-data`, `stale-data`, `no-book`, `spread-wide`, `book-thin`, `ok`) and `/api/signals`
  returns a `gates` block with `mode: "shadow"` and `applied: false`. The ranked list is **the
  same list**: this layer reports, it does not remove.
- **Precedence is a contract, not an accident:** first "can this be evaluated" (`halted`,
  `no-data`), then "is the input valid" (`stale-data`), then "is the market tradeable"
  (`no-book`, `spread-wide`, `book-thin`). `code` is the first, `codes` keeps all of them —
  because someone who fixes the spread deserves to know the candles were stale too.
- **"I do not know" is not "fine":** `no-data` and `no-book` land in `unknown`, counted apart
  from `would_block`. A symbol whose book was never read is neither healthy nor blocked.
- **Zero network requests:** every input already exists — the per-symbol age (1.0.23), the
  closed-market set, and the spread/depth the `/api/orderbook/{symbol}` route already read and
  now keeps. An IRT book's depth is converted to dollars with the USDTIRT rate (a USDT book
  already is dollars); a missing rate gives `no-book` rather than comparing tomans to dollars.
- **The thresholds are parameters, and their default is off:** `max_age_bars=2` (the same
  `DEFAULT_TOLERANCE_BARS`), `max_spread_bps=None`, `min_depth_usd=None`, `enforcing=False` — and
  `enforcing` is **never read** on the reporting path.
- **Dashboard:** a chip reading "gates (shadow): 4 of 24", with the symbol names and the sentence
  "nothing was removed" in its title; a clean scan is said in words rather than with a permanent
  warning.
- **Tests:** 13 Python tests (`test_gates.py`: precedence, each code with its number, unknown
  separate from blocked, thresholds off by default, the caller's rows untouched, and a test
  asserting this module **has no way to remove rows**) + jsdom scenario 12. Three deliberate
  mutations — a layer that filters, "unknown" counted as blocked, and a route that drops the
  blocked rows — each turned the tests red.
- Documentation: an implementation amendment in ADR-0022 (fa/en) and a cross-reference in
  ADR-0007's gap note (fa/en).

## 1.0.24

- **ADR-0022 is written: how gates move from labels to gates — and why not today.** ADR-0007
  defined six hard gates, and its own review recorded that only the fundamental veto actually
  changes a decision today. This document records that gap with code references: data age,
  symbol suspension, spread, depth and the daily stop — **five gates out of six** — wear a gate's
  clothing without stopping anyone.
- **This version changes no behaviour** — it is a proposed document. The proposed decision: a pure
  evaluation layer (`server/gates.py`) with seven named verdicts (`ok`, `stale-data`,
  `spread-wide`, `book-thin`, `halted`, `no-book`, `no-data`), which first runs in **shadow mode**:
  `mode: "shadow"` and `applied: false`, with the response saying what *would* have happened
  without removing a single row from the list.
- **The thresholds are parameters, and their default is off.** `max_age_bars` defaults to 2 (the
  same `DEFAULT_TOLERANCE_BARS` — one number, one home); `max_spread_bps` and `min_depth_usd`
  default to `None`, meaning off, because we do not invent a number with no provenance.
- **The evidence needed to leave shadow mode, registered in advance:** one variable at a time; the
  **forward** return of blocked names against the same-window median of allowed ones; at least 30
  verdicts across 5 trading days; an effect of ≥ 0.5 standard deviations (written **before** any
  result is seen); and a real feed. On `source=reference` the verdict is always `inconclusive`.
- **"I do not know" is not "fine":** the `no-book` code (no book arrived) is counted separately
  from `would_block`, and the "never an empty list" rule is written down: if everything is ever
  blocked, the answer says "everything was blocked" with per-code counts, not a list that looks
  like "nothing today".
- Bilingual document: `docs/adr/fa/ADR-0022-…` and `docs/adr/en/ADR-0022-…` (each links to the
  other), and row 0022 in the status table of `docs/adr/README.md`.

## 1.0.23

- **Twenty-three healthy symbols cannot hide a dead one.** 1.0.21 read the age from the
  *newest candle across the whole scan* — the optimistic end of the list. If one symbol's feed
  died three days ago, the list stayed "current" and that symbol's row still carried a score.
  The age is now kept **per symbol** (`_cached["signals_bars"][tf][symbol]`) and **the worst
  symbol decides**: a list with one stale name is stale.
- **The `freshness` block keeps its shape** so no card breaks, and gains two keys: `worst`
  (which symbol, how many bars) and `symbols` (counts of `current` / `stale` / `no_candles`).
  The chip now **names the symbol** instead of averaging it away: "the worst symbol in this
  scan is DEADIRT: its newest candle is 288 bars old (2 more symbols are stale too)" — and if
  several are stale, the count is said.
- **A symbol with no candles outranks any age:** an unknown age is not a small one, so
  `no-candles` sits above any `age_bars`. A symbol with an unusable timestamp refuses only
  **itself**, not the list: the healthy names keep their measurement.
- **Two sides, one rule:** `NBX.freshness.assessScan()` performs the same aggregation in the
  browser, and the card prefers the server's block when it has one (`live.scanFreshness`),
  because the server measured every symbol and that is what the list on screen was built from.
- **`nan` in a timestamp has a name, not an exception:** `freshness.assess_bar()` now refuses
  non-finite values with `bad-candles`; before, the failure surfaced one frame lower as a
  `ValueError` instead of the named reason.
- **Documentation debt closed:** `README.md` and `README.en.md` claimed `mypy` runs over "58
  source files" while the real number is 76. The number is gone from the document and the
  reason is written in its place: a number that goes stale with every new file is a trap, not
  documentation.
- **Tests:** 5 Python tests (one dead symbol among healthy ones, an all-current list, a symbol
  with no candles, one refused symbol without refusing the list, an empty scan) + 1 wiring test
  + jsdom scenario 11 (naming the worst symbol, counting the other stale ones, the server block
  winning over a local recomputation, and the browser aggregation). Two deliberate mutations
  (aggregating by the newest candle; picking the best instead of the worst) turned the tests
  red.

## 1.0.22

- **The ATR percentile is drawn now, not only named.** Since 1.0.13 the card said "ATR sits at
  the 12th percentile", and that number was all a reader had: 12 can be the tail of a quiet
  month or one calm day inside a volatile one. Opening a symbol now draws that same rank over
  the last 60 bars, with two dashed lines marking where "calm" and "volatile" begin — those cuts
  come from the server's response — and a marker on the current point.
- **One formula, not two.** `_percentile_of_last()` was extracted, and both the headline number
  and every point of the strip are built from it; `atr_percentile()` returns exactly the numbers
  it returned before (the 1.0.13 tests are untouched and green). A drawing computed by a slightly
  different rule would contradict the number printed next to it.
- **`GET /api/candles/{symbol}` now returns `volatility` and `freshness`.** The block carries the
  percentile, ATR as a share of price, the regime, the regime cuts and 60 strip points — with
  `applied: false` and the sentence that this describes the past rather than forecasting it. A
  named refusal replaces an exception: `insufficient-data` (below 120 bars) and `flat-market`
  (zero ATR over the window), both with their counts ("63 of 120") so the page never draws a zero
  where a rank belongs.
- **The window travels with every point.** `windows: {min, max}` reports the shortest window that
  actually produced a rank; a strip built on fewer than 200 bars says so instead of claiming the
  full lookback.
- **The age of the bars comes with the strip:** if the data is old, the "stale data" chip appears
  exactly where 1.0.18 defined it for the threshold card and 1.0.20 for the backtest card — with
  the age in its title.
- **Tests:** 9 Python tests (the rank's definition written out by hand, the last point equal to
  the headline number, the window reported, a short history refused, a flat window refused, the
  block degrading instead of raising, its presence on the route, the page wiring) + jsdom scenario
  10 (one segment per point the server sent, the marker placed by its value, two regime cuts only
  when the server sends them, a named refusal with no bars drawn, the stale chip with its age).
  Two deliberate mutations (geometry that ignores the value; a formula that counts ties as
  "below") turned the tests red.

## 1.0.21

- **The last numeric card without an age now has one.** The "Nobitex Universe Ranking" card
  prints "Cycle: 15m candle close" in its header, yet nothing asked how old the candles behind
  the ranking were: a queue of candidates whose newest candle closed a day ago is a claim about
  yesterday wearing a present-tense sentence. The 1.0.18 and 1.0.20 rule now covers this card
  too: a **"stale data"** chip that is visible only when the data is old and carries the age in
  its `title` ("the newest candle in this scan is 41.2 bars old; this ranking describes that
  window, not today"). On current data the chip hides itself, and a response without the block
  is treated as neither stale nor fresh.
- **One rule, two doors.** `freshness.assess()` (a candle series) and `freshness.assess_bar()`
  (a single timestamp) are the same arithmetic, because `assess()` is built on `assess_bar()`.
  Why: the scan fetches 260 rows per symbol and throws them away; keeping a series just to
  measure its age would have been a second copy of the rule — the kind that drifts, as the fee
  and the starting equity already did once.
- **Server:** `rescan` keeps the newest candle it saw, per timeframe (`_cached["signals_bar"]`),
  and `/api/signals` returns a `freshness` block from **both** of its answers — ranked and
  empty. A failed age check becomes a stale block with a named code (`bad-timeframe`,
  `bad-candles`), never an exception that takes a healthy ranking down with it.
- **Browser:** `NBX.freshness.assessBar()` and `NBX.TF_MINUTES` mirror the rule and the bar
  length, and `MarketEngine.scan` keeps the newest candle of the scan so the card can say how
  many bars old it is without keeping the candles. The two sides are pinned together by
  `test_single_source_constants`.
- **Tests:** 5 Python tests (the two doors agree; a missing bar is an answer while an unknown
  timeframe is a refusal; the scan records the newest bar; the helper degrades; the chip's three
  states) + 2 Python/JavaScript parity tests (bar lengths and tolerance) + jsdom scenario 9. Two
  deliberate mutations (a chip that never hides, "15 minutes = 60 seconds" in the browser) turned
  the test red.

## 1.0.20

- **The same rule, on the largest set of numbers on the page.** 1.0.18 reported candle age
  for the threshold card, but the backtest runs on the same candles: a walk-forward whose
  newest candle is three days old describes a window that ended three days ago, not today.
  Both backtest routes (`/api/backtest/run` and `/api/backtest/quick`) now return a
  `freshness` block, and the result card gains a chip that appears only when the data is old.
- **The chip carries the age in it** (title: "the newest candle is 41.2 bars old; this report
  describes that window, not today") — not a generic warning users learn to ignore. On
  current data the chip hides itself.
- **One helper, three outcomes, no exceptions:** `freshness_block()` feeds the adaptive routes
  as well as the backtest routes and turns a failed age check into a stale block with a named
  code, rather than an error that takes the healthy numbers down with it. `bad-timeframe` and
  an unusable timestamp both have tests.
- **Tests:** 3 Python tests (the block on both backtest routes, the helper's non-throwing
  degradation, the chip's three states) + 1 jsdom scenario with three assertions. Two
  deliberate mutations (a chip that never hides, dropping the age from the title) turned a
  test red.

## 1.0.19

- **One word, made plain (Persian docs).** "مصفوفه" became **"جدول ترکیبی (مصفوفه)"** — a
  table whose rows are symbols and whose columns are timeframes, with one independent run per
  cell. The English identifier (`matrix`) is untouched in code, because the code is English;
  what changed is the Persian prose, which should be readable without a glossary.
- `docs/evidence.md` gained a "one word" paragraph saying exactly that, plus why the table is
  needed: a single "favours the higher bar" on one cell is an anecdote; evidence is the same
  pattern repeating across symbols and timeframes.
- No number, verdict or computed behaviour changed — this release is naming only.

## 1.0.18

- **A second kind of staleness, with its own words: "stale data".** Until today the card only
  knew that the *pair* had changed. But data can go stale independently: a percentile computed
  on a series whose newest candle is three days old is a claim about three days ago wearing a
  present-tense sentence. `card.dataset.dataStale` is now separate from `card.dataset.stale`,
  because the two need **different actions**: "re-select / re-fetch" versus "refresh the data".
- **`server/freshness.py` — measured in bars, not seconds.** "Stale" means different things at
  15m and 4h, and a fixed seconds threshold would call every 4h series stale and every 15m
  series fresh. The tolerance is 2 bars, and the reason is written down: the newest candle is
  the *open* one.
- **A named reason, not a boolean:** `behind` / `ahead-of-clock` / `no-candles`. A candle from
  the future has no trustworthy age and must not read as "very fresh"; an empty series is a
  result, not an exception.
- **In the API:** both routes (`thresholds` and `evidence`) attach a `freshness` block, and a
  failure to assess does not take the numbers down with it
  (`{"stale": true, "reason": code}`).
- **In the dashboard:** the chip switches to "stale data" and the sentence carries **the
  arithmetic** ("the feed is 41.2 bars behind"), alongside "not applied". When the pair has
  moved too, the pair sentence comes first and the data staleness is mentioned with it. A
  response without a `freshness` block (an older backend) is treated as neither stale nor
  fresh — the chip simply stays in its normal state.
- **Tests:** 12 Python tests (`test_freshness.py`: the same age is fresh at 4h and stale at
  15m, the boundary is inclusive, a future candle, an empty series, an unknown timeframe,
  `age_bars` agreeing with its own seconds, presence on both routes) + 3 wiring tests + 3
  jsdom scenarios. Two deliberate mutations (collapsing data staleness into pair staleness,
  dropping the number from the sentence) turned a test red.

## 1.0.17

- **An evidence matrix with provenance.** `scripts/evidence_matrix.py` runs the paired
  comparison across 4 symbols × 3 timeframes and writes one artefact
  (`docs/evidence/adaptive-evidence-YYYY-MM-DD.json`) that states where it came from:
  `label`, `promotable`, `applied: false`, and the generation timestamp.
- **The rule the tests enforce:** in a file stamped `promotable: false`, no cell may carry a
  decision-grade verdict — all must stay `inconclusive`. The word `PASS` is banned from these
  files too, because in this repository it belongs to the promotion gate.
- **A named refusal is a row; an unnamed exception is an exit code.** `insufficient-data`,
  `no-fx` and `bad-factor` appear in the table and the run still succeeds; an unnamed failure
  (a dropped socket, say) exits 1 so it cannot hide inside a table.
- **Today's recorded run:** 12 cells, source `REFERENCE_DATA` (Nobitex is unreachable from
  the sandbox), **12 `inconclusive`** because one arm had fewer than 30 out-of-sample trades.
  Which is to say: the method works end to end and the higher bar reduced trades everywhere,
  but there is no verdict about which bar is better — and that is the correct output.
- **Bilingual documentation:** `docs/evidence.md` + `docs/evidence.en.md` (added to the
  bilingual test's `PAIRS`) with the venue command and the list of things these numbers
  cannot prove.

## 1.0.16

- **ADR-0021's technical prerequisite landed: the direction threshold is now a parameter.**
  `ta_engine.direction_for`, `ta_score` and `ta_score_series` accept `long_min` and
  `neutral_min`, **defaulting to the previous constants** — so no behaviour changed and
  every existing path produces the same numbers to the digit. The reason: while the LONG
  label was welded to the constant, testing a lower bar was meaningless ("no difference"
  meant "we changed nothing").
- **The browser twin names the same two numbers:** `nbx-core.js` now has `LONG_SCORE_MIN`
  and `NEUTRAL_SCORE_MIN`, and `TA.signalScore(candles, opts)` accepts overrides; no magic
  number survives in the label line. Two new tests in `test_single_source_constants.py`
  compare the values on both sides and pin the parameter's existence.
- **`lower-bar-untestable` is retired.** `adaptive_evidence` measures both directions, and
  each arm labels signals with the same bar its filter uses — an arm whose signal says LONG
  at 58 while the backtester filters at 68 tests neither number.
- **New named refusal: `bad-factor`.** A factor outside `[0.5, 2.0]` is not a threshold
  experiment any more but a different strategy, and calling it evidence would launder the
  difference; crossed bars (which make NEUTRAL unreachable) are refused at the engine
  boundary with a `ValueError`.
- **One claim withdrawn.** The first assumption was "a lower bar can only add trades". A
  test refused it (34 → 31 on a real sample): the monotonicity holds for **labels**, not for
  the trade count, because the walk-forward re-optimises the stop/target grid on the train
  slice and a different bar makes a different parameter set win. The test moved to the level
  where the claim is true: `LONG` and `LONG ∪ NEUTRAL` do not shrink under a lower bar.
- **CLI:** `scripts/adaptive_report.py --evidence [--factor X]` prints the same comparison
  on the command line, under the same rule: a verdict with its sample size, and "not
  applied" at the end.

## 1.0.15

- **The next question, in code: "would a higher bar have been better out-of-sample?"**
  `server/adaptive_evidence.py` runs a **paired** comparison: identical windows, identical
  parameter grid, identical costs, and exactly **one** variable (`min_score` = 68 versus
  `round(68×factor)`). Only evaluation-window numbers are reported.
- **New route:** `GET /api/adaptive/evidence/{symbol}?tf=&source=&limit=&factor=` — always
  `applied: false` and `promotable: false`.
- **Two named refusals in place of a number:** `no-op` for a factor of 1.0 (two identical
  runs are theatre, not evidence), and `lower-bar-untestable` for a factor below 1 — because
  `ta_engine` derives the LONG label from the constant itself, a lower bar adds no trades,
  and "no difference" there means "we changed nothing". Making it testable needs a
  structural change, written down in ADR-0021.
- **The verdict is conservative:** fewer than 3 windows or 30 out-of-sample trades in either
  arm → `inconclusive`; and naming a winner requires ΔPF ≥ 0.10 **and** Δexpectancy ≥
  0.05R. A profit-factor gain bought with collapsed expectancy is not an improvement.
- **Reference data never certifies:** on `source=reference` the verdict is capped at
  `inconclusive` with the reason attached; the arithmetic verdict, when clear, is kept aside
  in `verdict_capped`.
- **In the dashboard:** an "A/B evidence only" line in the same card — window count **with
  the window geometry**, `PF base ← higher`, ΔPF/ΔR, and the verdict. No verdict is shown
  without its sample size, and when the pair (symbol/timeframe/feed) moves, the evidence line
  says it is stale rather than silently surviving.
- **ADR-0021 "proposed":** the five simultaneous conditions for any future application, plus
  the technical prerequisite for a lower bar. The status is deliberately "proposed" and no
  path writes `LONG_SCORE_MIN`; `test_nothing_is_ever_applied_and_no_promotion_is_offered`
  keeps it that way.
- **Tests:** 9 new Python tests (`test_adaptive_evidence.py`: paired windows, a higher bar
  never adds trades, both named refusals, thin-sample conservatism, the reference-feed cap,
  `applied=false` on every path, determinism) + 4 wiring tests in
  `test_adaptive_ui_wiring.py` + 4 executable jsdom scenarios (a verdict with its sample
  size, a named refusal, going stale with the pair, and the repetition of "not applied" and
  "reference data cannot certify"). Two deliberate mutations (dropping the sample size from
  the window line, removing the reference-feed caveat) turned a test red.

## 1.0.14

- **The threshold card can no longer show one pair's numbers under another pair's header.**
  A measurement belongs to a *pair* — symbol, timeframe, feed — and those three controls sit
  next to the card. The measured pair now travels with the numbers: the moment the selection
  moves, the card says **"stale"** and names the drift
  (`BTCUSDT/15m/reference → BTCUSDT/4h/reference`), then re-measures after 700 ms. The old
  numbers stay on screen — they are still true for their own pair — but they may not wear
  the current header.
- **This is the 1.0.13 rule again, only quieter:** a number from one pair under another
  pair's header is the same lie as an unlabelled proposal, just whispered.
- **Nothing is requested until someone asks for a measurement.** Changing the
  symbol/timeframe before the first measurement does nothing: the card is evidence, not a
  poller.
- **Tests:** three new tests in `server/tests/test_adaptive_ui_wiring.py` (the stale label,
  the debounce, silence before the first request, stale numbers preserved) and three
  executable scenarios in `scripts/test_adaptive_card.cjs` (jsdom: going stale, naming the
  drift, re-measuring with `tf=4h`, and the absence of an unasked request). Both deliberate
  mutations — neutering the staleness check, deleting the silence guard — turned a test red.

## 1.0.13

- **A "thresholds and regime" card in the backtest lab.** The 1.0.12 measurement is now
  visible where it is needed: ATR / price, the ATR percentile, the regime, the entry
  factor, `LONG`/`NEUTRAL` as *live ← proposed*, the LONG share, and the number of scored
  bars. The candle source is read from the control next to the backtest, so measurement
  and backtest cannot end up on two different feeds.
- **The "not applied" label is part of the design, not a footnote.** ADR-0020's fence is
  enforced in the interface too: every card carries a "measurement only" chip and a
  "not applied — evidence only" line. A panel that shows a better-looking number without
  saying so is the moment a measurement becomes a silent policy.
- **A refusal never becomes a number.** When Nobitex is unreachable, or a rial market has
  no toman rate, the cells clear to `—` and the reason is named (`refused: no-fx`) —
  never a zero.
- **Nothing is requested on boot:** one light request when the lab tab is opened or the
  button pressed. `GET /api/adaptive/thresholds/{symbol}` is unchanged.
- **Two new guards:** `scripts/test_adaptive_card.cjs` (executes the real inline block in
  jsdom against a stubbed API: cells filled, the not-applied label, a named refusal, no
  zeros, and the request path) wired into CI; and `server/tests/test_adaptive_ui_wiring.py`
  (8 tests: the ids exist, both languages define the keys, and the card survives into the
  generated `nobitex-mobile.html`).
- **One operational lesson:** while proving the guard bites, `git checkout -- index.html`
  erased the newly written card, because it was not committed yet. It was rebuilt from the
  same scripts — and the experiment did prove the guard: renaming one id turned a test red.

## 1.0.12

- **The CSS build is deterministic.** Tailwind v4 scans every text file in the project,
  Python modules and ADRs included. One docstring sentence ("the factor would invert
  the order") pulled `.invert` into `tailwind.css` and turned CI's "generated files are
  current" step red — the build had become dependent on the wording of documentation.
  With `source(none)` and three explicit `@source` lines the stylesheet is a function of
  the page and its two engines only (7.2 KB of junk utilities dropped).
  `test_the_stylesheet_scans_only_the_page_and_its_engines` guards that boundary.
- **Signal thresholds depend on the timeframe — and nobody could see it (ADR-0020).**
  `LONG_SCORE_MIN = 68` is one number for every symbol and every timeframe, so "few
  signals today" could mean three different things: a quiet market, a low median
  score, or an unreachable threshold. `server/adaptive.py` separates them: the current
  ATR percentile, the volatility regime (calm/normal/volatile), and **how often the
  fixed threshold actually fires**.
- **No decision changed.** Every report returns `applied: false`; the proposal is
  evidence, not a behaviour change. Actually applying it needs its own ADR.
- **Measured on real data (reference feed, 340 bars):** the same 68 makes **40%** of
  15-minute bars LONG, 19.4% on 1h, 21.2% on 4h and 17.3% on the daily. One constant
  for all four is an unintended policy.
- **The proposal is bounded and ordered:** the factor is clamped to `[0.85, 1.25]`, a
  shorter timeframe never gets a lower bar, and a factor that would push `NEUTRAL`
  above `LONG` is refused as `band-collapsed` rather than reported.
- **`GET /api/adaptive/thresholds/{symbol}`** with `tf`, `source=nobitex|reference` and
  `limit`; plus **`scripts/adaptive_report.py`**, which prints the four-timeframe table.
  Named refusals: `insufficient-data`, `flat-market`, `bad-timeframe`, `bad-candles`,
  `band-collapsed`.
- **Fixes a real defect in the reference feed (1.0.10):** KuCoin's candle endpoint takes
  a **window**, not a count — a request for 700 bars quietly returned 100 and nobody
  noticed. It now pages (`startAt`/`endAt`, capped at `MAX_PAGES`), de-duplicates
  overlapping pages, and reports `requested`, `pages` and **`truncated`** in its
  metadata: a short series says it is short.
- 27 new tests: 24 in `server/tests/test_adaptive.py` and 3 paging tests in
  `server/tests/test_reference_feed.py`.

## 1.0.11

- **One page, one artifact (ADR-0019).** `nobitex-mobile.html` is not a second
  version: `scripts/build_standalone.py` builds it from `index.html` + 5 stylesheets +
  `nbx-core.js` + `nbx-app.js`, and all it does is inline. Undo that inlining and the
  two files are identical — there is **one responsive page**, not two versions in
  conflict. The artifact exists for three contexts that block subresources: a phone's
  `file://`, a preview iframe without network, and an air-gapped host.
- **New guard `server/tests/test_single_page.py`** (5 tests, no node needed): artifact
  equality after de-inlining, byte equality of the inlined CSS against the five source
  files, equality of the inlined JS against both engines, absence of mobile-only
  markup, and the online-logo call staying alive. A deliberate hand edit to the
  artifact turned two of them red.
- **A misdiagnosis corrected:** the dashboard does not orphan `setCoinMetadata`. The
  definition is in `index.html`; the call is in `nbx-app.js` (`loadCoinMetadata()`
  after `NBX.boot()` and hourly). Both icon layers are live — 40 bundled SVGs and
  CoinGecko logos from the server's disk cache — and the ten coins without a bundled
  SVG (TON, SHIB, NEAR, AXS, EGLD, HBAR, APT, ARB, OP, PEPE) are covered by the second.
  The new test stops that call from disappearing silently.

## 1.0.10

- **The dependency lock is repaired:** `package-lock.json` pinned an `@types/estree`
  version that was never published, so every `npm ci` in CI died with a 404 — which is
  what turned the `js` and `ui` jobs red. Pinned back to the published `1.0.9`.
- **A reference feed, so development outside Iran is possible again.** `apiv2.nobitex.ir`
  is unreachable (timeout), so `server/reference_feed.py` pulls candles from another public
  exchange. **KuCoin** is the default because it answers from this network; Binance returns
  **451** — the same problem under a different name. Routes: `GET /api/reference/status`,
  `GET /api/reference/candles/{symbol}`, `GET /api/reference/cross-check`.
- **A reference is not a substitute.** Every report from this path carries
  `source="reference"` and the gate returns a new `REFERENCE_DATA` state that can never be
  `PASS`; the arithmetic verdict is reported under `would_be`. A strategy validated on
  another venue's prices has not been validated on ours.
- **A rial market is derived, and only with an explicit rate.** `BTCIRT` has no USD
  counterpart; a series exists only via `toman_per_usdt` or `NBX_TOMAN_PER_USDT`, flagged
  `derived: true` and `quote_unit: "rial"`. Toman→rial goes through `RIAL_PER_TOMAN` so it
  matches the rest of the repository, and the "rial premium is zero" assumption is stated.
- **`POST /api/backtest/run` accepts a candle source:** `candles_source:
  "nobitex"|"reference"` (Nobitex by default). The response now separates `candles_source`,
  `reference` (provider/pair/derived metadata) and `upstream` — previously
  `provenance().source` overwrote the `source` key, losing the boundary between "where the
  candles came from" and "is the exchange alive".
- **`GET /api/reference/cross-check`:** venue price against reference price with `gap_pct`
  and an `aligned|wide|divergent` verdict — it surfaces a stale or mis-scaled feed, not an
  arbitrage.
- **Dashboard:** a "candles" selector in the backtest config, a violet "reference data" chip
  for `REFERENCE_DATA`, and the source named in the metadata line.
- **ADR-0014** (data honesty contract) amended in both languages: the network-access table,
  the four fences, and the two permitted uses.
- 14 new tests in `server/tests/test_reference_feed.py` over a mock transport — symbol and
  timeframe mapping, ascending order, **KuCoin's field order** (`o, c, h, l`, not
  `o, h, l, c`), refusal of a rial market without a rate, the rial scaling, the gate state,
  and the routes.

## 1.0.9

- **`npm run lint` was red and nobody had noticed:** `scripts/ui_smoke_test.js` carried a
  useless escape (`\"`) that eslint rejects. This release introduced it, so it is fixed
  here. The reason it stayed hidden is worth writing down: gate output was read through
  `tail -1`, and the trailing blank line hid the failure. Every gate now reports its own
  exit code.
- **The browser engine answered the intrabar question the opposite way from the server.**
  ADR-0009 §3 resolves intrabar ambiguity pessimistically (the path is unknowable, so the
  stop came first). Python did that; in `nbx-core.js` the test
  `if (tr.tp1 && c.h >= tr.tp1)` came **before** the stop check, so any candle that touched
  both levels was booked as a win. That is the one bias a backtest must never have — and it
  lived in the engine that produces the phone's offline numbers.
- **One rule now:** stop first, exit labelled `sl-ambiguous`, and `ambiguous_exits` counted.
- **`ambiguous_share` in both engines** (per window and in the aggregate) and **a ninth gate
  check:** `ambiguous_share_le_10`. If the assumption decides more than 10 % of exits, the
  expectancy describes the assumption as much as the market. On our own fixture that share is
  **50.9 %**.
- **Dashboard:** "ambiguous 50.9 %" in the gate bar, plus a Persian label for the new check.
- **Two-engine test:** `scripts/js_engine_parity.js` feeds one candle (touching both levels)
  to each engine and `server/tests/test_intrabar_parity.py` compares the answers; both say
  `sl-ambiguous`. To make the comparison possible the browser engine gained a `_signals`
  hook — the equivalent of Python's `signals=`.
- **ADR-0009 third amendment** (Persian + English), and the new check wired into CI and
  `npm run test:intrabar`.
- 5 new tests in `server/tests/test_intrabar_parity.py` and 2 in `scripts/js_broker_test.js`.

## 1.0.8

- **The backtest now says what it measured.** The live decision (ADR-0007) blends three
  components — technical 0.55, fundamentals 0.25, liquidity 0.20 — and vetoes can then pull
  the score below the promotion threshold. The backtest simulator replays the **technical**
  component only, because fundamentals and liquidity have no history in this repository.
  Until 1.0.7 the report left all of that unsaid and read "PF 1.42, gate: PASS" while having
  measured a quarter of the live rule.
- **`decision_basis` in every report and every gate verdict:** `components`, `weights`,
  `vetoes`, `live_weights`, `matches_live`. The config hash includes `basis`, so a report
  cannot drift away from the rule set it tested.
- **A `BASIS_CAVEAT` sentence is appended to the gate message** — after the reason, never
  instead of it. A `PASS` here means "the technical rules passed", not "the live composite
  passed".
- **Dashboard:** an amber "TA-only" chip beside the OOS chip, with the live weights in its
  tooltip.
- **The browser simulator** makes the same declaration and appends the same sentence; silence
  in an offline report made it look complete.
- **ADR-0009 second amendment** (Persian + English): why this was done, why — unlike
  `costs_modeled` — it does not reject the verdict (it is a scope of validity, not a
  numerical error), and what closing the gap requires (storing historical liquidity and
  fundamentals alongside candles).
- 9 new tests in `server/tests/test_backtest_basis.py` and one in `scripts/js_broker_test.js`,
  including one that keeps the declared live weights equal to the engine's `TA_W/FA_W/LIQ_W`.

## 1.0.7

- **Backtests no longer run cost-free.** `slippage_bps` defaulted to zero in three
  places — the `EventBacktester` constructor, `run_and_save`, and the body of
  `POST /api/backtest/run` (`b.get("slippage_bps", 0.0)`) — while `SLIP_BPS = 6` sat
  defined in the same file and read by nothing. Every default report, and every
  ADR-0009 gate verdict built on one, therefore described a market where orders fill
  at the exact price. The default is now 6 bps on every path: the simulator,
  `run_and_save`, `grid_search` and the browser simulator.
- **The gate gained an eighth check: `costs_modeled`.** A `slippage_bps=0` run is
  still allowed (to separate the effect of cost from the effect of the strategy) but
  it can no longer reach `PASS`; it is named in `failed` and the gate message says
  why. A frictionless run is optimistic, not conservative.
- **The report carries its cost model:** `costs: {slippage_bps, fee_pct, modeled}` in
  the report and in the file on disk, `slippage_bps` in the route response, and the
  config hash moves when the cost model moves — two runs that differ only in cost are
  two different experiments.
- **Dashboard:** a "slippage (bps)" input defaulting to 6 in the backtest config, the
  cost model shown in the gate bar (`6 bps`, or "no slippage"), and a Persian label
  for the new gate check.
- **The browser simulator now matches the server:** the same 6 bps, the fee from
  `PAPER_FEE_PCT` (instead of a second copy), and targets read from the incoming
  `tp1_r`/`tp2_r` — previously `1.5/2.5` were hard-coded and the operator's input was
  ignored.
- **ADR-0009 amended** (Persian + English): the "costs modelled" clause is now
  enforced, with a before/after table and the operating procedure at 0 and 25 bps.
- **README:** the current tag was corrected from `v1.0.4` to `v1.0.6` — it had been
  stale since the 1.0.5 release.
- 12 new tests in `server/tests/test_backtest_costs.py` and one in
  `scripts/js_broker_test.js`.

## 1.0.6

- The live take-profit ladder is no longer hidden: `GET /api/risk/state` publishes
  `caps.rrLevels` — the same rule we set for `minRR`, because a number a page warns
  about must come from the engine, not from a local copy.
- `NBX_RR_LEVELS` (e.g. `1.5,2.5`) lets an operator hand the backtest's winning ladder
  to the live plan deliberately. An unusable value (fewer than two levels,
  non-increasing, zero/negative or `nan`) is refused, the service keeps the documented
  default `1.2,2.0` and says so in the log; a wrong ladder is a wrong trade.
- In the no-backend case the browser broker now derives its default targets from that
  same ladder and the stop distance (`1.2R`, `2.0R`); it used to use three percentages
  (`1.045`/`1.075`) that landed near those ratios by luck.
- An ADR-0008 amendment (Persian and English) records why the live ladder and the
  backtest ladder are deliberately not the same, how to connect them operationally, and
  why automating that transfer is overfitting one step removed.
- Added `docs/rr-ladder-tuning.md` (Persian) and its English twin: how to tell whether one
  ladder really is better — the standard-error arithmetic (with 100 trades a gap under
  0.3R is noise), the data horizon per timeframe (2000-candle cap: `4h` ≈ 333 days,
  `15m` ≈ 21 days), the three fields that must be read together (`gate.state`,
  `param_stability`, the out-of-sample `aggregate`), the cross-market agreement rule,
  "a plateau, not a peak", and the revert rule to write before changing anything.
- Three new tests in `server/tests/test_single_source_constants.py` (the parser, reading
  it from the environment, and publishing it in `caps`) plus one in
  `scripts/js_broker_test.js` asserting the fallback targets are exactly `1.2R` and
  `2.0R` on both sides.

## 1.0.5

- Trading fees have one home: `server/fees.py`. The `0.002` was typed into
  `paper_trading.py`, `backtest.py`, `portfolio.py`'s default, the browser bundle
  (`PAPER_FEE_PCT`) and `scripts/check_preflight_parity.py` — five copies with nothing
  measuring that they agreed. One rate for maker and taker is deliberate: the
  exchange's current schedule is not verified in this repository, and inventing a
  split would be the fabricated number ADR-0014 forbids.
- The paper account's starting equity is aligned: `deploy/nobi.env.example` and
  `scripts/deploy_arvan.sh` shipped `10000` while the code, `server/.env.example` and
  the Windows guide said `100000`, so a fresh ArvanCloud install sized every position
  ten times smaller. All of them now come from one default
  (`fees.DEFAULT_EQUITY_USD`); existing installs are untouched.
- The dead `low-rr` gate now works: `_tp` hard-coded the take-profit levels, so the
  ratio was always exactly 2.0 and `MIN_RR=1.5` could never be crossed. The levels
  moved to `RiskConfig.rr_levels` (same default) so the warning can actually fire.
- New gate `server/tests/test_single_source_constants.py` (5 tests): one fee across
  broker/backtester/allocator, Python and JS agreeing on the fee, no new `0.002`
  copy, one starting equity across every install sample, and a `low-rr` warning that
  is reachable.
- Two gaps deliberately left open, recorded in
  `docs/reviews/2026-10-21-shared-constants-fa.md`: nothing feeds the backtest's best
  RR (`1.5/2.5`) into the live plan (`1.2/2.0`), and the browser broker falls back to
  percentage-based targets when there is no backend.

## 1.0.4

- Documentation is bilingual where it matters. The root README, the documentation map,
  the release guide and the changelog now have English twins (`README.en.md`,
  `docs/README.en.md`, `docs/releases.en.md`, `CHANGELOG.en.md`) with a language
  switcher at the top of each pair.
- ADR-0017 ("testing and review from inside the dashboard") had no English text; it now
  does (`docs/adr/en/ADR-0017-testing-and-review-inside-the-dashboard.md`).
- The English ADR-0013 existed twice: a full translation plus a second file that held
  only the 2026-10-20 amendment. The amendment was appended to the full translation and
  the duplicate removed, matching the Persian file where the amendment already lived in
  the same document.
- A new gate, `server/tests/test_docs_bilingual.py`, fails when an ADR number has two
  files in one language (the 0013 duplicate could not happen silently again), when a
  documented pair is missing, when a pair does not link to its other language, or when
  either side of a release-facing document stops carrying the current version number.
- The three guides an English-speaking operator actually needs are translated too:
  `docs/testing.en.md` (measuring against a machine that reaches Nobitex, the 45-panel
  probe, the browser fallbacks), `docs/coin-metadata.en.md` (where specifications come
  from, the logo cache, the security ceilings) and `docs/financial-display.en.md` (the
  display-unit contract). The stale "321 passed" in the testing guide is now 591.
- The documentation map now lists a bilingual coverage table: which documents exist in
  both languages and which are Persian-only today ("pending"), instead of leaving it to
  guesswork.

## 1.0.3

- The `ui smoke — jsdom` gate no longer pins the number of secret cards to 5. Adding
  `NOBITEX_API_SECRET` in 1.0.2 took the count to 6 and CI on `main` had been red ever
  since, while the page was healthy: all six cards rendered and all of them named the
  file they are read from. The gate now checks a floor of five cards, and the real
  condition — the number of cards equals the number of cards that state where their
  value is read from.
- The websocket status poll in `nbx-app.js` no longer throws when `NBX` itself is
  missing: the old guard was `!NBX.core`, which is a `TypeError` when `NBX` is
  undefined, thrown from inside a timer — nothing the page owns can catch it. If
  `nbx-core.js` failed to load, the page died on an uncaught exception (and the smoke
  test, which deliberately blanks `NBX`, failed spuriously about one run in three).
- The smoke harness is no longer killable by asynchronous noise: an exception or an
  unhandled rejection exits with code 2 and the message `harness crash`, and the jsdom
  window is closed before exiting.
- Release publishing converges on an existing release (`gh release edit` plus
  `gh release upload --clobber`) instead of failing on "already exists", and both paths
  verify that the tag points at the checked-out commit.

## 1.0.2

- Fixed the startup failure on a deployment: output directories (`candle_cache` and
  `backtest_reports`) are no longer created next to the source; the path comes from
  `NBX_CANDLE_CACHE` and `NBX_BT_DIR`, and with no writable path the process falls back
  to a temporary directory with a warning instead of a `PermissionError` at import time
  (with `ProtectSystem=strict` the service would not start). Shared logic lives in
  `server/storage.py`.
- Atomic paper-account writes: temporary file + `fsync` + `os.replace`, a `.bak` kept,
  recovery from the backup, and a damaged file quarantined instead of silently starting
  from zero; a `state_recovery` report appears in `/api/paper/metrics`.
- A per-address login rate cap on `/api/auth/login`, `/api/auth/register` and own
  password change (`NBX_LOGIN_RATE_LIMIT`, default 20 per minute) so that rotating
  usernames cannot make scrypt cost unbounded.
- Building the inline page moved out of the request path: `GET /` no longer runs
  `npm`/`build_standalone.py`; `NBX_AUTOBUILD_PAGE=1` builds once at startup and
  otherwise the last valid build is served with a warning.
- Regression tests in `server/tests/test_deploy_hardening.py` for the four items above
  (12 tests).

## 1.0.1

- Added the annotated tagging flow and GitHub Release publishing with changelog notes
  and the standalone mobile file.
- Product naming unified as nobitrader in the documentation, keeping the repository URL
  and the real deployment paths.