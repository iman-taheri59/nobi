"""Is the daily backup still running? Answerable without an ssh session.

WP-1.5 shipped a timer that writes, verifies and prunes the state archive. Its only
failure channel was a Telegram message — and Telegram was not configured, so the
honest state of the system was "a backup job whose failure nobody would see".

These tests pin the two halves that fix that: the job records every run (success or
failure) in `backup-state.json`, and `/api/health` reports the classification —
`ok`, `failed`, `stale`, `missing` — without ever being able to break on a status
file written by another process.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import backup_state  # noqa: E402
import state_backup as sb  # noqa: E402


def _status(directory: Path, **payload) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "backup-state.json"
    target.write_text(json.dumps(payload), encoding="utf-8")
    return target


def test_a_missing_file_is_itself_a_signal(tmp_path):
    block = backup_state.read(path=tmp_path / "backup-state.json")
    assert block["state"] == "missing"
    assert "timer" in block["detail"]


def test_a_fresh_success_is_ok(tmp_path):
    _status(tmp_path, at=datetime.now(UTC).isoformat(), ok=True,
            archive="a.zip", bytes=10, verified=True)
    block = backup_state.read(path=tmp_path / "backup-state.json")
    assert block["state"] == "ok"
    assert block["archive"] == "a.zip"
    assert block["age_s"] is not None and block["age_s"] < 60


def test_a_success_older_than_the_window_is_stale(tmp_path):
    old = (datetime.now(UTC) - timedelta(hours=48)).isoformat()
    _status(tmp_path, at=old, ok=True, archive="a.zip")
    block = backup_state.read(path=tmp_path / "backup-state.json")
    assert block["state"] == "stale"
    assert "limit" in block["detail"]


def test_one_missed_night_is_tolerated(tmp_path):
    """The timer is daily; 20 h old means "last night ran", not "stopped"."""
    recent = (datetime.now(UTC) - timedelta(hours=20)).isoformat()
    _status(tmp_path, at=recent, ok=True)
    assert backup_state.read(path=tmp_path / "backup-state.json")["state"] == "ok"


def test_a_failed_run_reports_the_error(tmp_path):
    _status(tmp_path, at=datetime.now(UTC).isoformat(), ok=False,
            error="ValueError: required source database is missing or empty")
    block = backup_state.read(path=tmp_path / "backup-state.json")
    assert block["state"] == "failed"
    assert "missing or empty" in block["error"]


@pytest.mark.parametrize("content", ["{", "[]", "not json at all"])
def test_a_nonsense_file_cannot_break_health(tmp_path, content):
    target = tmp_path / "backup-state.json"
    target.write_text(content, encoding="utf-8")
    block = backup_state.read(path=target)
    assert block["state"] == "unreadable"
    assert block["detail"]


def test_an_unreadable_path_cannot_break_health(tmp_path):
    directory = tmp_path / "backup-state.json"
    directory.mkdir()
    assert backup_state.read(path=directory)["state"] == "unreadable"


def test_the_directory_comes_from_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("NBX_BACKUP_DIR", str(tmp_path / "backups"))
    assert backup_state.backup_dir() == tmp_path / "backups"
    monkeypatch.delenv("NBX_BACKUP_DIR")
    monkeypatch.setenv("NBX_JOURNAL_DB", str(tmp_path / "data" / "journal.db"))
    assert backup_state.backup_dir() == tmp_path / "data" / "backup"


def test_the_job_and_the_reader_agree_on_the_file_and_the_schema(tmp_path):
    """The writer lives in scripts/, the reader in server/: they must not drift."""
    archive_dir = tmp_path / "backup"
    # Write the status the way the job does, then read it the way the app does.
    sb.write_status(archive_dir, {"ok": True, "archive": "nobitrader-state-x.zip",
                                  "bytes": 123, "verified": True, "pruned": 2, "kept": 8,
                                  "alert": {"sent": False, "reason": "not-configured"}})
    assert (archive_dir / backup_state.STATUS_NAME).exists()
    block = backup_state.read(path=archive_dir / backup_state.STATUS_NAME)
    assert block["state"] == "ok"
    assert block["verified"] is True
    assert block["pruned"] == 2 and block["kept"] == 8
    assert block["alert"] == {"sent": False, "reason": "not-configured"}


def test_a_successful_cli_run_records_a_status_file(tmp_path, capsys):
    for name in ("journal.db", "auth.db", "live_execution.db"):
        with contextlib.closing(sqlite3.connect(tmp_path / name)) as conn:
            conn.execute("CREATE TABLE t (v TEXT)")
            conn.execute("INSERT INTO t VALUES ('x')")
            conn.commit()
    code = sb.main(["backup", "--output", str(tmp_path / "backup"),
                    "--journal", str(tmp_path / "journal.db"),
                    "--auth", str(tmp_path / "auth.db"),
                    "--live", str(tmp_path / "live_execution.db"),
                    "--json", "--no-notify"])
    assert code == 0
    capsys.readouterr()
    status = json.loads((tmp_path / "backup" / "backup-state.json").read_text(encoding="utf-8"))
    assert status["ok"] is True
    assert status["verified"] is True
    assert status["archive"].endswith(".zip")


def test_a_failed_cli_run_records_the_failure(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(sb, "_alert", lambda *_a, **_k: {"sent": False, "reason": "not-configured"})
    out = tmp_path / "backup"
    code = sb.main(["backup", "--output", str(out),
                    "--journal", str(tmp_path / "nope.db"),
                    "--auth", str(tmp_path / "nope2.db"),
                    "--live", str(tmp_path / "nope3.db"), "--json"])
    assert code == 1
    capsys.readouterr()
    status = json.loads((out / "backup-state.json").read_text(encoding="utf-8"))
    assert status["ok"] is False
    assert "missing or empty" in status["error"]


def test_the_status_cli_reports_and_exits_on_the_recorded_outcome(tmp_path, capsys):
    out = tmp_path / "backup"
    sb.write_status(out, {"ok": True, "archive": "a.zip"})
    assert sb.main(["status", "--output", str(out)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    sb.write_status(out, {"ok": False, "error": "boom"})
    assert sb.main(["status", "--output", str(out)]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "boom"
    assert sb.main(["status", "--output", str(tmp_path / "nowhere")]) == 1


def test_the_status_file_is_never_a_pruning_candidate(tmp_path):
    out = tmp_path / "backup"
    sb.write_status(out, {"ok": True, "archive": "a.zip"})
    sb.prune(out, keep_daily=0, keep_weekly=0)
    assert (out / "backup-state.json").exists()


def test_health_publishes_the_backup_block(monkeypatch, tmp_path):
    """The endpoint an uptime monitor reads must carry the answer."""
    import main

    monkeypatch.setenv("NBX_BACKUP_DIR", str(tmp_path))
    _status(tmp_path, at=datetime.now(UTC).isoformat(), ok=True, archive="a.zip",
            bytes=99, verified=True)
    block = main._backup_snapshot()
    assert block["state"] == "ok"
    assert block["bytes"] == 99


def test_health_survives_a_reader_that_raises(monkeypatch):
    import main

    def boom():
        raise RuntimeError("filesystem on fire")

    monkeypatch.setattr(main.backup_state, "view", boom)
    assert main._backup_snapshot()["state"] == "unreadable"
