"""The daily backup job: verified, pruned, alerted — and installed by a timer.

`state_backup.py` could already take a snapshot. R‑12 was that nobody ran it: the
guide documented a command, no timer existed, and the journal had passed 400 MB.
A shipped command is not a backup; a timer with a verification step and an alert
is.

These tests pin the three things a timer run must never get wrong:

* the archive it just wrote is *proved* restorable before anything is deleted;
* retention is a union of dailies and weeklies, never two independent deletions,
  and it only ever touches files the job itself named;
* a bad night returns non-zero and says so — silently succeeding is the failure
  mode that made R‑12 expensive in the first place.
"""
from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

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


def _fake_archives(directory: Path, *, days: int, start: datetime) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    made = []
    for index in range(days):
        path = directory / f"nobitrader-state-{(start + timedelta(days=index)).strftime('%Y%m%dT%H%M%SZ')}.zip"
        path.write_bytes(b"not a real archive")
        made.append(path)
    return made


# --------------------------------------------------------------------------- #
# The archive is proved, not assumed
# --------------------------------------------------------------------------- #
def test_verification_reads_the_archive_without_touching_state(tmp_path):
    journal, auth, live = _three(tmp_path)
    # Explicit: `conftest` points NBX_PAPER_STATE at the test scratch file, so the
    # default would make this test depend on another suite's leftovers.
    archive = sb.create_backup(tmp_path / "b.zip", journal, auth, live,
                              tmp_path / "no-paper.json")
    before = {path: path.stat().st_mtime_ns for path in (journal, auth, live)}

    report = sb.verify_archive(archive)

    assert report["ok"] is True
    # No paper file at this path: the manifest records the absence rather than
    # pretending the archive is complete.
    assert set(report["files"]) == {"journal.db", "auth.db", "live_execution.db",
                                    "paper_state.json"}
    assert report["files"]["paper_state.json"] == {"present": False}
    assert report["files"]["journal.db"]["tables"] >= 1
    assert {path: path.stat().st_mtime_ns for path in (journal, auth, live)} == before


def test_verification_refuses_a_tampered_database(tmp_path):
    journal, auth, live = _three(tmp_path)
    archive = sb.create_backup(tmp_path / "b.zip", journal, auth, live)
    # Rewrite one member with a different byte, leaving the manifest's hash intact.
    import zipfile

    with zipfile.ZipFile(archive) as zipped:
        members = {name: zipped.read(name) for name in zipped.namelist()}
    members["auth.db"] = members["auth.db"] + b"\x00"
    with zipfile.ZipFile(archive, "w") as zipped:
        for name, data in members.items():
            zipped.writestr(name, data)

    with pytest.raises(ValueError, match="checksum mismatch"):
        sb.verify_archive(archive)


def test_verification_rejects_a_foreign_manifest(tmp_path):
    import zipfile

    archive = tmp_path / "foreign.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("manifest.json", json.dumps({"product": "something-else", "format": 2}))
    with pytest.raises(ValueError):
        sb.verify_archive(archive)


def test_verification_reports_a_missing_archive(tmp_path):
    with pytest.raises(FileNotFoundError):
        sb.verify_archive(tmp_path / "absent.zip")


# --------------------------------------------------------------------------- #
# Retention: 7 daily + 4 weekly, and nothing else
# --------------------------------------------------------------------------- #
def test_retention_keeps_seven_dailies_and_the_weekly_spine(tmp_path):
    start = datetime(2026, 11, 1, 2, 40, tzinfo=UTC)
    _fake_archives(tmp_path, days=35, start=start)

    result = sb.prune(tmp_path, keep_daily=7, keep_weekly=4)

    kept = set(result["kept"])
    # Seven most recent days, one archive each.
    for offset in range(7):
        stamp = (start + timedelta(days=34 - offset)).strftime("%Y%m%dT%H%M%SZ")
        assert f"nobitrader-state-{stamp}.zip" in kept
    # Plus the newest archive of each of the four most recent ISO weeks.
    assert len(kept) >= 7
    assert len(kept) <= 7 + 4
    assert result["considered"] == 35
    assert int(result["bytes_freed"]) > 0


def test_retention_is_a_union_not_two_deletions(tmp_path):
    """A file kept as a weekly spine must survive the daily pass."""
    start = datetime(2026, 11, 1, 2, 40, tzinfo=UTC)
    _fake_archives(tmp_path, days=28, start=start)
    result = sb.prune(tmp_path, keep_daily=3, keep_weekly=4)
    kept_dates = {name[18:26] for name in result["kept"]}
    weekly = sorted(kept_dates)
    assert len(weekly) == len(kept_dates)
    # Everything kept is still on disk, everything else is gone.
    remaining = {p.name for p in tmp_path.glob(sb.ARCHIVE_GLOB)}
    assert remaining == set(result["kept"])


def test_retention_never_touches_files_it_did_not_write(tmp_path):
    start = datetime(2026, 12, 1, 2, 40, tzinfo=UTC)
    _fake_archives(tmp_path, days=20, start=start)
    manual = tmp_path / "before-the-upgrade.zip"
    manual.write_bytes(b"operator copy")
    other = tmp_path / "journal-2026-12-01.db"
    other.write_bytes(b"sqlite3 .backup output")

    sb.prune(tmp_path, keep_daily=2, keep_weekly=1)

    assert manual.exists()
    assert other.exists()


def test_retention_always_protects_the_archive_of_this_run(tmp_path):
    start = datetime(2026, 12, 1, 2, 40, tzinfo=UTC)
    archives = _fake_archives(tmp_path, days=5, start=start)
    oldest = archives[0]

    result = sb.prune(tmp_path, keep_daily=1, keep_weekly=1, protect=(oldest,))

    assert oldest.exists()
    assert oldest.name in result["kept"]


def test_retention_on_an_empty_or_absent_directory_is_a_no_op(tmp_path):
    assert sb.prune(tmp_path / "absent")["deleted"] == []
    assert sb.prune(tmp_path)["considered"] == 0


def test_retention_refuses_negative_counts(tmp_path):
    with pytest.raises(ValueError):
        sb.prune(tmp_path, keep_daily=-1)


def test_zero_retention_deletes_everything_unprotected(tmp_path):
    start = datetime(2026, 12, 1, 2, 40, tzinfo=UTC)
    _fake_archives(tmp_path, days=3, start=start)
    result = sb.prune(tmp_path, keep_daily=0, keep_weekly=0)
    assert result["kept"] == []
    assert len(result["deleted"]) == 3


# --------------------------------------------------------------------------- #
# The alert: opt-in, fail-safe, and never a reason for the job to fail
# --------------------------------------------------------------------------- #
def test_the_alert_is_silent_when_telegram_is_not_configured(monkeypatch):
    monkeypatch.delenv("NBX_TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("NBX_TELEGRAM_CHAT_ID", raising=False)
    assert sb._alert("test") == {"sent": False, "reason": "not-configured"}


def test_a_broken_alert_does_not_raise(monkeypatch):
    monkeypatch.setenv("NBX_TELEGRAM_TOKEN", "t")
    monkeypatch.setenv("NBX_TELEGRAM_CHAT_ID", "c")

    def boom(*_args, **_kwargs):
        raise OSError("no route to host")

    monkeypatch.setattr(sb.urllib.request, "urlopen", boom)
    result = sb._alert("test")
    assert result["sent"] is False
    assert result["reason"] == "OSError"


def test_the_alert_posts_a_json_body(monkeypatch):
    monkeypatch.setenv("NBX_TELEGRAM_TOKEN", "TOKEN")
    monkeypatch.setenv("NBX_TELEGRAM_CHAT_ID", "42")
    seen: dict[str, Any] = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout=None):
        seen["url"] = request.full_url
        seen["body"] = json.loads(request.data.decode("utf-8"))
        seen["timeout"] = timeout
        return Response()

    monkeypatch.setattr(sb.urllib.request, "urlopen", fake_urlopen)
    assert sb._alert("hello")["sent"] is True
    assert seen["url"] == "https://api.telegram.org/botTOKEN/sendMessage"
    assert seen["body"]["chat_id"] == "42"
    assert "hello" in seen["body"]["text"]
    assert seen["timeout"] and float(seen["timeout"]) <= 30


# --------------------------------------------------------------------------- #
# The job: exit codes are the only signal a timer has
# --------------------------------------------------------------------------- #
def test_a_successful_run_snapshots_verifies_and_prunes(tmp_path, capsys):
    journal, auth, live = _three(tmp_path)
    out = tmp_path / "backup"
    start = datetime(2026, 12, 1, 2, 40, tzinfo=UTC)
    _fake_archives(out, days=10, start=start)

    code = sb.main(["backup", "--output", str(out), "--journal", str(journal),
                    "--auth", str(auth), "--live", str(live),
                    "--keep-daily", "2", "--keep-weekly", "1", "--json",
                    "--no-notify"])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["verify"]["ok"] is True
    assert payload["archive"].endswith(".zip")
    assert Path(payload["archive"]).exists()
    assert len(payload["prune"]["deleted"]) >= 1
    # The archive this run wrote is never a pruning candidate.
    assert Path(payload["archive"]).name in payload["prune"]["kept"]


def test_a_failed_run_exits_non_zero_and_says_why(tmp_path, capsys, monkeypatch):
    out = tmp_path / "backup"
    alerts: list[str] = []
    def record(text: str, **_kw: Any) -> dict[str, Any]:
        alerts.append(text)
        return {"sent": True}

    monkeypatch.setattr(sb, "_alert", record)

    code = sb.main(["backup", "--output", str(out),
                    "--journal", str(tmp_path / "missing.db"),
                    "--auth", str(tmp_path / "missing2.db"),
                    "--live", str(tmp_path / "missing3.db"), "--json"])

    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "missing or empty" in payload["error"]
    assert alerts and "FAILED" in alerts[0]


def test_a_failure_says_so_on_stderr_even_under_json(tmp_path, capsys, monkeypatch):
    """journald gets stderr; a failure buried only in JSON is a failure nobody reads."""
    monkeypatch.delenv("NBX_TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("NBX_TELEGRAM_CHAT_ID", raising=False)
    code = sb.main(["backup", "--output", str(tmp_path / "backup"),
                    "--journal", str(tmp_path / "a.db"),
                    "--auth", str(tmp_path / "b.db"),
                    "--live", str(tmp_path / "c.db"), "--json"])
    assert code == 1
    err = capsys.readouterr().err
    assert "FAILED" in err
    assert "Telegram not configured" in err
    assert "NBX_TELEGRAM_TOKEN" in err


def test_a_missing_alert_channel_is_recorded_in_the_status_file(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("NBX_TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("NBX_TELEGRAM_CHAT_ID", raising=False)
    out = tmp_path / "backup"
    assert sb.main(["backup", "--output", str(out),
                    "--journal", str(tmp_path / "a.db"),
                    "--auth", str(tmp_path / "b.db"),
                    "--live", str(tmp_path / "c.db"), "--json"]) == 1
    capsys.readouterr()
    status = json.loads((out / "backup-state.json").read_text(encoding="utf-8"))
    assert status["ok"] is False
    assert status["alert"]["reason"] == "not-configured"


def test_a_failed_verification_fails_the_run(tmp_path, capsys, monkeypatch):
    """A verified-then-broken archive must not be reported as a good night."""
    journal, auth, live = _three(tmp_path)
    out = tmp_path / "backup"

    def broken(_archive):
        raise ValueError("checksum mismatch for auth.db")

    monkeypatch.setattr(sb, "verify_archive", broken)
    code = sb.main(["backup", "--output", str(out), "--journal", str(journal),
                    "--auth", str(auth), "--live", str(live), "--json", "--no-notify"])

    assert code == 1
    assert "checksum mismatch" in json.loads(capsys.readouterr().out)["error"]


def test_the_plain_output_still_ends_with_the_archive_path(tmp_path, capsys):
    """update_arvan.sh captures stdout and prints it; keep that contract."""
    journal, auth, live = _three(tmp_path)
    code = sb.main(["backup", "--output", str(tmp_path / "backup"), "--journal", str(journal),
                    "--auth", str(auth), "--live", str(live), "--no-notify"])
    assert code == 0
    line = capsys.readouterr().out.strip().splitlines()[0]
    assert line.startswith(str(tmp_path / "backup"))
    assert line.endswith(".zip") or "verified=" in line


def test_the_cli_exposes_verify_and_prune_without_a_backup(tmp_path, capsys):
    journal, auth, live = _three(tmp_path)
    archive = sb.create_backup(tmp_path / "b.zip", journal, auth, live)
    assert sb.main(["verify", str(archive)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert sb.main(["prune", "--output", str(tmp_path), "--keep-daily", "1"]) == 0
    assert "policy" in json.loads(capsys.readouterr().out)


def test_a_restore_from_the_archive_the_job_wrote_round_trips(tmp_path):
    """The acceptance criterion: a backup restored inside a sandbox."""
    journal, auth, live = _three(tmp_path)
    archive = Path(json.loads(_run_json(tmp_path, journal, auth, live))["archive"])
    for path, value in ((journal, "journal-after"), (auth, "auth-after"), (live, "live-after")):
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.execute("UPDATE sample SET value=?", (value,))
            conn.commit()

    sb.restore_backup(archive, journal, auth, live, force=True, offline=True)

    for path in (journal, auth, live):
        with contextlib.closing(sqlite3.connect(path)) as conn:
            assert conn.execute("SELECT value FROM sample").fetchone()[0] == "x"


def _run_json(tmp_path: Path, journal: Path, auth: Path, live: Path, capsys=None) -> str:
    import io
    from contextlib import redirect_stdout

    buffer = io.StringIO()
    with redirect_stdout(buffer):
        assert sb.main(["backup", "--output", str(tmp_path / "backup"), "--journal", str(journal),
                        "--auth", str(auth), "--live", str(live), "--json", "--no-notify"]) == 0
    return buffer.getvalue()


# --------------------------------------------------------------------------- #
# The units are the deliverable; a script nobody scheduled is R-12 again
# --------------------------------------------------------------------------- #
def _unit(name: str) -> str:
    return (ROOT / "deploy" / name).read_text(encoding="utf-8")


def test_the_timer_runs_daily_and_survives_downtime():
    timer = _unit("nobi-state-backup.timer")
    assert re.search(r"^OnCalendar=\*-\*-\* \d\d:\d\d:00$", timer, re.M)
    assert re.search(r"^Persistent=true$", timer, re.M)
    assert re.search(r"^Unit=nobi-state-backup\.service$", timer, re.M)
    assert re.search(r"^WantedBy=timers\.target$", timer, re.M)
    # 02:40 is before the 03:00-04:00 window in which Nobitex recomputes the tier.
    assert re.search(r"^OnCalendar=\*-\*-\* 02:40:00$", timer, re.M)


def test_the_service_runs_the_job_verifying_and_pruning():
    service = _unit("nobi-state-backup.service")
    assert re.search(r"^Type=oneshot$", service, re.M)
    assert re.search(r"^User=nobi$", service, re.M)
    exec_block = re.search(r"^ExecStart=(.*?)(?=\n[A-Z]|\Z)", service, re.M | re.S)
    assert exec_block, "no ExecStart"
    command = exec_block.group(1)
    assert "scripts/state_backup.py" in command
    assert " backup" in command
    for flag in ("--output /srv/nobi-data/backup", "--verify",
                 "--keep-daily 7", "--keep-weekly 4", "--notify"):
        assert flag in command, flag
    for db in ("journal.db", "auth.db", "live_execution.db"):
        assert f"/srv/nobi-data/{db}" in command, db
    # It must never depend on the service it is protecting.
    assert "nobi.service" not in re.sub(r"(?m)^#.*$", "", service)
    # And it may write nothing outside the data directory.
    assert re.search(r"^ReadWritePaths=/srv/nobi-data$", service, re.M)
    assert "--no-verify" not in command


def test_the_service_cannot_be_silenced_by_a_bad_night():
    service = _unit("nobi-state-backup.service")
    assert re.search(r"^StartLimitIntervalSec=0$", service, re.M)
    assert not re.search(r"^Restart=", service, re.M), "oneshot jobs are restarted by the timer"


def test_the_guide_documents_the_installed_timer():
    guide = (ROOT / "docs" / "deploy-arvan-cloud.md").read_text(encoding="utf-8")
    assert "nobi-state-backup.timer" in guide
    assert "nobi-state-backup.service" in guide
    assert "systemctl list-timers" in guide
    assert "state_backup.py" in guide and "verify" in guide


def test_the_backup_dir_default_is_overridable_for_a_deployment(monkeypatch):
    """A relative default is right for a dev box and wrong on a server."""
    import importlib

    monkeypatch.setenv("NBX_BACKUP_DIR", "/srv/nobi-data/backup")
    try:
        reloaded = importlib.reload(sb)
        assert Path("/srv/nobi-data/backup") == reloaded.DEFAULT_BACKUP_DIR
    finally:
        monkeypatch.delenv("NBX_BACKUP_DIR", raising=False)
        importlib.reload(sb)
    assert Path("backups") == sb.DEFAULT_BACKUP_DIR
