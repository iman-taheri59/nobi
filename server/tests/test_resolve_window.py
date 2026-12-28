"""Resolution is bounded by what the venue still serves (WP-2.1/2.2).

Measured on the box on 2026-12-28, and the reason this file exists:

    get_candles_ex("BTCIRT", "15m", 1200) -> rows=666, span=6.93d
    countback=5000                         -> rows=659, oldest 2026-12-21T08:00
    from/to windows 7-30 days old          -> s=no_data, n=0
    signal_outcomes                        -> H1 13,633 · H2 11,489 · H3 0

Nobitex retains about a week of 15m candles. H3 is seven days *of future bars*,
so it needs a window of 673 bars; the venue serves 659-666. H3 on 15m is therefore
not late, it is unreachable — and it produced exactly zero rows in 60 days of data
while nothing said so.

Three properties are pinned here:

* a window that cannot reach a horizon produces no rows for it, and says so once;
* a window that can reach it does produce the row;
* rows older than the oldest served bar are frozen with a reason instead of being
  retried every five minutes forever.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "server") not in sys.path:
    sys.path.insert(0, str(ROOT / "server"))

import journal  # noqa: E402
from ta_engine import candles_to_df  # noqa: E402

STEP = 900          # 15m
NOW = (int(time.time()) // STEP) * STEP


def _candles(n: int, *, step: int = STEP, last: int = NOW) -> list[dict]:
    """`n` closed candles ending at `last`, flat prices with a little range."""
    rows = []
    for i in range(n):
        t = last - (n - 1 - i) * step
        price = 100.0 + (i % 7) * 0.5
        rows.append({"t": t, "o": price, "h": price + 1.0, "l": price - 1.0,
                     "c": price + 0.2, "v": 10.0})
    return rows


def _db(tmp_path: Path) -> tuple[Path, sqlite3.Connection]:
    path = tmp_path / "journal.db"
    return path, journal.connect(path)


def _signal(conn: sqlite3.Connection, rows: list[dict], *, bars_ago: int,
            symbol: str = "BTCIRT", tf: str = "15m", entry: float = 100.0,
            atr: float = 1.0) -> int:
    ts = rows[len(rows) - 1 - bars_ago]["t"]
    cur = conn.execute(
        "INSERT INTO signal_log(ts, symbol, timeframe, direction, composite, "
        "entry, atr, price_contract) VALUES (?,?,?,?,?,?,?,?)",
        (ts, symbol, tf, "LONG", 1.0, entry, atr, journal.price_contract(symbol)))
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def _signal_at(conn: sqlite3.Connection, ts: int, *, symbol: str = "BTCIRT",
               tf: str = "15m") -> int:
    cur = conn.execute(
        "INSERT INTO signal_log(ts, symbol, timeframe, direction, composite, "
        "entry, atr, price_contract) VALUES (?,?,?,?,?,?,?,?)",
        (ts, symbol, tf, "LONG", 1.0, 100.0, 1.0, journal.price_contract(symbol)))
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def _horizons_for(conn: sqlite3.Connection, signal_id: int) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT horizon_key FROM signal_outcomes WHERE signal_id=?", (signal_id,))}


@pytest.fixture(autouse=True)
def _clear_warnings() -> None:
    journal._WARNED_WINDOWS.clear()


def test_a_short_window_cannot_produce_h3(tmp_path: Path,
                                          caplog: pytest.LogCaptureFixture) -> None:
    """666 bars — what the venue actually serves — is one bar short of H3 on 15m."""
    _path, conn = _db(tmp_path)
    rows = _candles(666)
    sid = _signal(conn, rows, bars_ago=100)      # inside the H1/H2 reach
    conn.commit()

    with caplog.at_level(logging.WARNING, logger="nbx-app"):
        filled = journal.resolve_symbol(conn, "BTCIRT", "15m", candles_to_df(rows))

    assert filled >= 2, "H1 and H2 must still be produced"
    assert _horizons_for(conn, sid) == {"H1", "H2"}, "H3 must be absent, not zero-filled"
    assert "cannot reach H3" in caplog.text
    assert "673" in caplog.text, "the warning must say how many bars are needed"
    conn.close()


def test_the_warning_is_logged_once_per_window(tmp_path: Path,
                                               caplog: pytest.LogCaptureFixture) -> None:
    """The resolver runs every few minutes; a repeating warning is not read."""
    _path, conn = _db(tmp_path)
    rows = _candles(666)
    df = candles_to_df(rows)
    with caplog.at_level(logging.WARNING, logger="nbx-app"):
        journal.resolve_symbol(conn, "BTCIRT", "15m", df)
        journal.resolve_symbol(conn, "ETHIRT", "15m", df)
    assert caplog.text.count("cannot reach H3") == 1
    # A different window length is a different fact, and is reported separately.
    with caplog.at_level(logging.WARNING, logger="nbx-app"):
        journal.resolve_symbol(conn, "BTCIRT", "15m", candles_to_df(_candles(600)))
    assert caplog.text.count("cannot reach H3") == 2
    conn.close()


def test_a_window_wider_than_the_horizon_produces_h3(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    rows = _candles(800)
    sid = _signal(conn, rows, bars_ago=700)      # H3 needs 672 bars of future data
    conn.commit()

    journal.resolve_symbol(conn, "BTCIRT", "15m", candles_to_df(rows))

    assert _horizons_for(conn, sid) == {"H1", "H2", "H3"}
    conn.close()


def test_horizon_reachable_arithmetic() -> None:
    # 15m: H1 4 bars, H2 96, H3 672 — a window of N bars allows N-1 future bars.
    assert journal.horizon_reachable("15m", 673) == {"H1": True, "H2": True, "H3": True}
    assert journal.horizon_reachable("15m", 672)["H3"] is False
    # 1h: the same week is 168 bars, so the venue's ~666 bars amply covers it.
    assert journal.horizon_reachable("1h", 666) == {"H1": True, "H2": True, "H3": True}


def test_only_rows_the_venue_cannot_serve_are_orphaned(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    rows = _candles(200)
    oldest = rows[0]["t"]
    ancient = oldest - 5 * STEP
    dead = _signal_at(conn, ancient)                   # older than the oldest bar
    kept_measured = _signal_at(conn, ancient, symbol="ETHIRT")  # ancient, but measured
    young = _signal(conn, rows, bars_ago=50)
    conn.execute("INSERT INTO signal_outcomes(signal_id, horizon_key, resolved_at) "
                 "VALUES (?, 'H1', ?)", (kept_measured, NOW))
    conn.commit()

    voided = journal.mark_orphaned(conn, "15m", oldest, now=NOW)

    assert voided == 1
    rows_now = dict(conn.execute(
        "SELECT id, void_reason FROM signal_log").fetchall())
    assert rows_now[dead] == journal.ORPHAN_REASON
    assert rows_now[kept_measured] is None, "a measured row is evidence, not an orphan"
    assert rows_now[young] is None
    # ... and it is idempotent, because the loop calls it every cycle.
    assert journal.mark_orphaned(conn, "15m", oldest, now=NOW) == 0
    conn.close()


def test_orphaned_rows_stop_being_pending(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    rows = _candles(300)
    _signal_at(conn, rows[0]["t"] - 5 * STEP)
    conn.commit()
    assert journal.unresolved_timeframes(conn) == ["15m"]

    journal.mark_orphaned(conn, "15m", rows[0]["t"], now=NOW)

    assert journal.unresolved_timeframes(conn) == [], (
        "a timeframe with nothing left to do must cost one query, not 39 candle "
        "requests")
    conn.close()


def test_unresolved_timeframes_are_ordered_by_bar_length(tmp_path: Path) -> None:
    _path, conn = _db(tmp_path)
    rows = _candles(300)
    _signal(conn, rows, bars_ago=100, tf="4h")
    _signal(conn, rows, bars_ago=100, tf="15m")
    _signal(conn, rows, bars_ago=100, tf="1h")
    # A timeframe the journal does not model is not guessed at.
    _signal(conn, rows, bars_ago=100, tf="7m")
    conn.commit()

    assert journal.unresolved_timeframes(conn) == ["15m", "1h", "4h"]
    conn.close()


def test_journal_resolve_covers_every_timeframe_with_pending_rows(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The scheduled call used to pass "15m" explicitly, so 1h/4h/D never resolved."""
    import main

    db = tmp_path / "journal.db"
    conn = journal.connect(db)
    rows_15m = _candles(300)
    last_1h = (int(time.time()) // 3600) * 3600
    rows_1h = _candles(300, step=3600, last=last_1h)
    _signal(conn, rows_15m, bars_ago=100, tf="15m", symbol="BTCIRT")
    _signal(conn, rows_1h, bars_ago=100, tf="1h", symbol="BTCIRT")
    conn.commit()
    conn.close()

    asked: list[str] = []

    async def fake_candles(symbol: str, tf: str = "15m", count: int = 260, **kwargs):
        asked.append(tf)
        step = journal.TF_SECONDS[tf]
        last = (int(time.time()) // step) * step
        return _candles(300, step=step, last=last), "live"

    monkeypatch.setattr(journal, "DB_PATH", db)
    monkeypatch.setattr(main.signal_journal, "DB_PATH", db)
    monkeypatch.setattr(main.client, "get_candles_ex", fake_candles)

    filled = asyncio.run(main.journal_resolve(symbols=["BTCIRT"]))

    assert sorted(asked) == ["15m", "1h"], "every pending timeframe must be asked for"
    assert filled >= 2
    conn = journal.connect(db)
    resolved_tfs = {r[0] for r in conn.execute(
        "SELECT DISTINCT s.timeframe FROM signal_log s JOIN signal_outcomes o "
        "ON o.signal_id = s.id")}
    conn.close()
    assert resolved_tfs == {"15m", "1h"}
