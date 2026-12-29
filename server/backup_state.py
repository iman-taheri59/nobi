"""What the last scheduled state backup did — read-only, for `/api/health`.

WP-1.5's job writes `backup-state.json` next to its archives on every run, success
or failure. This module is the other end of that file: the app reports what the
file says, so "is the backup still running?" is answerable from the dashboard
instead of from an ssh session.

The reason this exists at all: the *only* failure channel the job originally had
was a Telegram token nobody had created yet. A backup that can fail silently is
not much better than the unscheduled one R‑12 was about — so the state file is
written unconditionally, and `missing` is itself a signal (no timer, wrong path,
or the job never ran).

Read defensively. A status file is written by a different process on a different
schedule, so it can be absent, truncated, or from an older version; none of that
may be able to break `/api/health`, which uptime monitors depend on.
"""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

#: Same name `scripts/state_backup.py` writes.
STATUS_NAME = "backup-state.json"

#: The timer fires daily; 36 h means one missed night is tolerated and two are not.
STALE_AFTER_S = 36 * 3600


def backup_dir() -> Path:
    """Where the archives and the status file live.

    `NBX_BACKUP_DIR` wins (the systemd unit points it at /srv/nobi-data/backup).
    Otherwise it is derived from the journal's directory, which is how every other
    writable path in this deployment is found — the data directory is the one the
    service is allowed to write.
    """
    explicit = os.getenv("NBX_BACKUP_DIR", "").strip()
    if explicit:
        return Path(explicit)
    journal = os.getenv("NBX_JOURNAL_DB", "").strip()
    if journal:
        return Path(journal).expanduser().resolve().parent / "backup"
    return Path(__file__).resolve().parent / "backup"


def state_path() -> Path:
    return backup_dir() / STATUS_NAME


def read(*, now: datetime | None = None, path: Path | None = None) -> dict[str, Any]:
    """Classify the last run: ok / failed / stale / missing / unreadable.

    Never raises: a monitor asking "is the backup fine?" must get an answer even
    when the answer is "the file is nonsense".
    """
    target = path or state_path()
    moment = now or datetime.now(UTC)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"state": "missing", "path": str(target),
                "detail": "no run recorded; is nobi-state-backup.timer enabled?"}
    except (OSError, ValueError) as exc:
        return {"state": "unreadable", "path": str(target),
                "detail": f"{type(exc).__name__}"}
    if not isinstance(payload, dict):
        return {"state": "unreadable", "path": str(target), "detail": "not an object"}

    at_raw = payload.get("at")
    age_s: float | None = None
    if isinstance(at_raw, str):
        try:
            stamp = datetime.fromisoformat(at_raw)
            age_s = max(0.0, (moment - (stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC))).total_seconds())
        except ValueError:
            age_s = None

    ok = payload.get("ok") is True
    if not ok:
        state = "failed"
    elif age_s is None:
        state = "unreadable"
    elif age_s > STALE_AFTER_S:
        state = "stale"
    else:
        state = "ok"

    block: dict[str, Any] = {
        "state": state,
        "path": str(target),
        "at": at_raw,
        "age_s": round(age_s) if age_s is not None else None,
        "archive": payload.get("archive"),
        "bytes": payload.get("bytes"),
        "verified": payload.get("verified"),
        "pruned": payload.get("pruned"),
        "kept": payload.get("kept"),
        # Whether the archive contains the paper account (`paper_state.json`).
        # Before 2026-12-29 it never did, while this block still said
        # verified: true — so "the backup is fine" and "the account's history has
        # a copy" were two different claims reported as one. Now the second one
        # has its own field.
        "paper_state": payload.get("paper_state"),
        "alert": payload.get("alert"),
        "host": payload.get("host"),
    }
    if not ok:
        block["error"] = payload.get("error")
    if state == "stale":
        block["detail"] = f"last successful run was {block['age_s']} s ago (limit {STALE_AFTER_S} s)"
    paper = block.get("paper_state")
    if isinstance(paper, dict) and paper.get("present") is False:
        block["detail"] = ("archive does not contain the paper account "
                           "(paper_state.json missing at backup time)")
    return block


def view() -> dict[str, Any]:
    """The block `/api/health` publishes."""
    return read()
