#!/usr/bin/env python3
"""Journal maintenance: measure what is big, delete what is dead, reclaim what was freed.

WP-2.4 / R-03. The measured problem (2026-12-27, box): `/srv/nobi-data/journal.db`
is **450,228,224 bytes** and nothing in the codebase ever deletes a row —
`grep -n 'DELETE FROM\\|VACUUM' server/journal.py` returns nothing. A signal that
was recorded on day one still costs disk on day two hundred, and the free pages of
every future delete would sit in the file forever.

Three separate jobs live here, because they have three different risk profiles and
only the first one is safe to run unattended:

  report   read-only. Sizes, row counts, age buckets, and how many rows are
           *prunable right now* under the current policy. This is the number that
           decides the policy; running it on the box is how the policy gets chosen
           instead of guessed.
  prune    deletes rows, in small committed batches, while the service is live.
  vacuum   reclaims the pages prune freed. `VACUUM` is the expensive half (it
           rewrites the whole file and needs roughly its size in free space), so it
           is gated: only when enough pages are actually free, at most once a week,
           and never without room on disk.

What is deleted, and why exactly that
-------------------------------------
`signal_log` rows older than `--max-age-days` (default 90) that have **no resolved
outcome** are dead weight: H1/H2/H3 have horizons of hours-to-seven-days, so a
signal from 90 days ago that still has no resolved outcome is never going to get
one. That is WP-2.1's `orphaned` population, and deleting it after a quarter is
also what makes the `due_unresolved` counter trustworthy — a number that only ever
grows is not a measurement.

Resolved rows are **kept**, because they *are* the measurement corpus (expectancy,
win rate, IC, the shadow arms). Deleting those is available as `--resolved-days`,
off by default, and it is a different decision: it trades history for disk.

`signal_shadow_outcomes` declares no foreign key, so a deleted `signal_log` row
does not cascade into it — orphans there are pure garbage and are collected on
every run. `signal_outcomes` and `signal_reviews` both declare
`ON DELETE CASCADE`, so they follow their signal, as long as the deleting
connection has `PRAGMA foreign_keys=ON` (it does).

Every run that changes something appends one `audit_log` row (`journal.prune`,
`journal.vacuum`) and two `journal_meta` markers, so "when did the DB last get
cleaned" is answerable from the DB itself rather than from a shell history.

Usage
-----
    python scripts/journal_maintenance.py report
    python scripts/journal_maintenance.py report --json
    python scripts/journal_maintenance.py prune --dry-run
    python scripts/journal_maintenance.py prune --max-age-days 90 --vacuum full

The database path resolves the same way the rest of the tooling does (WP-2.5 /
R-11): `--db` → `NBX_JOURNAL_DB` → `<repo>/server/journal.db`.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def default_db() -> Path:
    """`NBX_JOURNAL_DB` → `<repo>/server/journal.db`, resolved at call time.

    Read at call time, not import time: a service that is started with the variable
    and a shell that exports it later must resolve the same file, and a test that
    sets the variable must see it take effect.
    """
    return Path(os.getenv("NBX_JOURNAL_DB") or ROOT / "server" / "journal.db")

#: Deleting rows is irreversible, so the default age is conservative and the floor
#: exists to stop a typo (`--max-age-days 0`) from emptying the table.
DEFAULT_AGE_DAYS = 90
MIN_AGE_DAYS = 7

#: `audit_log` is the record of who pressed which button. Keep a year.
DEFAULT_AUDIT_DAYS = 365

#: Rows the journal has already declared unreachable — `void_reason='beyond-retention'`
#: from `mark_orphaned`, `symbol-left-universe` from `mark_void`. They are not pending,
#: they will never gain an outcome, and every reader filters them out. Seven days is
#: not a policy choice, it is the audit window: long enough to notice that
#: `mark_orphaned` froze more than it should have, short enough to stop paying for it.
DEFAULT_VOID_DAYS = 7

#: Rows whose direction is not LONG. `resolve_symbol` scores `direction='LONG'` only,
#: so these never resolve by design — on the box they were 87.8% of the table and
#: ~200 MB. Their scan-time twin already lives in `scan_candidates` and
#: `gate_verdict_reasons` with the gate verdicts attached, which is where regime
#: questions should be asked, so a month of the journal copy is generous.
DEFAULT_NOT_SCORED_DAYS = 30

#: Resolution of a signal, as a SQL predicate. A row is resolved when at least one
#: of its horizons has been measured; `resolved_at IS NULL` means it is pending.
_RESOLVED = ("EXISTS (SELECT 1 FROM signal_outcomes o "
             "WHERE o.signal_id = s.id AND o.resolved_at IS NOT NULL)")

#: Horizon metadata, duplicated on purpose: this script must keep working when the
#: app's own dependencies are broken (same reason `state_backup.py` is standalone),
#: so it does not import `journal`. `test_journal_maintenance.py` asserts these match
#: `journal.HORIZONS` / `journal.TF_SECONDS`, which is what makes the duplication safe.
HORIZONS = {"H1": 3_600, "H2": 86_400, "H3": 7 * 86_400}
TF_SECONDS = {"15m": 900, "1h": 3_600, "4h": 14_400, "D": 86_400}

#: Bars a resolve pass asks for: `main.journal_resolve` calls
#: `get_candles_ex(symbol, timeframe, 1200)` for every timeframe.
FETCH_BARS = 1200

#: Bars the venue actually serves per timeframe — **measured on the box 2026-12-28** by
#: asking for `FETCH_BARS` and reading back how many arrived and how far they reach:
#:
#:   15m    666 bars     6.9 d   Nobitex documents 7 days for 1/5/15/30m; 666 is under it
#:   1h    1200 bars    50.0 d   equals the request, so the venue holds *at least* this
#:   4h    1200 bars   200.0 d   same: the request is the binding limit, not the venue
#:   D      987 bars     2.7 y   the venue's own end of history for BTCIRT
#:
#: One window for every timeframe was wrong in **both** directions: it called 1h rows
#: older than 6.9 days unreachable (1h reaches back 50) and it called H3 unreachable on
#: 1h/4h/D (673 bars is a third of the 1h window, so H3 is produced there). Only 15m
#: binds, and it binds by 7 bars — that is the whole finding, and it is invisible if the
#: number is shared.
RETENTION_BARS = {"15m": 666, "1h": 1200, "4h": 1200, "D": 987}


def resolve_window_bars(timeframe: str) -> int:
    """Bars one resolve pass can see for ``timeframe``: requested, capped by retention."""
    return min(FETCH_BARS, RETENTION_BARS.get(timeframe, FETCH_BARS))


def horizon_supported(timeframe: str, key: str) -> bool:
    """Whether ``timeframe`` can express the wall-clock horizon exactly.

    Duplicated from `journal.horizon_supported` on purpose (this script must run
    when the app's dependencies are broken); `test_journal_maintenance.py` pins the
    two together. One hour cannot be measured with 4h candles, so H1 is absent on
    4h and H1/H2 are absent on D.
    """
    seconds = HORIZONS.get(key)
    step = TF_SECONDS.get(timeframe)
    return bool(seconds and step and seconds >= step and seconds % step == 0)


def youngest_supported_bars(timeframe: str) -> int:
    """Bars before the *first* horizon this timeframe can represent matures.

    The "resolvable now" bucket used H1 for every timeframe, which labelled a 4h
    row two hours old as "some horizon can still be filled" when in fact nothing
    can be produced from it for another 20 hours — H1 does not exist on 4h. On D
    the first observable horizon is H2 (one bar); H1 does not exist there either.
    """
    step = TF_SECONDS.get(timeframe, 900)
    seconds = min(
        (sec for key, sec in HORIZONS.items() if horizon_supported(timeframe, key)),
        default=min(HORIZONS.values()),
    )
    return max(1, round(seconds / step))

#: The only direction `journal.resolve_symbol` scores, because only a LONG has a
#: tradeable R. Every other row is journalled for research and never resolved; a
#: percentage computed over all of them measures the scanner's emit mix, not the
#: resolver's health.
SCOREABLE_DIRECTION = "LONG"

#: `journal.signal_evidence` — the view the resolver selects from — hides IRT rows
#: whose `price_contract` is NULL or anything else. A row hidden there is invisible
#: to `resolve_symbol`, so it can never gain an outcome.
IRT_PRICE_CONTRACT = "irt-toman-v2"

#: Timer-ish keys kept in journal_meta, so a restart does not forget the schedule.
META_LAST_PRUNE = "maintenance.last_prune_at"
META_LAST_VACUUM = "maintenance.last_full_vacuum_at"

#: Two independent reasons to rewrite the file, both measured on a synthetic
#: 120,000-row journal (2026-12-27): deleting 25% of the rows raised the freelist by
#: only 24 pages (0.5%) — a page loses a quarter of its rows and stays in use — yet a
#: VACUUM then shrank the file by 27.8% (20.02 MB → 14.46 MB). So "few free pages"
#: does not mean "nothing to reclaim", and gating on the freelist alone would never
#: vacuum a journal maintained by age. Either trigger is enough:
#:
#:   MIN_FREELIST_PCT   whole pages were freed (typical when a contiguous old range
#:                      is deleted, which is exactly what `--max-age-days` does)
#:   MIN_DELETED_PCT    this run removed a tenth of the table, so the file is now
#:                      mostly half-empty pages
MIN_FREELIST_PCT = 15.0
MIN_DELETED_PCT = 10.0
VACUUM_INTERVAL_S = 7 * 86400


def _now_ts() -> int:
    return int(time.time())


def _iso(ts: float | None) -> str | None:
    if ts in (None, ""):
        return None
    return datetime.fromtimestamp(float(ts), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mb(num: float | int | None) -> float | None:
    return None if num is None else round(float(num) / 1048576.0, 2)


def resolve_db(explicit: str | Path | None) -> Path:
    """`--db` → `NBX_JOURNAL_DB` → `<repo>/server/journal.db`, like every other tool."""
    return (Path(explicit) if explicit else default_db()).expanduser()


def _connect(path: Path, *, readonly: bool) -> sqlite3.Connection:
    if readonly:
        uri = path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    # Cascade is the whole safety argument for deleting a signal: without it the
    # outcomes and reviews survive their parent as silent orphans.
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _footprint(conn: sqlite3.Connection, table: str) -> int | None:
    """Bytes held by a table plus its indexes, or None when dbstat is unavailable."""
    try:
        row = conn.execute(
            "SELECT SUM(pgsize) FROM dbstat WHERE name IN ("
            "  SELECT name FROM sqlite_master WHERE type='table' AND name=? "
            "  UNION SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=?)",
            (table, table),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    value = row[0] if row else None
    return int(value) if value is not None else None


def _object_sizes(conn: sqlite3.Connection) -> list[dict[str, Any]] | None:
    """Every table/index by bytes, largest first. None when dbstat is unavailable.

    Not every SQLite build ships the dbstat vtab; the report then says so instead
    of pretending the byte breakdown is unknown-but-empty.
    """
    try:
        rows = conn.execute(
            "SELECT d.name AS name, SUM(d.pgsize) AS bytes, "
            "       COALESCE((SELECT m.tbl_name FROM sqlite_master m WHERE m.name = d.name),"
            "                d.name) AS owner "
            "FROM dbstat d GROUP BY d.name ORDER BY bytes DESC"
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    return [{"owner": r["owner"], "name": r["name"], "bytes": int(r["bytes"] or 0),
             "mb": _mb(r["bytes"] or 0)} for r in rows]


def _table_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    for name in names:
        try:
            count = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
        except sqlite3.Error as exc:                       # pragma: no cover - corrupt
            out.append({"table": name, "rows": None, "error": str(exc)})
            continue
        out.append({"table": name, "rows": int(count)})
    return out


def _signal_log_stats(conn: sqlite3.Connection, max_age_days: int,
                      audit_days: int) -> dict[str, Any]:
    if not _table_exists(conn, "signal_log"):
        return {"present": False}
    now = _now_ts()
    cutoff = now - max_age_days * 86400
    resolved_row = conn.execute(
        f"SELECT COUNT(*) FROM signal_log s WHERE {_RESOLVED}").fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM signal_log").fetchone()[0]
    oldest = conn.execute("SELECT MIN(ts), MAX(ts) FROM signal_log").fetchone()
    stale = conn.execute(
        f"SELECT COUNT(*) FROM signal_log s WHERE s.ts < ? AND NOT {_RESOLVED}",
        (cutoff,)).fetchone()[0]
    stale_resolved = conn.execute(
        f"SELECT COUNT(*) FROM signal_log s WHERE s.ts < ? AND {_RESOLVED}",
        (cutoff,)).fetchone()[0]
    # Monthly buckets: the question "is the journal growing or levelling off" is
    # answered by shape, not by the total.
    buckets = []
    for row in conn.execute(
        "SELECT strftime('%Y-%m', s.ts, 'unixepoch') AS month, COUNT(*) AS n, "
        f"       SUM(CASE WHEN {_RESOLVED} THEN 1 ELSE 0 END) AS resolved "
        "FROM signal_log s GROUP BY month ORDER BY month"
    ):
        buckets.append({"month": row["month"], "rows": int(row["n"]),
                        "resolved": int(row["resolved"] or 0),
                        "unresolved": int(row["n"] - (row["resolved"] or 0))})
    shadow_orphans = None
    if _table_exists(conn, "signal_shadow_outcomes"):
        shadow_orphans = conn.execute(
            "SELECT COUNT(*) FROM signal_shadow_outcomes WHERE signal_id NOT IN "
            "(SELECT id FROM signal_log)").fetchone()[0]
    audit = {"present": False}
    if _table_exists(conn, "audit_log"):
        audit_cutoff = now - audit_days * 86400
        audit = {
            "present": True,
            "rows": int(conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]),
            "older_than_policy": int(conn.execute(
                "SELECT COUNT(*) FROM audit_log WHERE ts < ?", (audit_cutoff,)
            ).fetchone()[0]),
        }
    footprint = _footprint(conn, "signal_log")
    per_row = None
    if footprint and total:
        per_row = footprint / total
    return {
        "present": True,
        "rows": int(total),
        "resolved": int(resolved_row),
        "unresolved": int(total - resolved_row),
        "oldest": _iso(oldest[0]),
        "newest": _iso(oldest[1]),
        "bytes": footprint,
        "mb": _mb(footprint),
        "bytes_per_row": None if per_row is None else round(per_row, 1),
        "by_month": buckets,
        "prunable_unresolved": int(stale),
        "prunable_resolved": int(stale_resolved),
        "est_reclaimable_bytes": None if per_row is None else int(per_row * stale),
        "shadow_orphans": shadow_orphans,
        "audit_log": audit,
        "cutoff": _iso(cutoff),
        "max_age_days": max_age_days,
    }


def _resolution_stats(conn: sqlite3.Connection, now: int | None = None) -> dict[str, Any]:
    """Why the unresolved rows are unresolved — measured, per timeframe.

    Four causes, four different fixes, so they are counted apart:

    ``hidden_by_view``  the row is IRT but its `price_contract` is not the current
                        contract, so `signal_evidence` hides it from `resolve_symbol`
                        forever. No amount of waiting helps.
    ``beyond_window``   the row's bar is older than what this timeframe actually gets
                        (`resolve_window_bars`: 666 bars of 15m, 1200 of 1h/4h, 987 of
                        D), so it can never be in a dataframe again. This is WP-2.1's
                        `orphaned` population.
    ``resolvable``      some horizon can still be filled: the row is inside the
                        window and old enough for at least H1. A large number here is
                        a scheduling defect, not math.
    ``too_young``       not even H1's few bars have elapsed. Correct behaviour.
    ``not_scored``      the row's direction is not LONG. `resolve_symbol` only scores
                        ``direction='LONG'`` (only a LONG has a tradeable R), so these
                        rows are not late, they are never scored — 87.8% of the box
                        journal's 15m rows were `EXIT` and 6.0% `NEUTRAL`, against
                        6.3% `LONG`.

    The last bucket is why the headline percentage has to be read against the LONG
    population and nothing else. On the box (2026-12-28) 94% of rows had no resolved
    outcome, which looked like a resolver defect; 99.5% of the `LONG` rows were in
    fact resolved, and inside the 6.9-day window 3,924 of 3,935. A "resolution rate"
    over every row measures how often the scanner emits non-tradeable rows, not how
    healthy the resolver is.

    "Resolvable" deliberately does **not** mean "H3 is reachable": on 15m the venue
    serves 666 bars and H3 needs 673, so an H3-based band would be empty and would
    hide the rows whose H1/H2 are still obtainable. On 1h/4h/D the same question
    answers *yes* (673 bars fits inside 1200/1200/987), which is why the window is
    per-timeframe and `h3_reachable` is reported next to it instead of being folded
    into the buckets: it is a fact about the source, not about the rows.
    """
    now = now or _now_ts()
    if not _table_exists(conn, "signal_log"):
        return {"present": False}

    def bucket_template() -> dict[str, Any]:
        return {"rows": 0, "resolved": 0, "hidden_by_view": 0, "too_young": 0,
                "beyond_window": 0, "resolvable": 0, "not_scored": 0,
                "long_rows": 0, "long_resolved": 0}

    per_tf: dict[str, dict[str, Any]] = {}
    for row in conn.execute(
            "SELECT timeframe AS tf, COUNT(*) AS n FROM signal_log GROUP BY timeframe"):
        per_tf[row["tf"]] = {**bucket_template(), "rows": int(row["n"])}
    for row in conn.execute(
            "SELECT timeframe AS tf, COUNT(*) AS n FROM signal_log s "
            f"WHERE {_RESOLVED} GROUP BY timeframe"):
        per_tf.setdefault(row["tf"], bucket_template())["resolved"] = int(row["n"])
    # The population a resolution rate can honestly be computed over. Rows in any
    # other direction are journalled for research and never get an outcome.
    for row in conn.execute(
            "SELECT timeframe AS tf, COUNT(*) AS n, "
            f"       SUM(CASE WHEN {_RESOLVED} THEN 1 ELSE 0 END) AS resolved "
            "FROM signal_log s WHERE s.direction='LONG' GROUP BY timeframe"):
        bucket = per_tf.setdefault(row["tf"], bucket_template())
        bucket["long_rows"] = int(row["n"])
        bucket["long_resolved"] = int(row["resolved"] or 0)
    for row in conn.execute(
            "SELECT timeframe AS tf, COUNT(*) AS n FROM signal_log WHERE symbol LIKE "
            "'%IRT' AND (price_contract IS NULL OR price_contract != ?) GROUP BY timeframe",
            (IRT_PRICE_CONTRACT,)):
        per_tf.setdefault(row["tf"], bucket_template())["hidden_by_view"] = int(row["n"])

    # Every unresolved row the resolver can actually see lands in exactly one timing
    # bucket; the rows it cannot see at all are the `hidden_by_view` column.
    pending = conn.execute(
        "SELECT timeframe AS tf, ts AS ts, direction AS dir FROM signal_log s "
        f"WHERE NOT {_RESOLVED} AND NOT (s.symbol LIKE '%IRT' "
        "AND (s.price_contract IS NULL OR s.price_contract != ?))",
        (IRT_PRICE_CONTRACT,)).fetchall()
    for row in pending:
        bucket = per_tf.setdefault(row["tf"], bucket_template())
        if row["dir"] != SCOREABLE_DIRECTION:
            # Not a timing question at all: it will never be scored, so its age is
            # irrelevant and counting it as "resolvable" inflates a defect that is
            # not there.
            bucket["not_scored"] += 1
            continue
        step = TF_SECONDS.get(row["tf"], 900)
        age_bars = (now - int(row["ts"])) // step
        min_bars = youngest_supported_bars(row["tf"])
        if age_bars < min_bars:
            bucket["too_young"] += 1
        elif age_bars >= resolve_window_bars(row["tf"]):
            bucket["beyond_window"] += 1
        else:
            bucket["resolvable"] += 1

    by_horizon = {r["horizon_key"]: int(r["n"]) for r in conn.execute(
        "SELECT horizon_key, COUNT(*) AS n FROM signal_outcomes GROUP BY horizon_key")}
    by_tf = []
    for tf in sorted(per_tf, key=lambda k: -per_tf[k]["rows"]):
        bucket = dict(per_tf[tf])
        step = TF_SECONDS.get(tf, 900)
        bucket["tf"] = tf
        window = resolve_window_bars(tf)
        bucket["window_bars"] = window
        bucket["window_days"] = round(window * step / 86400, 1)
        bucket["h3_bars_needed"] = max(1, round(HORIZONS["H3"] / step)) + 1
        bucket["h3_reachable"] = bucket["h3_bars_needed"] <= window
        bucket["long_resolution_pct"] = (
            round(100 * bucket["long_resolved"] / bucket["long_rows"], 1)
            if bucket["long_rows"] else None)
        by_tf.append(bucket)
    hidden = sum(b["hidden_by_view"] for b in by_tf)
    return {
        "present": True,
        "by_horizon": by_horizon,
        "by_timeframe": by_tf,
        "hidden_by_view": int(hidden),
        "price_contract_expected": IRT_PRICE_CONTRACT,
        "scoreable_direction": SCOREABLE_DIRECTION,
        "fetch_bars": FETCH_BARS,
        "retention_bars": dict(RETENTION_BARS),
    }


def report(db: Path, *, max_age_days: int = DEFAULT_AGE_DAYS,
           audit_days: int = DEFAULT_AUDIT_DAYS) -> dict[str, Any]:
    if not db.exists():
        raise FileNotFoundError(f"journal database not found: {db}")
    conn = _connect(db, readonly=True)
    try:
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
        auto_vacuum = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
        payload: dict[str, Any] = {
            "db": str(db),
            "bytes": db.stat().st_size,
            "mb": _mb(db.stat().st_size),
            "wal_bytes": (db.with_name(db.name + "-wal").stat().st_size
                          if db.with_name(db.name + "-wal").exists() else 0),
            "page_size": page_size,
            "pages": page_count,
            "free_pages": freelist,
            "freelist_pct": round(freelist / page_count * 100, 1) if page_count else 0.0,
            "reclaimable_bytes": freelist * page_size,
            "reclaimable_mb": _mb(freelist * page_size),
            "auto_vacuum": auto_vacuum,
            "integrity": conn.execute("PRAGMA quick_check").fetchone()[0],
            "objects": _object_sizes(conn),
            "tables": _table_rows(conn),
            "journal": _signal_log_stats(conn, max_age_days, audit_days),
            "resolution": _resolution_stats(conn),
            "disk_free_bytes": shutil.disk_usage(db.parent).free,
            "at": _iso(_now_ts()),
        }
    finally:
        conn.close()
    disk_free = payload["disk_free_bytes"]
    # A full VACUUM needs room for a second copy of the file while it runs.
    payload["vacuum_headroom_ok"] = bool(disk_free > payload["bytes"] * 1.2)
    return payload


def _pages(conn: sqlite3.Connection) -> dict[str, int]:
    """page_size / page_count / freelist_count — the file's own account of itself."""
    return {
        "page_size": int(conn.execute("PRAGMA page_size").fetchone()[0]),
        "pages": int(conn.execute("PRAGMA page_count").fetchone()[0]),
        "free_pages": int(conn.execute("PRAGMA freelist_count").fetchone()[0]),
    }


def _count_candidates(conn: sqlite3.Connection, *, cutoff: int, resolved_cutoff: int | None,
                      batch: int) -> dict[str, int]:
    unresolved = conn.execute(
        f"SELECT COUNT(*) FROM signal_log s WHERE s.ts < ? AND NOT {_RESOLVED}",
        (cutoff,)).fetchone()[0]
    resolved = 0
    if resolved_cutoff is not None:
        resolved = conn.execute(
            f"SELECT COUNT(*) FROM signal_log s WHERE s.ts < ? AND {_RESOLVED}",
            (resolved_cutoff,)).fetchone()[0]
    return {"unresolved": int(unresolved), "resolved": int(resolved), "batch": batch}


def _void_where(cutoff: int | None) -> tuple[str, tuple]:
    """Rows the journal itself declared unreachable, older than ``cutoff``.

    `NOT {_RESOLVED}` is not decoration: `mark_void` can freeze a row that already
    has an H1 (it only skips rows with an H2), and that H1 is real evidence.
    """
    return (f"s.ts < ? AND s.void_reason IS NOT NULL AND NOT {_RESOLVED}",
            (int(cutoff or 0),))


def _not_scored_where(cutoff: int | None) -> tuple[str, tuple]:
    """Rows whose direction is never scored, older than ``cutoff``.

    Voided rows are excluded so the two classes cannot count the same row twice and
    the numbers in the report add up to what was deleted.
    """
    return (f"s.ts < ? AND s.direction != ? AND s.void_reason IS NULL AND NOT {_RESOLVED}",
            (int(cutoff or 0), SCOREABLE_DIRECTION))


def _count_where(conn: sqlite3.Connection, where: str, params: tuple) -> int:
    return int(conn.execute(
        f"SELECT COUNT(*) FROM signal_log s WHERE {where}", params).fetchone()[0])


def _delete_batches(conn: sqlite3.Connection, where: str, params: tuple,
                    *, batch: int, pause: float, max_batches: int,
                    label: str = "signal_log", progress_every: float = 15.0) -> int:
    """Delete in committed batches, resuming each batch where the last one stopped.

    Keyset, not restart-from-scratch: `AND s.id > ?` with the last deleted id means
    the next batch never re-walks what the previous one walked. The earlier version
    re-ran the same filtered SELECT from the beginning every time, which is the
    difference between one pass over the table and one pass per batch.

    Progress goes to stderr every `progress_every` seconds. This is not cosmetic:
    on 2026-12-28 a run sat silent for eleven minutes and the only way to tell it
    apart from a hung process was `/proc/<pid>/io`. stdout stays reserved for the
    `--json` payload.
    """
    total = 0
    batches = 0
    last_id = 0
    started = time.time()
    reported = started
    while True:
        if max_batches and batches >= max_batches:
            break
        rows = conn.execute(
            f"SELECT s.id FROM signal_log s WHERE {where} AND s.id > ? ORDER BY s.id LIMIT ?",
            (*params, last_id, batch)).fetchall()
        if not rows:
            break
        ids = [int(r[0]) for r in rows]
        last_id = ids[-1]
        conn.executemany("DELETE FROM signal_log WHERE id = ?", [(i,) for i in ids])
        conn.commit()
        total += len(ids)
        batches += 1
        now = time.time()
        if now - reported >= progress_every:
            reported = now
            print(f"[prune] {label}: {total} rows, {batches} batches, "
                  f"{now - started:.0f}s", file=sys.stderr, flush=True)
        if len(ids) < batch:
            break
        if pause:
            time.sleep(pause)
    if total:
        print(f"[prune] {label}: done, {total} rows in {batches} batches, "
              f"{time.time() - started:.1f}s", file=sys.stderr, flush=True)
    return total


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    if not _table_exists(conn, "journal_meta"):
        return
    conn.execute(
        "INSERT INTO journal_meta(key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, _now_ts()))
    conn.commit()


def _get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    if not _table_exists(conn, "journal_meta"):
        return None
    row = conn.execute("SELECT value FROM journal_meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _audit(conn: sqlite3.Connection, action: str, detail: dict[str, Any]) -> None:
    if not _table_exists(conn, "audit_log"):
        return
    conn.execute(
        "INSERT INTO audit_log(ts, action, actor, result, detail) VALUES (?,?,?,?,?)",
        (_now_ts(), action, "journal_maintenance", "ok",
         json.dumps(detail, ensure_ascii=False, default=str)))
    conn.commit()


def vacuum(db: Path, mode: str, *, force: bool = False,
           min_freelist_pct: float = MIN_FREELIST_PCT,
           deleted_pct: float | None = None,
           min_deleted_pct: float = MIN_DELETED_PCT) -> dict[str, Any]:
    """Reclaim freed pages: `none`, `incremental`, or `full` (gated + rate-limited)."""
    if mode == "none":
        return {"mode": "none", "ran": False, "reason": "not-requested"}
    size = db.stat().st_size
    conn = _connect(db, readonly=True)
    try:
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
        auto_vacuum = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
        last_full = _get_meta(conn, META_LAST_VACUUM)
    finally:
        conn.close()
    freelist_pct = round(freelist / page_count * 100, 1) if page_count else 0.0
    headroom = shutil.disk_usage(db.parent).free
    verdict: dict[str, Any] = {
        "mode": mode, "ran": False, "freelist_pct": freelist_pct,
        "free_pages": freelist, "auto_vacuum": auto_vacuum,
        "bytes_before": size, "disk_free_bytes": headroom,
        "deleted_pct": None if deleted_pct is None else round(deleted_pct, 1),
    }
    if mode == "incremental":
        if auto_vacuum != 1:
            verdict["reason"] = "no-op: auto_vacuum=0, pages stay on the freelist"
            return verdict
        conn = _connect(db, readonly=False)
        try:
            conn.execute("PRAGMA incremental_vacuum")
            conn.commit()
        finally:
            conn.close()
        verdict["ran"] = True
        return verdict
    # mode == "full"
    worth_it = (freelist_pct >= min_freelist_pct
                or (deleted_pct is not None and deleted_pct >= min_deleted_pct))
    if not force and not worth_it:
        verdict["reason"] = (
            f"skipped: {freelist_pct}% free pages (< {min_freelist_pct}%) and "
            + ("nothing deleted in this run" if deleted_pct is None
               else f"{deleted_pct:.1f}% of the table deleted (< {min_deleted_pct}%)"))
        return verdict
    if not force and last_full:
        try:
            age = _now_ts() - int(float(last_full))
        except (TypeError, ValueError):
            age = VACUUM_INTERVAL_S + 1
        if age < VACUUM_INTERVAL_S:
            verdict["reason"] = (f"skipped: last full vacuum {int(age // 3600)}h ago "
                                 f"(interval {VACUUM_INTERVAL_S // 86400}d)")
            return verdict
    if not force and headroom < size * 1.2:
        verdict["reason"] = ("skipped: VACUUM needs ~1.2x the file size free "
                             f"({headroom // 1048576} MB free, "
                             f"{int(size * 1.2) // 1048576} MB needed)")
        return verdict
    # A separate connection with implicit transactions off: VACUUM cannot run inside
    # one, and the batched deletes above committed already, so there is nothing to lose.
    conn = sqlite3.connect(db, timeout=60, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=60000")
        started = time.monotonic()
        conn.execute("VACUUM")
        verdict["seconds"] = round(time.monotonic() - started, 1)
        verdict["ran"] = True
        verdict["bytes_after"] = db.stat().st_size
        verdict["bytes_reclaimed"] = size - verdict["bytes_after"]
        conn.execute(
            "INSERT INTO journal_meta(key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (META_LAST_VACUUM, str(_now_ts()), _now_ts()))
    finally:
        conn.close()
    return verdict


def prune(db: Path, *, max_age_days: int = DEFAULT_AGE_DAYS,
          resolved_days: int | None = None, audit_days: int | None = DEFAULT_AUDIT_DAYS,
          void_days: int | None = DEFAULT_VOID_DAYS,
          not_scored_days: int | None = DEFAULT_NOT_SCORED_DAYS,
          dry_run: bool = False, batch: int = 2000, pause: float = 0.02,
          max_batches: int = 0, vacuum_mode: str = "none",
          force: bool = False, force_vacuum: bool = False) -> dict[str, Any]:
    if max_age_days < MIN_AGE_DAYS and not force:
        raise ValueError(f"--max-age-days below {MIN_AGE_DAYS} needs --force")
    for name, value in (("void_days", void_days), ("not_scored_days", not_scored_days)):
        if value is not None and value < MIN_AGE_DAYS and not force:
            raise ValueError(f"--{name.replace('_', '-')} below {MIN_AGE_DAYS} needs --force")
    if not db.exists():
        raise FileNotFoundError(f"journal database not found: {db}")
    now = _now_ts()
    cutoff = now - max_age_days * 86400
    resolved_cutoff = now - resolved_days * 86400 if resolved_days else None
    void_cutoff = now - void_days * 86400 if void_days else None
    not_scored_cutoff = now - not_scored_days * 86400 if not_scored_days else None
    result: dict[str, Any] = {
        "db": str(db), "dry_run": dry_run, "at": _iso(now),
        "max_age_days": max_age_days, "resolved_days": resolved_days,
        "audit_days": audit_days, "cutoff": _iso(cutoff),
        "void_days": void_days, "not_scored_days": not_scored_days,
    }
    conn = _connect(db, readonly=False)
    try:
        before = _signal_log_stats(conn, max_age_days, audit_days or DEFAULT_AUDIT_DAYS)
        pages_before = _pages(conn)
        result["before_file_mb"] = _mb(pages_before["pages"] * pages_before["page_size"])
        candidates = _count_candidates(conn, cutoff=cutoff, resolved_cutoff=resolved_cutoff,
                                       batch=batch)
        void_candidates = _count_where(conn, *_void_where(void_cutoff))
        not_scored_candidates = _count_where(conn, *_not_scored_where(not_scored_cutoff))
        per_row = before.get("bytes_per_row") or 0
        orphans = 0
        if _table_exists(conn, "signal_shadow_outcomes"):
            orphans = conn.execute(
                "SELECT COUNT(*) FROM signal_shadow_outcomes WHERE signal_id NOT IN "
                "(SELECT id FROM signal_log)").fetchone()[0]
        audit_candidates = 0
        if audit_days and _table_exists(conn, "audit_log"):
            audit_candidates = conn.execute(
                "SELECT COUNT(*) FROM audit_log WHERE ts < ?",
                (now - audit_days * 86400,)).fetchone()[0]
        if dry_run:
            planned = (candidates["unresolved"] + candidates["resolved"]
                       + void_candidates + not_scored_candidates)
            result["plan"] = {
                "signal_log_unresolved": candidates["unresolved"],
                "signal_log_resolved": candidates["resolved"],
                "signal_log_voided": void_candidates,
                "signal_log_not_scored": not_scored_candidates,
                "shadow_orphans": int(orphans),
                "audit_rows": int(audit_candidates),
                "est_freed_bytes": int(planned * per_row),
                "est_freed_mb": None if not per_row else _mb(planned * per_row),
                "rows_scanned": before.get("rows"),
            }
            result["vacuum"] = {"mode": vacuum_mode, "ran": False, "reason": "dry-run"}
            return result
        # Order matters: the two tiered classes go first so their rows are not counted
        # twice by the age rule below, and every class keeps rows that carry an
        # outcome — a resolved row is evidence at any age.
        deleted_voided = 0
        if void_cutoff is not None:
            deleted_voided = _delete_batches(
                conn, *_void_where(void_cutoff),
                batch=batch, pause=pause, max_batches=max_batches,
                label="voided")
        deleted_not_scored = 0
        if not_scored_cutoff is not None:
            deleted_not_scored = _delete_batches(
                conn, *_not_scored_where(not_scored_cutoff),
                batch=batch, pause=pause, max_batches=max_batches,
                label="never-scored")
        deleted_unresolved = _delete_batches(
            conn, f"s.ts < ? AND NOT {_RESOLVED}", (cutoff,),
            batch=batch, pause=pause, max_batches=max_batches,
            label="unresolved")
        deleted_resolved = 0
        if resolved_cutoff is not None:
            deleted_resolved = _delete_batches(
                conn, f"s.ts < ? AND {_RESOLVED}", (resolved_cutoff,),
                batch=batch, pause=pause, max_batches=max_batches,
                label="resolved")
        deleted_orphans = 0
        if orphans and _table_exists(conn, "signal_shadow_outcomes"):
            while True:
                cur = conn.execute(
                    "DELETE FROM signal_shadow_outcomes WHERE signal_id IN ("
                    "SELECT signal_id FROM signal_shadow_outcomes WHERE signal_id NOT IN "
                    "(SELECT id FROM signal_log) LIMIT ?)", (batch,))
                gone = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                conn.commit()
                deleted_orphans += gone
                if gone < batch:
                    break
        deleted_audit = 0
        if audit_candidates:
            while True:
                cur = conn.execute(
                    "DELETE FROM audit_log WHERE id IN ("
                    "SELECT id FROM audit_log WHERE ts < ? LIMIT ?)",
                    (now - (audit_days or 0) * 86400, batch))
                gone = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                conn.commit()
                deleted_audit += gone
                if gone < batch:
                    break
        _set_meta(conn, META_LAST_PRUNE, str(now))
        result["deleted"] = {
            "signal_log_voided": deleted_voided,
            "signal_log_not_scored": deleted_not_scored,
            "signal_log_unresolved": deleted_unresolved,
            "signal_log_resolved": deleted_resolved,
            "shadow_orphans": deleted_orphans,
            "audit_rows": deleted_audit,
            "total": (deleted_voided + deleted_not_scored + deleted_unresolved
                      + deleted_resolved + deleted_orphans + deleted_audit),
        }
        result["before"] = before
        # Exact, not estimated: a delete moves pages to the freelist, so the delta is
        # what the file will give back at the next VACUUM. This is why a real run does
        # not need dbstat — the number comes out of the operation itself.
        pages_after = _pages(conn)
        result["file_freed_bytes"] = ((pages_after["free_pages"] - pages_before["free_pages"])
                                      * pages_after["page_size"])
        rows_before = int(before.get("rows") or 0)
        deleted_signals = (deleted_voided + deleted_not_scored
                           + deleted_unresolved + deleted_resolved)
        result["deleted_pct"] = (100.0 * deleted_signals / rows_before) if rows_before else 0.0
    finally:
        conn.close()
    result["vacuum"] = vacuum(db, vacuum_mode, force=force_vacuum,
                              deleted_pct=result.get("deleted_pct"))
    after = report(db, max_age_days=max_age_days, audit_days=audit_days or DEFAULT_AUDIT_DAYS)
    result["after"] = {
        "bytes": after["bytes"],
        "mb": after["mb"],
        "journal_rows": after["journal"].get("rows"),
        # The table's own footprint, which is what `before["mb"]` measures — mixing
        # the whole file with one table's bytes makes a shrink look like growth.
        "journal_mb": after["journal"].get("mb"),
        "free_pages": after["free_pages"],
        "freelist_pct": after["freelist_pct"],
    }
    if result["deleted"]["total"]:
        conn = _connect(db, readonly=False)
        try:
            _audit(conn, "journal.prune", result["deleted"])
        finally:
            conn.close()
    return result


def _human_report(payload: dict[str, Any]) -> str:
    lines = [
        f"journal {payload['db']}",
        f"  file {payload['mb']} MB · {payload['pages']} pages × {payload['page_size']} B"
        f" · wal {payload['wal_bytes'] / 1048576:.2f} MB",
        f"  free pages {payload['free_pages']} ({payload['freelist_pct']}%) = "
        f"{payload['reclaimable_mb']} MB reclaimable · auto_vacuum={payload['auto_vacuum']}",
        f"  quick_check: {payload['integrity']} · disk free "
        f"{payload['disk_free_bytes'] / 1048576:.0f} MB · vacuum headroom: "
        f"{'yes' if payload['vacuum_headroom_ok'] else 'NO'}",
    ]
    objects = payload.get("objects")
    if objects:
        lines.append("  objects by size:")
        for row in objects[:10]:
            lines.append(f"    {row['name']:34s} {row['mb']:8.2f} MB")
    else:
        lines.append("  objects by size: dbstat unavailable in this SQLite build")
    journal = payload["journal"]
    if journal.get("present"):
        lines.append(
            f"  signal_log: {journal['rows']} rows · {journal['resolved']} resolved · "
            f"{journal['unresolved']} unresolved · {journal['mb']} MB"
            f" (oldest {journal['oldest']}, newest {journal['newest']})")
        lines.append(
            f"  prunable now (> {journal['max_age_days']}d, unresolved): "
            f"{journal['prunable_unresolved']} rows ≈ {_mb(journal['est_reclaimable_bytes'])} MB"
            f" · resolved in same window (kept): {journal['prunable_resolved']}")
        lines.append(f"  shadow orphans: {journal['shadow_orphans']} · audit_log: "
                     f"{journal['audit_log'].get('rows')} rows, "
                     f"{journal['audit_log'].get('older_than_policy')} older than policy")
        resolution = payload.get("resolution") or {}
        if resolution.get("present"):
            lines.append("  resolution:")
            for bucket in resolution["by_timeframe"]:
                rate = bucket["long_resolution_pct"]
                lines.append(
                    f"    {bucket['tf']:>4s} {bucket['rows']:>8d} rows · LONG "
                    f"{bucket['long_rows']:>7d}: {bucket['long_resolved']:>7d} resolved "
                    f"({'n/a' if rate is None else f'{rate}%'}) · not-scored "
                    f"{bucket['not_scored']:>7d} · hidden-by-view "
                    f"{bucket['hidden_by_view']:>5d} · beyond-window "
                    f"{bucket['beyond_window']:>5d} · resolvable-now "
                    f"{bucket['resolvable']:>5d} · too-young {bucket['too_young']:>5d}"
                    f"  (window {bucket['window_days']}d = {bucket['window_bars']} bars, "
                    f"H3 needs {bucket['h3_bars_needed']} bars: "
                    f"{'reachable' if bucket['h3_reachable'] else 'UNREACHABLE'})")
            lines.append(f"    by horizon: {resolution['by_horizon'] or 'none'}")
        buckets = journal.get("by_month") or []
        if buckets:
            lines.append("  by month (rows / unresolved):")
            for bucket in buckets[-6:]:
                lines.append(f"    {bucket['month']}  {bucket['rows']:>8d} / "
                             f"{bucket['unresolved']:>7d}")
    return "\n".join(lines)


def _human_prune(payload: dict[str, Any]) -> str:
    if payload.get("dry_run"):
        plan = payload["plan"]
        size = ("size unknown (dbstat unavailable; a real run reports the exact delta)"
                if plan.get("est_freed_mb") is None else f"≈ {plan['est_freed_mb']} MB")
        return (f"dry run: would delete {plan['signal_log_voided']} voided + "
                f"{plan['signal_log_not_scored']} never-scored + "
                f"{plan['signal_log_unresolved']} old unresolved + "
                f"{plan['signal_log_resolved']} old resolved signal_log rows, "
                f"{plan['shadow_orphans']} shadow orphans, {plan['audit_rows']} audit rows "
                f"· {size}")
    deleted = payload["deleted"]
    before, after = payload["before"], payload["after"]
    lines = [f"deleted: {deleted['total']} rows "
             f"({deleted['signal_log_voided']} voided, "
             f"{deleted['signal_log_not_scored']} never-scored, "
             f"{deleted['signal_log_unresolved']} old unresolved, "
             f"{deleted['signal_log_resolved']} old resolved, "
             f"{deleted['shadow_orphans']} shadow orphans, "
             f"{deleted['audit_rows']} audit)",
             f"file: {payload.get('before_file_mb')} MB → {after['mb']} MB · signal_log "
             f"{before['mb']} MB → {after['journal_mb']} MB · free pages "
             f"{after['free_pages']} ({after['freelist_pct']}%)",
             ]
    vac = payload.get("vacuum") or {}
    freed = _mb(payload.get("file_freed_bytes")) or 0.0
    if vac.get("ran"):
        lines.append(f"vacuum {vac['mode']}: ran in {vac.get('seconds', '?')} s"
                     + (f", reclaimed {_mb(vac.get('bytes_reclaimed'))} MB"
                        if vac.get("bytes_reclaimed") else ""))
    else:
        lines.append(f"vacuum {vac.get('mode')}: not run ({vac.get('reason')})")
        if freed:
            # Deleting rows frees space *inside* pages; only a VACUUM repacks them.
            lines.append(f"{freed} MB now free inside the file; a full VACUUM would "
                         "return it to the filesystem")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", type=Path, help="journal database (default: NBX_JOURNAL_DB)")
    common.add_argument("--max-age-days", type=int, default=DEFAULT_AGE_DAYS)
    common.add_argument("--audit-days", type=int, default=DEFAULT_AUDIT_DAYS)
    common.add_argument("--json", action="store_true")

    rep = sub.add_parser("report", parents=[common], help="read-only size/age report")
    rep.set_defaults(func="report")

    prn = sub.add_parser("prune", parents=[common], help="delete dead rows, then vacuum")
    prn.add_argument("--void-days", type=int, default=DEFAULT_VOID_DAYS,
                     help=f"delete rows the journal already voided, older than N days "
                          f"(default {DEFAULT_VOID_DAYS}; they can never resolve)")
    prn.add_argument("--not-scored-days", type=int, default=DEFAULT_NOT_SCORED_DAYS,
                     help=f"delete non-LONG rows, older than N days (default "
                          f"{DEFAULT_NOT_SCORED_DAYS}; only LONG is ever scored)")
    prn.add_argument("--resolved-days", type=int, default=0,
                     help="also delete *resolved* signals older than this (0 = keep)")
    prn.add_argument("--dry-run", action="store_true")
    prn.add_argument("--batch", type=int, default=2000)
    prn.add_argument("--pause", type=float, default=0.02)
    prn.add_argument("--max-batches", type=int, default=0)
    prn.add_argument("--vacuum", choices=("none", "incremental", "full"), default="none")
    prn.add_argument("--force", action="store_true",
                     help="allow an age below the floor")
    prn.add_argument("--force-vacuum", action="store_true",
                     help="ignore the freelist threshold, the weekly gate and headroom")
    prn.set_defaults(func="prune")

    args = parser.parse_args(argv)
    db = resolve_db(args.db)
    if args.db is None and not os.getenv("NBX_JOURNAL_DB"):
        # R-11 in practice: the box had a 64 KB stale server/journal.db sitting in the
        # checkout while the real 450 MB journal lived in /srv/nobi-data. A tool that
        # silently maintains the default path would have cleaned the wrong file.
        print(f"warning: resolved {db} by default (a checkout-local file); pass --db "
              "or set NBX_JOURNAL_DB if the live journal lives elsewhere",
              file=sys.stderr)
    try:
        if args.func == "report":
            payload = report(db, max_age_days=args.max_age_days, audit_days=args.audit_days)
            print(json.dumps(payload, ensure_ascii=False, indent=2)
                  if args.json else _human_report(payload))
            return 0
        payload = prune(
            db,
            max_age_days=args.max_age_days,
            resolved_days=args.resolved_days or None,
            audit_days=args.audit_days or None,
            void_days=args.void_days if args.void_days else None,
            not_scored_days=args.not_scored_days if args.not_scored_days else None,
            dry_run=args.dry_run,
            batch=args.batch,
            pause=args.pause,
            max_batches=args.max_batches,
            vacuum_mode=args.vacuum,
            force=args.force,
            force_vacuum=args.force_vacuum,
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str)
              if args.json else _human_prune(payload))
        return 0
    except (FileNotFoundError, ValueError, sqlite3.DatabaseError) as exc:
        print(f"journal_maintenance: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
