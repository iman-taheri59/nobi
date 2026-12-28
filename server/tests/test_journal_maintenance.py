"""WP-2.4 / R-03: the journal must be able to get smaller.

The measured problem is in the module docstring of `scripts/journal_maintenance.py`:
450 MB journal, and `server/journal.py` contains no `DELETE` and no `VACUUM`. These
tests pin the three properties that make unattended deletion defensible:

* the *policy* — old rows with no resolved outcome go, resolved rows stay unless
  someone asks for them in so many words;
* the *cascade* — deleting a signal takes its outcomes and reviews with it, and the
  shadow table (which declares no foreign key) gets its orphans collected;
* the *gates* — `--dry-run` changes nothing, a typo'd age is refused, and a full
  `VACUUM` does not run when nothing is free or when it ran this week.

Every fixture here is a real SQLite file built by `journal.connect`, not a mock:
the questions are about SQL behaviour (triggers, cascade, freelist), and a mock
would answer a different question.
"""
from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for _extra in (ROOT / "server", ROOT / "scripts"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

import journal  # noqa: E402
import journal_maintenance as jm  # noqa: E402

DAY = 86400


def _now() -> int:
    return int(time.time())


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / "journal.db"
    conn = journal.connect(path)
    conn.close()
    return path


def _signal(conn: sqlite3.Connection, *, ts: int, symbol: str = "BTCIRT",
            timeframe: str = "15m") -> int:
    cur = conn.execute(
        "INSERT INTO signal_log(ts, symbol, timeframe, direction, composite) "
        "VALUES (?,?,?,?,?)", (ts, symbol, timeframe, "LONG", 1.0))
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def _outcome(conn: sqlite3.Connection, signal_id: int, *, resolved: bool,
             horizon: str = "H1") -> None:
    conn.execute(
        "INSERT INTO signal_outcomes(signal_id, horizon_key, resolved_at) VALUES (?,?,?)",
        (signal_id, horizon, _now() if resolved else None))


def _shadow(conn: sqlite3.Connection, signal_id: int, risk_k: float = 1.0) -> None:
    conn.execute(
        "INSERT INTO signal_shadow_outcomes(signal_id, horizon_key, risk_k) VALUES (?,?,?)",
        (signal_id, "H1", risk_k))


def _review(conn: sqlite3.Connection, signal_id: int) -> None:
    conn.execute(
        "INSERT INTO signal_reviews(signal_id, actor_user_id, actor_username, tag, created_at)"
        " VALUES (?,?,?,?,?)", (signal_id, 1, "nobi", "good", _now()))


def _count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def test_report_counts_resolved_and_unresolved(db: Path) -> None:
    conn = journal.connect(db)
    old = _now() - 200 * DAY
    resolved = _signal(conn, ts=old, symbol="AAAIRT")
    _outcome(conn, resolved, resolved=True)
    _signal(conn, ts=old, symbol="BBBIRT")
    _signal(conn, ts=_now() - 2 * DAY, symbol="CCCIRT")
    conn.commit()
    conn.close()

    payload = jm.report(db)

    assert payload["journal"]["present"] is True
    assert payload["journal"]["rows"] == 3
    assert payload["journal"]["resolved"] == 1
    assert payload["journal"]["unresolved"] == 2
    # Only the 200-day-old row with no resolved outcome is prunable at the default age.
    assert payload["journal"]["prunable_unresolved"] == 1
    assert payload["journal"]["prunable_resolved"] == 1
    assert payload["integrity"] == "ok"
    assert payload["pages"] > 0


def test_prune_deletes_unresolved_old_rows_only(db: Path) -> None:
    conn = journal.connect(db)
    old = _now() - 200 * DAY
    dead = _signal(conn, ts=old, symbol="DEADIRT")
    kept = _signal(conn, ts=old, symbol="KEPTIRT")
    _outcome(conn, kept, resolved=True)
    young = _signal(conn, ts=_now() - 3 * DAY, symbol="YOUNGIRT")
    conn.commit()
    conn.close()

    payload = jm.prune(db, max_age_days=90, audit_days=None, vacuum_mode="none")

    assert payload["deleted"]["signal_log_unresolved"] == 1
    assert payload["deleted"]["signal_log_resolved"] == 0
    conn = journal.connect(db)
    remaining = {r[0] for r in conn.execute("SELECT id FROM signal_log")}
    conn.close()
    assert dead not in remaining
    assert kept in remaining
    assert young in remaining


def test_resolved_rows_survive_until_asked(db: Path) -> None:
    conn = journal.connect(db)
    old = _now() - 400 * DAY
    measured = _signal(conn, ts=old, symbol="MEASIRT")
    _outcome(conn, measured, resolved=True)
    conn.commit()
    conn.close()

    kept = jm.prune(db, max_age_days=90, audit_days=None, vacuum_mode="none")
    assert kept["deleted"]["signal_log_resolved"] == 0
    conn = journal.connect(db)
    assert _count(conn, "signal_log") == 1
    conn.close()

    gone = jm.prune(db, max_age_days=90, resolved_days=365, audit_days=None,
                   vacuum_mode="none")
    assert gone["deleted"]["signal_log_resolved"] == 1
    conn = journal.connect(db)
    assert _count(conn, "signal_log") == 0
    conn.close()


def test_delete_cascades_to_outcomes_and_reviews(db: Path) -> None:
    conn = journal.connect(db)
    sid = _signal(conn, ts=_now() - 200 * DAY)
    _outcome(conn, sid, resolved=False, horizon="H1")
    _outcome(conn, sid, resolved=False, horizon="H2")
    _review(conn, sid)
    conn.commit()
    assert _count(conn, "signal_outcomes") == 2
    conn.close()

    jm.prune(db, max_age_days=90, audit_days=None, vacuum_mode="none")

    conn = journal.connect(db)
    assert _count(conn, "signal_log") == 0
    assert _count(conn, "signal_outcomes") == 0, "outcomes must not outlive their signal"
    assert _count(conn, "signal_reviews") == 0, "reviews must not outlive their signal"
    conn.close()


def test_shadow_orphans_are_collected(db: Path) -> None:
    conn = journal.connect(db)
    live = _signal(conn, ts=_now() - 2 * DAY)
    _shadow(conn, live)
    # A shadow row whose signal no longer exists: the shadow table declares no
    # foreign key, so nothing else in the system will ever remove it.
    _shadow(conn, 999_999, risk_k=1.5)
    conn.commit()
    conn.close()

    payload = jm.prune(db, max_age_days=90, audit_days=None, vacuum_mode="none")

    assert payload["deleted"]["shadow_orphans"] == 1
    conn = journal.connect(db)
    ids = [r[0] for r in conn.execute("SELECT signal_id FROM signal_shadow_outcomes")]
    conn.close()
    assert ids == [live]


def test_dry_run_changes_nothing(db: Path) -> None:
    conn = journal.connect(db)
    _signal(conn, ts=_now() - 200 * DAY)
    _signal(conn, ts=_now() - 200 * DAY, symbol="BBBIRT")
    conn.commit()
    conn.close()
    size_before = db.stat().st_size

    payload = jm.prune(db, max_age_days=90, audit_days=365, dry_run=True, vacuum_mode="full")

    assert payload["dry_run"] is True
    assert payload["plan"]["signal_log_unresolved"] == 2
    assert payload["vacuum"]["ran"] is False
    conn = journal.connect(db)
    assert _count(conn, "signal_log") == 2
    assert _count(conn, "audit_log") == 0, "a dry run must not write an audit row"
    conn.close()
    assert db.stat().st_size == size_before


def test_age_floor_needs_force(db: Path) -> None:
    with pytest.raises(ValueError, match="below 7"):
        jm.prune(db, max_age_days=1, audit_days=None, vacuum_mode="none")


def test_audit_rows_follow_their_own_policy(db: Path) -> None:
    conn = journal.connect(db)
    conn.execute("INSERT INTO audit_log(ts, action) VALUES (?,?)",
                 (_now() - 400 * DAY, "old.action"))
    conn.execute("INSERT INTO audit_log(ts, action) VALUES (?,?)", (_now(), "new.action"))
    conn.commit()
    conn.close()

    payload = jm.prune(db, max_age_days=90, audit_days=365, vacuum_mode="none")

    assert payload["deleted"]["audit_rows"] == 1
    conn = journal.connect(db)
    actions = {r[0] for r in conn.execute("SELECT action FROM audit_log")}
    conn.close()
    assert actions == {"new.action", "journal.prune"}, "the run records itself"


def test_prune_writes_markers(db: Path) -> None:
    jm.prune(db, max_age_days=90, audit_days=None, vacuum_mode="none")
    conn = journal.connect(db)
    assert jm._get_meta(conn, jm.META_LAST_PRUNE) is not None
    conn.close()


def test_object_sizes_are_reported(db: Path) -> None:
    payload = jm.report(db)
    objects = payload["objects"]
    if objects is None:                       # a SQLite build without dbstat
        pytest.skip("dbstat unavailable in this build")
    owners = {row["owner"] for row in objects}
    assert "signal_log" in owners
    assert all(row["bytes"] > 0 for row in objects)


def test_vacuum_fires_when_a_tenth_of_the_table_was_deleted(db: Path) -> None:
    """The freelist is the wrong signal on its own.

    Measured on a 120k-row synthetic journal: deleting 25% of the rows raised the
    freelist by 24 pages (0.5%) because a page keeps most of its rows, and a VACUUM
    then shrank the file by 27.8%. So a run that removed a tenth of the table asks
    for the rewrite itself.
    """
    conn = journal.connect(db)
    for i in range(40):
        _signal(conn, ts=_now() - 200 * DAY, symbol=f"D{i:03d}IRT")
    for i in range(40):
        _signal(conn, ts=_now() - 2 * DAY, symbol=f"Y{i:03d}IRT")
    conn.commit()
    conn.close()

    payload = jm.prune(db, max_age_days=90, audit_days=None, vacuum_mode="full")

    assert payload["deleted"]["signal_log_unresolved"] == 40
    assert payload["deleted_pct"] == pytest.approx(50.0)
    assert payload["vacuum"]["ran"] is True, payload["vacuum"].get("reason")


def test_full_vacuum_is_gated_by_free_pages(db: Path) -> None:
    conn = journal.connect(db)
    conn.commit()
    conn.close()

    verdict = jm.vacuum(db, "full", deleted_pct=0.0)

    assert verdict["ran"] is False
    assert "skipped" in verdict["reason"]


def test_incremental_vacuum_is_a_noop_without_auto_vacuum(db: Path) -> None:
    verdict = jm.vacuum(db, "incremental")
    assert verdict["ran"] is False
    assert verdict["auto_vacuum"] == 0
    assert "auto_vacuum=0" in verdict["reason"]


def test_forced_full_vacuum_runs_and_records_itself(db: Path) -> None:
    conn = journal.connect(db)
    for i in range(50):
        _signal(conn, ts=_now() - 200 * DAY, symbol=f"S{i:03d}IRT")
    conn.commit()
    conn.close()
    jm.prune(db, max_age_days=90, audit_days=None, vacuum_mode="none")

    verdict = jm.vacuum(db, "full", force=True)

    assert verdict["ran"] is True
    assert verdict["bytes_after"] <= verdict["bytes_before"]
    conn = journal.connect(db)
    assert jm._get_meta(conn, jm.META_LAST_VACUUM) is not None
    conn.close()
    # ... and the weekly gate now refuses a second unforced run.
    again = jm.vacuum(db, "full", deleted_pct=50.0)
    assert again["ran"] is False
    assert "last full vacuum" in again["reason"]


def test_resolve_db_prefers_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("NBX_JOURNAL_DB", str(tmp_path / "from-env.db"))
    assert jm.resolve_db(None) == tmp_path / "from-env.db"
    assert jm.resolve_db(tmp_path / "explicit.db") == tmp_path / "explicit.db"


def test_cli_report_exit_zero_and_missing_db_is_a_message(tmp_path: Path,
                                                         capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "journal.db"
    conn = journal.connect(path)
    conn.close()
    assert jm.main(["report", "--db", str(path)]) == 0
    assert "signal_log" in capsys.readouterr().out

    assert jm.main(["report", "--db", str(tmp_path / "nope.db")]) == 1
    assert "not found" in capsys.readouterr().err


def test_cli_prune_json_roundtrip(db: Path, capsys: pytest.CaptureFixture[str]) -> None:
    conn = journal.connect(db)
    _signal(conn, ts=_now() - 200 * DAY)
    conn.commit()
    conn.close()

    assert jm.main(["prune", "--db", str(db), "--json"]) == 0

    import json

    payload = json.loads(capsys.readouterr().out)
    assert payload["deleted"]["signal_log_unresolved"] == 1


# --- resolution diagnosis (WP-2.1/2.2 groundwork) ---------------------------

def test_horizon_constants_match_the_app() -> None:
    """The script duplicates the horizon table to stay standalone; this keeps it true."""
    assert jm.HORIZONS == journal.HORIZONS
    assert jm.TF_SECONDS == journal.TF_SECONDS


def test_unresolved_rows_are_bucketed_by_cause(db: Path) -> None:
    conn = journal.connect(db)
    # 15m: the venue serves 666 bars, so the window is ~6.9 days.
    young = _signal(conn, ts=_now() - 600, symbol="YOUNGIRT")              # under H1
    resolvable = _signal(conn, ts=_now() - 3 * DAY, symbol="READYIRT")     # inside 6.9d
    beyond = _signal(conn, ts=_now() - 40 * DAY, symbol="OLDIRT")          # past 6.9d
    conn.execute("UPDATE signal_log SET price_contract=? WHERE symbol LIKE '%IRT'",
                 (jm.IRT_PRICE_CONTRACT,))
    conn.commit()
    conn.close()

    block = jm.report(db)["resolution"]

    bucket = {b["tf"]: b for b in block["by_timeframe"]}["15m"]
    assert bucket["too_young"] == 1
    assert bucket["resolvable"] == 1
    assert bucket["beyond_window"] == 1
    assert bucket["hidden_by_view"] == 0
    assert bucket["window_days"] == pytest.approx(6.9, abs=0.1)
    assert bucket["window_bars"] == 666
    # 15m H3 needs 673 bars and the venue serves 666: unreachable, and the report
    # has to say so rather than presenting an empty band as good news.
    assert bucket["h3_reachable"] is False
    assert bucket["h3_bars_needed"] == 673
    assert bucket["rows"] == 3
    assert (bucket["too_young"] + bucket["resolvable"] + bucket["beyond_window"]
            + bucket["not_scored"] + bucket["resolved"]
            + bucket["hidden_by_view"]) == bucket["rows"]
    assert young and resolvable and beyond          # ids are only used to build the rows


def test_rows_the_evidence_view_hides_are_counted_apart(db: Path) -> None:
    """`signal_evidence` hides IRT rows whose `price_contract` is not the current one.

    Such a row is invisible to `resolve_symbol`, so it will never gain an outcome no
    matter how long the loop runs — a data repair, not a scheduling change.
    """
    conn = journal.connect(db)
    _signal(conn, ts=_now() - 6 * DAY, symbol="LEGACYIRT")     # price_contract NULL
    hidden_row = _signal(conn, ts=_now() - 40 * DAY, symbol="LEGACY2IRT")
    assert hidden_row
    conn.commit()
    conn.close()

    block = jm.report(db)["resolution"]

    assert block["hidden_by_view"] == 2
    bucket = {b["tf"]: b for b in block["by_timeframe"]}["15m"]
    # ... and they are not double-counted inside the timing buckets.
    assert bucket["too_young"] == 0
    assert bucket["resolvable"] == 0
    assert bucket["beyond_window"] == 0


def test_horizon_counts_are_reported(db: Path) -> None:
    conn = journal.connect(db)
    sid = _signal(conn, ts=_now() - 6 * DAY, symbol="BOTHIRT")
    _outcome(conn, sid, resolved=True, horizon="H1")
    _outcome(conn, sid, resolved=True, horizon="H3")
    conn.commit()
    conn.close()

    block = jm.report(db)["resolution"]

    assert block["by_horizon"] == {"H1": 1, "H3": 1}
    assert block["fetch_bars"] == 1200
    assert block["retention_bars"] == {"15m": 666, "1h": 1200, "4h": 1200, "D": 987}
    assert block["price_contract_expected"] == jm.IRT_PRICE_CONTRACT


def test_the_resolve_window_is_per_timeframe_not_one_number_for_all(db: Path) -> None:
    """Only 15m gets 6.9 days: 1h reaches 50, 4h 200, D 2.7 years (box, 2026-12-28).

    Sharing one 666-bar window across every timeframe was wrong in both directions:
    it classified 1h rows older than 6.9 days as unreachable (1h still serves them)
    and it reported H3 as unreachable on 1h/4h/D (673 bars is a third of the 1h
    window). A single number hides both errors, so both are pinned here.
    """
    conn = journal.connect(db)
    _signal(conn, ts=_now() - 20 * DAY, symbol="H1OLDMID", timeframe="1h")    # 480 bars
    _signal(conn, ts=_now() - 80 * DAY, symbol="H1FAROLD", timeframe="1h")    # 1920 bars
    _signal(conn, ts=_now() - 400 * DAY, symbol="DDEEP", timeframe="D")       # 400 bars
    conn.commit()
    conn.close()

    block = jm.report(db)["resolution"]
    buckets = {b["tf"]: b for b in block["by_timeframe"]}

    assert buckets["1h"]["window_bars"] == 1200
    assert buckets["1h"]["window_days"] == pytest.approx(50.0, abs=0.2)
    assert buckets["1h"]["resolvable"] == 1        # 20 days: still inside 50
    assert buckets["1h"]["beyond_window"] == 1     # 80 days: past the window
    assert buckets["1h"]["h3_reachable"] is True

    assert buckets["D"]["window_bars"] == 987
    assert buckets["D"]["resolvable"] == 1
    assert buckets["D"]["h3_reachable"] is True

    # No 15m rows in this fixture, so 15m is checked through the window itself: it is
    # the one timeframe where 672 bars after the signal (673 with it) cannot be served.
    assert jm.resolve_window_bars("15m") == 666
    assert jm.resolve_window_bars("1h") == 1200
    assert jm.resolve_window_bars("1m") == 1200     # unmeasured: falls back to the request
    assert jm.resolve_window_bars("15m") < 673


def test_rows_that_are_never_scored_are_not_called_resolvable(db: Path) -> None:
    """`resolve_symbol` only scores LONG, so a NEUTRAL/EXIT row is not "late".

    On the box (2026-12-28) 87.8% of the 15m rows were `EXIT` and 6.0% `NEUTRAL`
    against 6.3% `LONG`; counting the first two as `resolvable` produced a 23,275-row
    "scheduling defect" that did not exist (the real number was 11) and made a 99.5%
    LONG resolution rate look like 6%.
    """
    conn = journal.connect(db)
    _signal(conn, ts=_now() - 2 * DAY, symbol="LONGMID")
    for sym, direction in (("EXITMID", "EXIT"), ("NEUTRALMID", "NEUTRAL")):
        conn.execute(
            "INSERT INTO signal_log(ts, symbol, timeframe, direction, composite) "
            "VALUES (?,?,?,?,?)", (_now() - 2 * DAY, sym, "15m", direction, 1.0))
    conn.commit()
    conn.close()

    bucket = {b["tf"]: b for b in jm.report(db)["resolution"]["by_timeframe"]}["15m"]

    assert bucket["not_scored"] == 2
    assert bucket["resolvable"] == 1        # only the LONG row is a real candidate
    assert bucket["long_rows"] == 1
    assert bucket["long_resolution_pct"] == 0.0
    assert jm.SCOREABLE_DIRECTION == "LONG"


def test_horizon_support_matches_the_app() -> None:
    """The script duplicates `journal.horizon_supported`; the copy must not drift."""
    for tf in jm.TF_SECONDS:
        for key in jm.HORIZONS:
            assert jm.horizon_supported(tf, key) == journal.horizon_supported(tf, key), (
                tf, key)


def test_resolvable_uses_the_first_horizon_the_timeframe_can_express(db: Path) -> None:
    """4h cannot express H1, so a two-hour-old 4h row is not "resolvable now".

    H1 is one hour; a 4h candle is four. Counting the bucket from H1 labelled those
    rows resolvable while nothing could be produced from them for another 20 hours —
    and on the box that showed up as `4h … resolvable-now 9 · 0 resolved` sitting
    there forever.
    """
    assert jm.horizon_supported("4h", "H1") is False
    assert jm.horizon_supported("4h", "H2") is True
    assert jm.youngest_supported_bars("4h") == 6          # H2 = 24h = 6 bars
    assert jm.youngest_supported_bars("15m") == 4         # H1 = 1h = 4 bars
    assert jm.horizon_supported("D", "H1") is False       # 1h < 1 day
    assert jm.youngest_supported_bars("D") == 1           # H2 = 1 day = 1 bar

    conn = journal.connect(db)
    _signal(conn, ts=_now() - 2 * 3600, symbol="YOUNG4H", timeframe="4h")
    _signal(conn, ts=_now() - 30 * 3600, symbol="MATURE4H", timeframe="4h")
    conn.commit()
    conn.close()

    bucket = {b["tf"]: b for b in jm.report(db)["resolution"]["by_timeframe"]}["4h"]

    assert bucket["too_young"] == 1
    assert bucket["resolvable"] == 1


# --------------------------------------------------------------------------- #
# The two tiered prune classes (2026-12-28)
#
# On the box the journal was 87.8% `EXIT` rows and 110,552 rows the system itself
# had marked `beyond-retention`. Neither class can ever produce an outcome, so
# neither is "old evidence" — but both were being kept forever by a rule that only
# knew about age and resolution.
# --------------------------------------------------------------------------- #
def _row(conn: sqlite3.Connection, *, ts: int, symbol: str, direction: str = "LONG",
         void_reason: str | None = None, timeframe: str = "15m") -> int:
    cur = conn.execute(
        "INSERT INTO signal_log(ts, symbol, timeframe, direction, composite, "
        "voided_at, void_reason) VALUES (?,?,?,?,?,?,?)",
        (ts, symbol, timeframe, direction, 1.0,
         None if void_reason is None else _now(), void_reason))
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def test_prune_deletes_rows_the_journal_already_voided(db: Path) -> None:
    """A row marked `beyond-retention` cannot resolve, so its age is not the question."""
    conn = journal.connect(db)
    old_voided = _row(conn, ts=_now() - 10 * DAY, symbol="OLDVOID",
                      void_reason="beyond-retention")
    _row(conn, ts=_now() - 1 * DAY, symbol="NEWVOID", void_reason="beyond-retention")
    kept_with_h1 = _row(conn, ts=_now() - 10 * DAY, symbol="VOIDWITHH1",
                        void_reason="symbol-left-universe")
    _outcome(conn, kept_with_h1, resolved=True, horizon="H1")
    conn.commit()
    conn.close()

    out = jm.prune(db, dry_run=False, vacuum_mode="none")

    assert out["deleted"]["signal_log_voided"] == 1
    conn = journal.connect(db)
    ids = {r[0] for r in conn.execute("SELECT id FROM signal_log")}
    conn.close()
    assert old_voided not in ids
    assert kept_with_h1 in ids          # an H1 is evidence at any age


def test_prune_deletes_old_rows_that_are_never_scored(db: Path) -> None:
    """Only LONG is scored, so an old EXIT/NEUTRAL row is dead weight, not history."""
    conn = journal.connect(db)
    _row(conn, ts=_now() - 40 * DAY, symbol="OLDEXIT", direction="EXIT")
    _row(conn, ts=_now() - 40 * DAY, symbol="OLDNEUTRAL", direction="NEUTRAL")
    keep_exit = _row(conn, ts=_now() - 10 * DAY, symbol="NEWEXIT", direction="EXIT")
    keep_long = _row(conn, ts=_now() - 40 * DAY, symbol="OLDLONG", direction="LONG")
    conn.commit()
    conn.close()

    out = jm.prune(db, dry_run=False, vacuum_mode="none")

    assert out["deleted"]["signal_log_not_scored"] == 2
    conn = journal.connect(db)
    ids = {r[0] for r in conn.execute("SELECT id FROM signal_log")}
    conn.close()
    assert ids == {keep_exit, keep_long}   # inside 30 days, and the LONG row


def test_prune_dry_run_counts_the_tiers_and_deletes_nothing(db: Path) -> None:
    conn = journal.connect(db)
    _row(conn, ts=_now() - 20 * DAY, symbol="VOID1", void_reason="beyond-retention")
    _row(conn, ts=_now() - 40 * DAY, symbol="EXIT1", direction="EXIT")
    conn.commit()
    rows_before = conn.execute("SELECT COUNT(*) FROM signal_log").fetchone()[0]
    conn.close()

    out = jm.prune(db, dry_run=True, vacuum_mode="none")

    assert out["plan"]["signal_log_voided"] == 1
    assert out["plan"]["signal_log_not_scored"] == 1
    conn = journal.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM signal_log").fetchone()[0] == rows_before
    conn.close()


@pytest.mark.parametrize("kwargs", [{"void_days": 1}, {"not_scored_days": 3}])
def test_prune_refuses_a_tier_below_the_floor_without_force(db: Path, kwargs) -> None:
    """Same rule as `--max-age-days`: a typo must not delete more than intended."""
    with pytest.raises(ValueError):
        jm.prune(db, dry_run=True, vacuum_mode="none", **kwargs)


# --- WP-2.6: the prune was slow for a reason that had nothing to do with the prune --
#
# On the live box (2026-12-28) a real run deleted 5,882 rows in eleven minutes of a
# saturated core and 456 GB of page-cache reads, while the query plan showed
# `SEARCH signal_log USING INDEX ix_signal_ts` — i.e. the delete's own predicate was
# fine. The cost was `scan_candidates.signal_id`: a foreign key with ON DELETE SET
# NULL and no index. `PRAGMA foreign_keys=ON` looks for children on every parent
# delete *and* again to apply the SET NULL, and without that index both lookups are a
# full scan of the candidate table. So the schema is the thing that needs pinning.

def test_scan_candidates_foreign_key_is_indexed(tmp_path: Path) -> None:
    """A foreign key without a covering index turns every parent delete into a scan."""
    import signal_cycles

    path = tmp_path / "cycles.db"
    conn = journal.connect(path)
    signal_cycles.ensure(conn)

    indexed = set()
    for row in conn.execute("PRAGMA index_list(scan_candidates)"):
        for col in conn.execute(f"PRAGMA index_info({row[1]})"):
            # First column of the index — a composite index whose *later* column is
            # signal_id does not help the FK lookup at all.
            if col[0] == 0:
                indexed.add(col[2])

    # And prove SQLite actually uses it rather than trusting the name.
    plan = " ".join(str(r[3]) for r in conn.execute(
        "EXPLAIN QUERY PLAN SELECT 1 FROM scan_candidates WHERE signal_id = 1"))
    conn.close()

    assert "signal_id" in indexed
    # `SEARCH ... USING COVERING INDEX ix_candidates_signal (signal_id=?)` — the
    # assertion is on the access path, not on the index's name: a plan that says
    # `SCAN scan_candidates` is the bug this test exists to catch.
    assert "ix_candidates_signal" in plan
    assert "SCAN scan_candidates" not in plan


def test_deleting_a_signal_clears_the_candidate_link_but_keeps_the_candidate(
        db: Path) -> None:
    """The FK is SET NULL, not CASCADE: the scan evidence outlives the signal row."""
    import signal_cycles

    conn = journal.connect(db)
    signal_cycles.ensure(conn)
    signal_id = _row(conn, ts=_now() - 10 * DAY, symbol="LINKED",
                     void_reason="beyond-retention")
    cycle = signal_cycles.new_id()
    conn.execute(
        "INSERT INTO scan_cycles(id, timeframe, origin, status, started_at, "
        "engine_version, config_hash) VALUES (?,?,?,?,?,?,?)",
        (cycle, "15m", "scan", "completed", _now() - 10 * DAY, "test", "cfg"))
    conn.execute(
        "INSERT INTO scan_candidates(scan_cycle_id, symbol, timeframe, state, "
        "signal_id, created_at) VALUES (?,?,?,?,?,?)",
        (cycle, "LINKED", "15m", "emitted", signal_id, _now() - 10 * DAY))
    conn.commit()
    conn.close()

    jm.prune(db, dry_run=False, vacuum_mode="none")

    conn = journal.connect(db)
    assert conn.execute("SELECT count(*) FROM signal_log").fetchone()[0] == 0
    left = conn.execute(
        "SELECT signal_id FROM scan_candidates WHERE symbol='LINKED'").fetchall()
    conn.close()
    assert len(left) == 1 and left[0][0] is None


def test_delete_batches_resume_instead_of_restarting(db: Path, capsys) -> None:
    """Every batch continues above the last deleted id, so total work is one pass."""
    conn = journal.connect(db)
    for i in range(25):
        _row(conn, ts=_now() - 30 * DAY, symbol=f"BULK{i:03d}",
             void_reason="beyond-retention")
    conn.commit()

    total = jm._delete_batches(
        conn, "s.ts < ? AND s.void_reason IS NOT NULL", (_now() - 7 * DAY,),
        batch=10, pause=0.0, max_batches=0, label="voided", progress_every=0.0)

    assert total == 25
    # Three batches of 10/10/5, then the empty probe that ends the loop.
    err = capsys.readouterr().err
    assert "[prune] voided: done, 25 rows in 3 batches" in err
    assert conn.execute("SELECT count(*) FROM signal_log").fetchone()[0] == 0
    conn.close()
