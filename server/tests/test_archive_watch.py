"""WP-2.8: the archive must not be able to die quietly again.

Between 24 November and 27 December 2026 `nobi-market-archive.timer` wrote nothing.
Every panel stayed green, because nothing asked the one thing the filesystem could
answer — how old is the newest file. Nine and a half thousand runs of point-in-time
order book were lost, and the loss was found with `du`, by accident.

These tests pin the answer, the vocabulary it is reported in, and the behaviour of
the thing that shouts: alert once when it goes stale, say nothing repeatedly while
it stays stale, and report the recovery.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for _extra in (ROOT / "server", ROOT / "scripts"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

import archive_watch  # noqa: E402
import archive_watchdog  # noqa: E402

NOW = 1_800_000_000.0
MIN = 60.0


def _day(root: Path, name: str) -> Path:
    path = root / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def _file(day: Path, name: str, age_s: float) -> Path:
    path = day / name
    path.write_bytes(b"x")
    stamp = NOW - age_s
    os.utime(path, (stamp, stamp))
    return path


def test_a_missing_directory_is_not_an_exception(tmp_path: Path) -> None:
    block = archive_watch.status(tmp_path / "nope", now=NOW)
    assert block["state"] == "missing"
    assert block["ok"] is False
    assert "timer" in block["detail"]


def test_an_empty_archive_says_so(tmp_path: Path) -> None:
    _day(tmp_path, "2026-12-28")
    assert archive_watch.status(tmp_path, now=NOW)["state"] == "empty"


def test_a_fresh_file_is_ok(tmp_path: Path) -> None:
    day = _day(tmp_path, "2026-12-28")
    _file(day, "orderbook-20261228T235500Z.json.gz", 4 * MIN)
    _file(day, "stats-20261228T235500Z.json.gz", 4 * MIN)
    block = archive_watch.status(tmp_path, now=NOW)
    assert block["state"] == "ok" and block["ok"] is True
    assert block["newest_age_s"] == 240
    assert block["files_last_hour"] == 2
    assert block["days"] == 1


def test_a_dead_timer_is_stale(tmp_path: Path) -> None:
    """The exact shape of the November hole: files exist, the newest one is old."""
    day = _day(tmp_path, "2026-11-24")
    _file(day, "orderbook-20261124T235500Z.json.gz", 33 * 24 * 60 * MIN)
    block = archive_watch.status(tmp_path, now=NOW)
    assert block["state"] == "stale" and block["ok"] is False
    assert "33" not in str(block["detail"])  # detail is in minutes, not days
    assert "limit 30 min" in block["detail"]


def test_the_newest_file_wins_across_day_directories(tmp_path: Path) -> None:
    """Just after midnight the honest answer may live in yesterday's directory."""
    old = _day(tmp_path, "2026-12-27")
    new = _day(tmp_path, "2026-12-28")
    _file(old, "orderbook-old.json.gz", 90 * MIN)
    _file(new, "orderbook-new.json.gz", 2 * MIN)
    block = archive_watch.status(tmp_path, now=NOW)
    assert block["newest_file"] == "orderbook-new.json.gz"
    assert block["state"] == "ok"


def test_a_path_that_is_not_a_directory_is_unreadable(tmp_path: Path) -> None:
    path = tmp_path / "archive"
    path.write_text("not a directory")
    block = archive_watch.status(path, now=NOW)
    assert block["state"] == "unreadable"
    assert block["ok"] is False


def test_the_health_block_never_raises(tmp_path: Path, monkeypatch) -> None:
    """A health endpoint that 500s because a directory is missing is worse than one
    that says the directory is missing."""
    import main

    monkeypatch.setattr(main.archive_watch, "status",
                        lambda **_: (_ for _ in ()).throw(OSError("boom")))
    block = main._archive_snapshot()
    assert block["state"] == "unreadable" and block["ok"] is None


# --- the watchdog itself --------------------------------------------------- #

def _sent(monkeypatch) -> list[str]:
    sent: list[str] = []

    # Synchronous on purpose: `_send` is the boundary that owns the asyncio.run
    # internally, so a fake that is a coroutine would never be awaited.
    def fake_send(text: str, **_kw):
        sent.append(text)
        return {"ok": True}

    monkeypatch.setattr(archive_watchdog, "_send", fake_send)
    monkeypatch.setattr(archive_watchdog, "_capture", lambda **_kw: {"ok": True})
    return sent


def test_the_watchdog_alerts_once_and_then_stays_quiet(tmp_path: Path, monkeypatch) -> None:
    sent = _sent(monkeypatch)
    root = tmp_path / "archive"
    day = _day(root, "2026-12-28")
    _file(day, "orderbook-a.json.gz", 45 * MIN)
    state = tmp_path / "watch.json"

    first = archive_watchdog.run(root=root, state_path=state, now=NOW)
    second = archive_watchdog.run(root=root, state_path=state, now=NOW + 15 * MIN)

    assert first["sent"] == "stale" and second["sent"] is None
    assert len(sent) == 1 and "STALE" in sent[0]
    out_of_hour = archive_watchdog.run(root=root, state_path=state, now=NOW + 75 * MIN)
    assert out_of_hour["sent"] == "stale" and len(sent) == 2
    assert json.loads(state.read_text(encoding="utf-8"))["state"] == "stale"


def test_the_watchdog_reports_the_recovery(tmp_path: Path, monkeypatch) -> None:
    sent = _sent(monkeypatch)
    root = tmp_path / "archive"
    day = _day(root, "2026-12-28")
    _file(day, "orderbook-a.json.gz", 45 * MIN)
    state = tmp_path / "watch.json"
    archive_watchdog.run(root=root, state_path=state, now=NOW)

    _file(day, "orderbook-b.json.gz", 0)
    back = archive_watchdog.run(root=root, state_path=state, now=NOW + 5 * MIN)

    assert back["sent"] == "recovery"
    assert len(sent) == 2 and "recovered" in sent[1]
    assert json.loads(state.read_text(encoding="utf-8"))["state"] == "ok"


def test_a_healthy_archive_sends_nothing(tmp_path: Path, monkeypatch) -> None:
    sent = _sent(monkeypatch)
    root = tmp_path / "archive"
    day = _day(root, "2026-12-28")
    _file(day, "orderbook-a.json.gz", 2 * MIN)
    out = archive_watchdog.run(root=root, state_path=tmp_path / "watch.json", now=NOW)
    assert out["sent"] is None and sent == []


def test_a_broken_channel_does_not_stop_the_check(tmp_path: Path, monkeypatch) -> None:
    """Telegram being down must not hide the fact that the archive is down."""
    def boom(*_a, **_kw):
        raise RuntimeError("telegram down")

    captured: list[dict] = []
    monkeypatch.setattr(archive_watchdog, "_send", boom)
    def capture(**kw):
        captured.append(kw)
        return {"ok": True}

    monkeypatch.setattr(archive_watchdog, "_capture", capture)
    root = tmp_path / "archive"
    _day(root, "2026-12-28")
    out = archive_watchdog.run(root=root, state_path=tmp_path / "watch.json", now=NOW)
    assert out["sent"] == "stale"
    assert "telegram down" in out["delivery_error"]
    assert captured and captured[0]["level"] == "error"


def test_the_cli_exit_code_matches_the_answer(tmp_path: Path, monkeypatch) -> None:
    _sent(monkeypatch)
    # The CLI reads the wall clock, the fixtures are pinned to NOW.
    monkeypatch.setattr(archive_watchdog.time, "time", lambda: NOW)
    root = tmp_path / "archive"
    day = _day(root, "2026-12-28")
    _file(day, "orderbook-a.json.gz", 1 * MIN)
    state = tmp_path / "watch.json"
    argv = ["--root", str(root), "--state", str(state), "--no-alert", "--json"]
    assert archive_watchdog.main(argv) == 0

    _file(day, "orderbook-b.json.gz", 90 * MIN)
    os.utime(day / "orderbook-a.json.gz", (NOW - 90 * MIN, NOW - 90 * MIN))
    assert archive_watchdog.main(argv) == 1
