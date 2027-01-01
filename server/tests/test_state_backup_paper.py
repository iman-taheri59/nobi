"""The archive has to contain the account, and say so when it does not.

Fix 1 of the 2026-12-29 review. Until then `state_backup.py` archived three
SQLite databases — journal, auth, live execution — and not `paper_state.json`,
which is the *only* copy of the account's equity, open legs, trade ledger and
kill-switch latch. The job reported `ok`, `verified: true`, and `/api/health`
agreed, because nothing it checked was the account. These tests make the
archive's completeness a thing the code states rather than a thing the operator
assumes.
"""
from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import sys
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import state_backup as sb  # noqa: E402


def _database(path: Path, value: str = "x") -> None:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE sample (value TEXT NOT NULL)")
        conn.execute("INSERT INTO sample VALUES (?)", (value,))
        conn.commit()


def _three(tmp_path: Path) -> tuple[Path, Path, Path]:
    journal, auth, live = (tmp_path / name for name in
                           ("journal.db", "auth.db", "live_execution.db"))
    for path in (journal, auth, live):
        _database(path)
    return journal, auth, live


def _paper(tmp_path: Path, **overrides) -> Path:
    path = tmp_path / "paper_state.json"
    path.write_text(json.dumps({
        "start_equity": 100_000.0, "equity": 79_315.69, "cash": 76_661.10,
        "peak_equity": 100_000.0, "max_drawdown_pct": 20.704, "orders": [],
        **overrides,
    }), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# In the archive
# --------------------------------------------------------------------------- #
def test_the_paper_account_is_archived_and_verified(tmp_path):
    journal, auth, live = _three(tmp_path)
    paper = _paper(tmp_path)

    archive = sb.create_backup(tmp_path / "b.zip", journal, auth, live, paper)
    report = sb.verify_archive(archive)

    assert report["format"] == 3
    assert report["files"]["paper_state.json"]["keys"] == 6
    # The SQLite members are still checked as databases, the JSON one as JSON.
    assert report["files"]["journal.db"]["tables"] >= 1
    assert "tables" not in report["files"]["paper_state.json"]


def test_a_corrupt_paper_state_refuses_the_backup(tmp_path):
    """An archive holding an unparseable account is not a backup of anything."""
    journal, auth, live = _three(tmp_path)
    paper = tmp_path / "paper_state.json"
    paper.write_text('{"equity": 1.0, "orders": [', encoding="utf-8")

    with pytest.raises(ValueError, match="paper state"):
        sb.create_backup(tmp_path / "b.zip", journal, auth, live, paper)


def test_a_tampered_paper_state_fails_verification(tmp_path):
    journal, auth, live = _three(tmp_path)
    archive = sb.create_backup(tmp_path / "b.zip", journal, auth, live, _paper(tmp_path))
    with zipfile.ZipFile(archive) as zipped:
        members = {name: zipped.read(name) for name in zipped.namelist()}
    members["paper_state.json"] = members["paper_state.json"].replace(b'79', b'99')
    with zipfile.ZipFile(archive, "w") as zipped:
        for name, data in members.items():
            zipped.writestr(name, data)

    with pytest.raises(ValueError, match="checksum mismatch"):
        sb.verify_archive(archive)


# --------------------------------------------------------------------------- #
# Or, honestly, not in the archive
# --------------------------------------------------------------------------- #
def test_a_missing_paper_state_is_recorded_not_silently_skipped(tmp_path):
    """The old defect was silence: `ok` while the account had no copy anywhere."""
    journal, auth, live = _three(tmp_path)
    archive = sb.create_backup(tmp_path / "b.zip", journal, auth, live,
                              tmp_path / "does-not-exist.json")

    with zipfile.ZipFile(archive) as zipped:
        manifest = json.loads(zipped.read("manifest.json"))
        assert "paper_state.json" not in zipped.namelist()
    assert manifest["files"]["paper_state.json"]["present"] is False
    report = sb.verify_archive(archive)
    assert report["files"]["paper_state.json"] == {"present": False}


def test_the_daily_status_says_whether_the_account_was_included(tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "_alert", lambda *_a, **_k: {"sent": False, "reason": "test"})
    journal, auth, live = _three(tmp_path)
    paper = _paper(tmp_path)
    out = tmp_path / "backup"

    with contextlib.redirect_stdout(io.StringIO()):
        assert sb.main(["backup", "--output", str(out), "--journal", str(journal),
                        "--auth", str(auth), "--live", str(live), "--paper", str(paper),
                        "--json", "--no-notify"]) == 0
    status = sb.read_status(out)
    assert status["paper_state"]["present"] is True
    assert status["paper_state"]["bytes"] > 0

    # A second directory: archive names carry a one-second stamp.
    out2 = tmp_path / "backup-2"
    with contextlib.redirect_stdout(io.StringIO()):
        assert sb.main(["backup", "--output", str(out2), "--journal", str(journal),
                        "--auth", str(auth), "--live", str(live),
                        "--paper", str(tmp_path / "absent.json"),
                        "--json", "--no-notify"]) == 0
    assert sb.read_status(out2)["paper_state"]["present"] is False


def test_health_turns_a_missing_account_into_a_sentence(tmp_path):
    """/api/health passes the block through; the gap must not be an empty field."""
    from backup_state import read

    # Pin the clock: a relative "now" makes a fixed `at` turn stale 36 h later
    # and the test fail on every machine that keeps running past the day it was
    # written. The staleness boundary itself is tested separately.
    now = datetime(2026, 12, 29, 5, 0, tzinfo=UTC)
    payload = {"at": "2026-12-29T04:30:00+00:00", "ok": True, "archive": "x.zip",
               "verified": True, "paper_state": {"present": False, "bytes": None}}
    path = tmp_path / "_backup_state_tmp.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    block = read(now=now, path=path)
    assert block["state"] == "ok"          # the run did happen, and did work
    assert block["paper_state"] == {"present": False, "bytes": None}
    assert "paper account" in block["detail"]

    payload["paper_state"] = {"present": True, "bytes": 4_096}
    path.write_text(json.dumps(payload), encoding="utf-8")
    block = read(now=now, path=path)
    assert "detail" not in block or "paper account" not in block["detail"]


# --------------------------------------------------------------------------- #
# And the timer actually passes the path
# --------------------------------------------------------------------------- #
def test_the_state_backup_unit_archives_the_paper_account():
    """A flag the script supports but the unit never passes is a flag that
    does nothing — the deployment is the thing that has to change."""
    unit = (ROOT / "deploy" / "nobi-state-backup.service").read_text(encoding="utf-8")
    exec_start = unit.split("ExecStart=", 1)[1].split("\n\n", 1)[0]
    assert "--paper /srv/nobi-data/paper_state.json" in exec_start.replace("\\\n", " ")
    for already in ("--journal", "--auth", "--live", "--verify"):
        assert already in exec_start
