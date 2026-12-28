"""ADR-0024 — the evidence window must not depend on an open browser tab.

Before 1.1.1 the only thing that scanned after startup was `GET /api/signals`,
which only an open dashboard calls. The shadow ledger's `days` count (the binding
constraint of the S2 decision in ADR-0023) was therefore held hostage by a habit.

These tests pin the four claims of ADR-0024:

1. the loop is **off** unless asked, and an invalid interval is refused loudly
   rather than rounded into something plausible;
2. a scheduled tick scans and records itself, and one failing scan does not kill
   the loop;
3. `oldest_usable_s` never exceeds the gate TTL, while `oldest_book_s` may — the
   one number that used to contradict its own name;
4. the daily tool reads only, writes one CSV row per run, and refuses to invent a
   row when the server is not answering.
"""
from __future__ import annotations

import asyncio
import csv
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main
from tools import daily_snapshot


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------- #
# 1. The interval: off by default, refused when too small
# --------------------------------------------------------------------------- #
def test_the_loop_is_off_unless_asked(monkeypatch):
    monkeypatch.delenv("NBX_SCAN_LOOP_S", raising=False)
    assert main.scan_loop_seconds() == 0
    assert main.scan_loop_seconds("") == 0
    assert main.scan_loop_seconds("0") == 0


def test_a_valid_interval_is_returned_unchanged(monkeypatch):
    monkeypatch.delenv("NBX_SCAN_LOOP_S", raising=False)
    assert main.scan_loop_seconds("60") == 60
    assert main.scan_loop_seconds("900") == 900


@pytest.mark.parametrize("bad", ["30", "-1", "abc", "15m"])
def test_an_unusable_interval_is_refused_not_trimmed(bad):
    """Silently rounding 30 up to 60 would look identical to a correct setting."""
    with pytest.raises(ValueError):
        main.scan_loop_seconds(bad)


def test_a_refused_interval_leaves_the_loop_off_and_the_process_healthy(monkeypatch):
    monkeypatch.setenv("NBX_SCAN_LOOP_S", "30")
    main._cached.pop("scan_loop", None)
    run(main._scan_loop())                      # returns immediately, does not raise
    state = main._cached["scan_loop"]
    assert state["enabled"] is False
    assert "floor" in state["error"]


def test_the_disabled_loop_returns_at_once(monkeypatch):
    monkeypatch.setenv("NBX_SCAN_LOOP_S", "0")
    main._cached.pop("scan_loop", None)
    run(main._scan_loop())
    state = main._cached["scan_loop"]
    assert state == {"enabled": False, "interval_s": None, "last_at": None, "runs": 0}


def test_health_reports_whether_the_process_is_filling_the_window(monkeypatch):
    """`scan_loop: off` next to a rising `days` means a tab is doing the work."""
    monkeypatch.setenv("NBX_SCAN_LOOP_S", "0")
    run(main._scan_loop())
    payload = run(main.health())
    assert payload["scan_loop"]["enabled"] is False


# --------------------------------------------------------------------------- #
# 2. One tick: it scans, it records, and a failure does not kill it
# --------------------------------------------------------------------------- #
def test_a_tick_scans_and_records_itself(monkeypatch, caplog):
    seen: list[str] = []

    async def fake_rescan(tf: str, top: int = 40):
        seen.append(tf)
        return {}

    monkeypatch.setattr(main, "rescan", fake_rescan)
    main._cached["scan_loop"] = {"enabled": True, "interval_s": 900, "runs": 0}
    with caplog.at_level("INFO", logger="nbx-app"):
        ok = run(main._scan_loop_tick("15m"))
    assert ok is True and seen == ["15m"]
    state = main._cached["scan_loop"]
    assert state["runs"] == 1 and state["last_ok"] is True
    assert state["last_at"] is not None and state["enabled"] is True
    assert isinstance(state["last_duration_s"], (int, float))
    # one greppable baseline line per scan — the health endpoint only keeps
    # the last duration, so the history lives in the log
    assert any("scan: 15m ok in" in r.message for r in caplog.records), \
        "every scan must log its duration for the baseline"


def test_a_failing_tick_is_recorded_and_the_loop_survives(monkeypatch, caplog):
    async def boom(tf: str, top: int = 40):
        raise RuntimeError("exchange said no")

    monkeypatch.setattr(main, "rescan", boom)
    main._cached["scan_loop"] = {"enabled": True, "interval_s": 900, "runs": 0}
    with caplog.at_level("INFO", logger="nbx-app"):
        ok = run(main._scan_loop_tick("15m"))       # must not raise
    assert ok is False
    assert main._cached["scan_loop"]["last_ok"] is False
    assert main._cached["scan_loop"]["enabled"] is True, "one bad scan disabled the loop"
    assert any("scan: 15m FAILED in" in r.message for r in caplog.records)


# --------------------------------------------------------------------------- #
# 3. Two ages: the usable one can be read at face value
# --------------------------------------------------------------------------- #
class Feed:
    async def get_orderbook(self, symbol: str) -> dict:
        return {"bids": [{"p": 99.0, "q": 5.0}], "asks": [{"p": 100.0, "q": 5.0}],
                "lastUpdate": 1}


def test_oldest_usable_never_exceeds_the_gate_ttl(monkeypatch):
    """The 1.1.0 number that lied: 499.6 s of age under a 300 s TTL."""
    monkeypatch.setattr(main, "client", Feed())

    async def go():
        await main.gate_prefetch([{"symbol": "S0IRT"}], n=1)

    run(go())
    main._cached["books"]["S0IRT"]["at"] = time.time() - main.BOOK_GATE_TTL_S - 200
    block = main.gates_block([{"symbol": "S0IRT"}], "15m")
    inputs = block["inputs"]
    assert inputs["stale_books"] == 1
    assert inputs["books"] == 0
    assert inputs["oldest_book_s"] > main.BOOK_GATE_TTL_S      # every book in the cache
    assert inputs["oldest_usable_s"] is None, "a dropped book was called usable"


def test_a_fresh_book_is_both_seen_and_usable(monkeypatch):
    monkeypatch.setattr(main, "client", Feed())

    async def go():
        await main.gate_prefetch([{"symbol": "S0IRT"}], n=1)

    run(go())
    block = main.gates_block([{"symbol": "S0IRT"}], "15m")
    inputs = block["inputs"]
    assert inputs["books"] == 1 and inputs["stale_books"] == 0
    assert inputs["oldest_usable_s"] is not None
    assert 0 <= inputs["oldest_usable_s"] <= main.BOOK_GATE_TTL_S


def test_two_books_one_stale_reports_the_usable_age(monkeypatch):
    monkeypatch.setattr(main, "client", Feed())

    async def go():
        await main.gate_prefetch([{"symbol": "S0IRT"}, {"symbol": "S1IRT"}], n=2)

    run(go())
    main._cached["books"]["S0IRT"]["at"] = time.time() - main.BOOK_GATE_TTL_S - 60
    block = main.gates_block([{"symbol": "S0IRT"}, {"symbol": "S1IRT"}], "15m")
    inputs = block["inputs"]
    assert (inputs["books"], inputs["stale_books"]) == (1, 1)
    assert inputs["oldest_book_s"] > main.BOOK_GATE_TTL_S
    assert inputs["oldest_usable_s"] <= main.BOOK_GATE_TTL_S


# --------------------------------------------------------------------------- #
# 4. The daily tool: read only, one row per run, no invented row
# --------------------------------------------------------------------------- #
HEALTH = {"ok": True, "version": "1.1.1",
          "scan_loop": {"enabled": True, "interval_s": 900}}
SIGNALS = {"gates": {
    "counts": {"rows": 16, "ok": 6, "would_block": 0, "unknown": 10},
    "inputs": {"books": 10, "stale_books": 2, "oldest_usable_s": 41.5,
               "book_gate_ttl_s": 300.0,
               "prefetch": {"asked": 10, "ok": 10, "failed": 0, "fresh": 3}},
    "ledger": {"gates": {"ok": {"verdicts": 42, "days": 3, "ready": False},
                         "no-book": {"verdicts": 18, "days": 2, "ready": False}},
               "limits": {"min_verdicts": 30, "min_days": 5}},
}}


def _fake_get_json(monkeypatch, signals=SIGNALS, health=HEALTH, status=200):
    def fake(url, cookie="", timeout=30.0):
        if url.endswith("/api/health"):
            return health, 200
        return signals, status
    monkeypatch.setattr(daily_snapshot, "get_json", fake)


def test_the_row_is_the_numbers_and_not_a_summary(monkeypatch):
    _fake_get_json(monkeypatch)
    row = daily_snapshot.collect("http://127.0.0.1:8000")
    assert row["books"] == 10 and row["stale_books"] == 2
    assert row["oldest_usable_s"] == 41
    assert (row["pref_ok"], row["pref_asked"]) == (10, 10)
    assert row["days"] == 3, "days must be the max over gates, not the first one"
    assert row["ok"] == 42 and row["no_book"] == 18
    assert row["scan_loop"] == "on"
    assert row["version"] == "1.1.1"


def test_an_unreachable_server_returns_an_error_not_a_row(monkeypatch, tmp_path):
    _fake_get_json(monkeypatch, signals=None, status=0)
    target = tmp_path / "nbx-daily.csv"
    assert daily_snapshot.main(["--csv", str(target)]) == 1
    assert not target.exists(), "a failed read wrote a row anyway"


def test_two_runs_make_two_rows_with_one_header(monkeypatch, tmp_path):
    _fake_get_json(monkeypatch)
    target = tmp_path / "sub" / "nbx-daily.csv"
    assert daily_snapshot.main(["--csv", str(target)]) == 0
    assert daily_snapshot.main(["--csv", str(target)]) == 0
    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert lines[0].startswith("ts,version,rows,books")
    with target.open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2 and rows[0]["days"] == "3"
    assert set(rows[0]) == set(daily_snapshot.COLUMNS)


def test_the_tool_only_ever_issues_get(monkeypatch):
    """A measurement tool that could change the thing it measures is not one."""
    calls: list[tuple] = []
    real = daily_snapshot.urllib.request.Request

    class Spy(real):                             # type: ignore[misc, valid-type]
        def __init__(self, *a, **kw):
            calls.append((a, kw))
            super().__init__(*a, **kw)

    monkeypatch.setattr(daily_snapshot.urllib.request, "Request", Spy)
    daily_snapshot.get_json("http://127.0.0.1:9/nothing")   # fails; still recorded
    assert calls, "no request was built"
    for _args, kw in calls:
        assert kw.get("method", "GET") == "GET"
        assert "data" not in kw or kw["data"] is None


# --- 2.5.6: the loop waits for the bar, not for a stopwatch -------------------

def test_delay_lands_grace_seconds_after_the_next_bar_close():
    # 12:03:20 on 15m → next close 12:15:00 → +20 s grace = 12:15:20 → 720 s away
    now = 1_700_000_000 - (1_700_000_000 % 900) + 200
    assert main.scan_loop_delay("15m", 900, 20, now=now) == 720.0


def test_delay_skips_a_bar_that_is_too_close_to_scan_twice():
    # 5 s before the boundary: the next slot (boundary + 20 s) is only 25 s away,
    # under the 60 s floor → the slot after that, 925 s away, is chosen.
    now = 1_700_000_000 - (1_700_000_000 % 900) + 895
    assert main.scan_loop_delay("15m", 900, 20, now=now) == 925.0


def test_delay_right_after_a_tick_never_rescans_the_same_bar():
    # The tick itself ran at boundary + 20 s and took 35 s: 12:00:55.
    now = 1_700_000_000 - (1_700_000_000 % 900) + 55
    d = main.scan_loop_delay("15m", 900, 20, now=now)
    assert d == 865.0 and (now + d) % 900 == 20


def test_consecutive_ticks_do_not_drift():
    # Ten cycles, each scan taking 35 s: every tick still lands at boundary + 20 s.
    now: float = 1_700_000_000 - (1_700_000_000 % 900) + 20
    for _ in range(10):
        now += 35                                   # the scan ran
        now += main.scan_loop_delay("15m", 900, 20, now=now)
        assert now % 900 == 20


def test_unknown_timeframe_falls_back_to_the_fixed_cadence():
    assert main.scan_loop_delay("7m", 900, 20, now=1_700_000_000) == 900.0


def test_grace_is_bounded_like_the_interval(monkeypatch):
    monkeypatch.delenv("NBX_SCAN_LOOP_GRACE_S", raising=False)
    assert main.scan_loop_grace_seconds() == main.SCAN_LOOP_GRACE_DEFAULT_S
    assert main.scan_loop_grace_seconds("45") == 45
    for bad in ("2", "301", "soon", "-1"):
        with pytest.raises(ValueError):
            main.scan_loop_grace_seconds(bad)


# --------------------------------------------------------------------------- #
# 5. Every configured timeframe, each on its own bar
#
# The loop used to take exactly one timeframe (`NBX_SCAN_LOOP_TF`, default 15m).
# A box that scheduled only 15m therefore wrote `1h`/`4h`/`D` journal rows only
# when a browser happened to open those boards: the measured journal held four 1h
# bars in fifty days, which is the whole supply any H3 evidence could come from.
# --------------------------------------------------------------------------- #
def test_the_loop_defaults_to_15m_and_parses_a_list(monkeypatch):
    monkeypatch.delenv("NBX_SCAN_LOOP_TFS", raising=False)
    monkeypatch.delenv("NBX_SCAN_LOOP_TF", raising=False)
    assert main.scan_loop_timeframes() == ["15m"]
    assert main.scan_loop_timeframes("15m,1h,4h,D") == ["15m", "1h", "4h", "D"]
    assert main.scan_loop_timeframes(" 1h ; 1h,4h ,,") == ["1h", "4h"]


def test_the_single_timeframe_setting_still_works(monkeypatch):
    """The one-timeframe form keeps working; a box that has it keeps its behaviour."""
    monkeypatch.delenv("NBX_SCAN_LOOP_TFS", raising=False)
    monkeypatch.setenv("NBX_SCAN_LOOP_TF", "4h")
    assert main.scan_loop_timeframes() == ["4h"]


@pytest.mark.parametrize("bad", ["15m,7m", "h1", "1H"])
def test_an_unknown_timeframe_is_refused_not_dropped(monkeypatch, bad):
    """Dropping it would leave an operator sure the daily board was being scanned."""
    with pytest.raises(ValueError):
        main.scan_loop_timeframes(bad)


def test_an_unknown_timeframe_refuses_the_loop(monkeypatch):
    monkeypatch.setenv("NBX_SCAN_LOOP_S", "900")
    monkeypatch.setenv("NBX_SCAN_LOOP_TFS", "15m,7m")
    main._cached.pop("scan_loop", None)
    run(main._scan_loop())                      # returns, does not raise
    state = main._cached["scan_loop"]
    assert state["enabled"] is False
    assert "7m" in state["error"]


def test_the_scheduled_loop_scans_every_configured_timeframe(monkeypatch):
    monkeypatch.setenv("NBX_SCAN_LOOP_S", "900")
    monkeypatch.setenv("NBX_SCAN_LOOP_TFS", "15m,1h")
    seen: list[str] = []

    async def fake_tick(tf: str) -> bool:
        seen.append(tf)
        if len(seen) >= 4:
            raise asyncio.CancelledError
        return True

    monkeypatch.setattr(main, "_scan_loop_tick", fake_tick)
    monkeypatch.setattr(main, "scan_loop_delay",
                        lambda tf, every, grace, *, now=None: 0.01)
    main._cached.pop("scan_loop", None)
    with pytest.raises(asyncio.CancelledError):
        run(main._scan_loop())

    assert set(seen[:2]) == {"15m", "1h"}      # both, not just the first
    assert main._cached["scan_loop"]["timeframes"] == ["15m", "1h"]


def test_each_timeframe_is_scheduled_against_its_own_bar():
    """1h waits for the hour, 15m for the quarter — one stopwatch cannot do both."""
    base = 1_700_000_000.0                    # a whole number of hours, not of 15m
    now = base + 60.0
    d_15m = main.scan_loop_delay("15m", 900, 20, now=now)
    d_1h = main.scan_loop_delay("1h", 900, 20, now=now)
    assert 0 < d_15m <= 900
    assert 1_400 < d_1h <= 3_600 + 20         # next hour, ~59 minutes away
    assert d_1h > d_15m
