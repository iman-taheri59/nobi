"""WP-2.7: a locked journal must cost a retry, not a bar of evidence.

On 2026-12-28 a journal maintenance run held the write lock for ~2 minutes per
batch (a missing foreign-key index, fixed in #155). The app waited 10 s, gave up,
and logged it as a warning:

    12:56:50  journal resolve failed: database is locked
    13:00:30  scheduled scan failed: database is locked

The 15m bar at 13:00 never made it into the journal. These tests pin the three
things that would have prevented it: a patient connection, a retry that knows
which errors are worth waiting for, and the refusal to retry anything else.
"""
from __future__ import annotations

import asyncio
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for _extra in (ROOT / "server", ROOT / "scripts"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

import journal  # noqa: E402


def _locked() -> sqlite3.OperationalError:
    return sqlite3.OperationalError("database is locked")


def test_connect_waits_thirty_seconds(tmp_path: Path) -> None:
    """`timeout=10` was the whole bug: the lock outlived the patience."""
    conn = journal.connect(tmp_path / "j.db")
    busy_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    conn.close()
    assert busy_ms == 30_000


def test_is_locked_only_for_lock_errors() -> None:
    assert journal.is_locked(_locked())
    assert journal.is_locked(sqlite3.OperationalError("database table is locked"))
    # The distinction matters: these are bugs, and sleeping does not fix a bug.
    assert not journal.is_locked(sqlite3.OperationalError("no such table: signal_log"))
    assert not journal.is_locked(ValueError("database is locked"))  # not a sqlite error
    assert not journal.is_locked(RuntimeError("boom"))


def test_retry_locked_recovers_from_a_transient_lock(monkeypatch) -> None:
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise _locked()
        return "ok"

    result = asyncio.run(journal.retry_locked(
        flaky, delays=(0.0, 0.0), what="test"))
    assert result == "ok"
    assert len(calls) == 3


def test_retry_locked_awaits_a_coroutine_function() -> None:
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise _locked()
        return 42

    assert asyncio.run(journal.retry_locked(flaky, delays=(0.0,))) == 42
    assert len(calls) == 2


def test_retry_locked_gives_up_and_raises_the_last_lock() -> None:
    calls = []

    def always():
        calls.append(1)
        raise _locked()

    with pytest.raises(sqlite3.OperationalError, match="locked"):
        asyncio.run(journal.retry_locked(always, delays=(0.0, 0.0)))
    # Three attempts: the first call plus one per delay.
    assert len(calls) == 3


def test_retry_locked_does_not_retry_a_real_error() -> None:
    calls = []

    def broken():
        calls.append(1)
        raise sqlite3.OperationalError("no such table: signal_log")

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        asyncio.run(journal.retry_locked(broken, delays=(0.0, 0.0)))
    assert len(calls) == 1


def test_retry_locked_lets_cancellation_through() -> None:
    """A shutdown must not be delayed by 3.5 s of backoff."""
    calls = []

    async def cancelled():
        calls.append(1)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(journal.retry_locked(cancelled, delays=(0.0, 0.0)))
    assert len(calls) == 1
