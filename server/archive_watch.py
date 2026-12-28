"""Is the raw market archive still being written? (WP-2.8, ADR-0053)

`nobi-market-archive.timer` writes two files every five minutes. Between 24 and 25
November 2026 it stopped writing and **nothing said so**: the gap was found weeks
later with `du`, by accident, and nine and a half thousand runs — a point-in-time
order book that can never be rebuilt — were already gone.

A timer that has been installed is not a timer that is running, and systemd only
tells you about the second kind when you ask it. This module answers the question
the filesystem can answer without trusting systemd at all: *what is the mtime of
the newest file in the archive?* That is evidence, not configuration.

Nothing here raises. `/api/health` calls it on every poll, and a health endpoint
that 500s because a directory is missing would take down the monitoring that is
supposed to notice the missing directory.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

#: Where `market_archive.py` writes. Same default as the timer's `--root`.
DEFAULT_ROOT = Path(os.getenv("NBX_ARCHIVE_DIR") or "/srv/nobi-data/archive")

#: Thirty minutes: six consecutive 5-minute runs missed. Fewer than that and a
#: restart, a slow disk or one failed fetch would alert; more and a dead timer
#: stays silent for another half hour. The archive cannot be reconstructed, so
#: the cost of a false alarm is asymmetric in the alerting direction.
DEFAULT_STALE_S = 1800.0

#: How many day-directories to look at. The newest file is almost always in
#: today's directory, but just after midnight — or after a gap — yesterday's is
#: still the honest answer.
SCAN_DAYS = 3

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _root(path: Path | str | None) -> Path:
    return Path(path) if path is not None else DEFAULT_ROOT


def day_dirs(root: Path) -> list[Path]:
    """The `YYYY-MM-DD` directories, oldest first. Anything else is ignored."""
    try:
        with os.scandir(root) as it:
            days = [Path(e.path) for e in it
                    if e.is_dir(follow_symlinks=False) and _DAY_RE.match(e.name)]
    except OSError:
        return []
    return sorted(days, key=lambda p: p.name)


def newest_file(paths: list[Path]) -> tuple[Path | None, float | None]:
    """Newest entry by mtime across `paths`, without reading any file."""
    best: Path | None = None
    best_mtime: float | None = None
    for directory in paths:
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    try:
                        mtime = entry.stat(follow_symlinks=False).st_mtime
                    except OSError:
                        continue
                    if best_mtime is None or mtime > best_mtime:
                        best, best_mtime = Path(entry.path), mtime
        except OSError:
            continue
    return best, best_mtime


def count_since(paths: list[Path], since: float) -> int:
    """How many files were written at or after `since`."""
    total = 0
    for directory in paths:
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False) and \
                                entry.stat(follow_symlinks=False).st_mtime >= since:
                            total += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def status(root: Path | str | None = None, *, now: float | None = None,
           stale_after_s: float = DEFAULT_STALE_S) -> dict[str, Any]:
    """A health block for the archive: `ok` / `stale` / `empty` / `missing`.

    The states match `backup_state` on purpose — a monitor should not have to
    learn a second vocabulary to read the same kind of answer.
    """
    path = _root(root)
    moment = float(now if now is not None else time.time())
    block: dict[str, Any] = {
        "state": "missing",
        "ok": False,
        "root": str(path),
        "stale_after_s": int(stale_after_s),
        "newest_file": None,
        "newest_age_s": None,
        "files_last_hour": 0,
        "days": 0,
    }
    if not path.exists():
        block["detail"] = "no archive directory; is nobi-market-archive.timer installed?"
        return block
    if not path.is_dir():
        block["state"] = "unreadable"
        block["detail"] = "archive path is not a directory"
        return block

    days = day_dirs(path)
    block["days"] = len(days)
    if not days:
        block["state"] = "empty"
        block["detail"] = "archive directory has no day-directories yet"
        return block

    latest = days[-SCAN_DAYS:]
    file, mtime = newest_file(latest)
    block["files_last_hour"] = count_since(latest, moment - 3600)
    if file is None or mtime is None:
        block["state"] = "empty"
        block["detail"] = f"no files in the last {len(latest)} day-director{'y' if len(latest) == 1 else 'ies'}"
        return block

    age = max(0.0, moment - mtime)
    block["newest_file"] = file.name
    block["newest_age_s"] = round(age)
    if age > stale_after_s:
        block["state"] = "stale"
        block["detail"] = (f"newest file is {round(age / 60)} min old "
                           f"(limit {int(stale_after_s / 60)} min)")
        return block
    block["state"] = "ok"
    block["ok"] = True
    return block
