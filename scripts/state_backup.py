#!/usr/bin/env python3
"""Atomic backup and guarded restore for nobitrader SQLite state.

The archive deliberately excludes API keys and .env. SQLite's online backup API
produces a per-database snapshot, not a cross-database transaction. Archives
contain sensitive account data. Restore is OFFLINE ONLY; stop every writer first.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_JOURNAL = Path(os.getenv("NBX_JOURNAL_DB") or ROOT / "server" / "journal.db")
DEFAULT_AUTH = Path(os.getenv("NBX_AUTH_DB") or ROOT / "server" / "auth.db")
DEFAULT_LIVE = Path(os.getenv("NBX_LIVE_DB") or ROOT / "server" / "live_execution.db")
#: The paper account. Not a database: one JSON document that holds the equity,
#: the open legs, the trade ledger and the kill-switch latch. It was left out of
#: every archive until 2026-12-29 while `backup.state` kept reporting `ok` and
#: `verified: true` about the three databases — so the one file that answers
#: "what happened to the account?" had no copy anywhere. It does now.
DEFAULT_PAPER = Path(os.getenv("NBX_PAPER_STATE") or "/srv/nobi-data/paper_state.json")
#: 2 -> 3: adds `paper_state.json` (a JSON document, so `verify_archive` must not
#: run SQLite's integrity check on it; the manifest records `kind` per file).
FORMAT_VERSION = 3
PAPER_MEMBER = "paper_state.json"

#: Where the daily job writes. A *relative* default is right for a developer and
#: wrong for a deployment, so the deployment overrides it with ``NBX_BACKUP_DIR``
#: (the systemd unit does exactly that) instead of the script guessing a path.
DEFAULT_BACKUP_DIR = Path(os.getenv("NBX_BACKUP_DIR") or "backups")

#: Only files this script wrote are ever deleted by retention.
ARCHIVE_GLOB = "nobitrader-state-*.zip"

#: The last run's outcome, next to the archives. It exists so that a failure is
#: visible even with no Telegram configured: `/api/health` reads this file and
#: reports `ok` / `failed` / `stale` / `missing`. A backup job whose only failure
#: channel is a bot token nobody has created yet is R-12 all over again.
STATUS_NAME = "backup-state.json"
_ARCHIVE_RE = re.compile(r"^nobitrader-state-(\d{8}T\d{6}Z)\.zip$")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot(source: Path, destination: Path) -> None:
    if not source.is_file():
        raise FileNotFoundError("required source database is missing")
    if source.stat().st_size == 0:
        raise ValueError("required source database is empty")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # sqlite3.Connection's context manager commits/rolls back but does not
    # close. POSIX lets a still-open temporary file be unlinked; Windows does
    # not, so explicit closing is part of the portability contract.
    with (
        contextlib.closing(sqlite3.connect(
            source.resolve().as_uri() + "?mode=ro", uri=True,
        )) as src,
        contextlib.closing(sqlite3.connect(destination)) as dst,
    ):
        src.backup(dst)
        result = dst.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError(f"snapshot integrity check failed for {source}")


def _paper_meta(source: Path) -> dict[str, object]:
    """Prove the paper-state document is a non-empty JSON object before archiving."""
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"paper state is not readable JSON: {type(exc).__name__}") from exc
    if not isinstance(payload, dict) or not payload:
        raise ValueError("paper state is not a non-empty JSON object")
    return {"kind": "json", "sha256": _sha256(source), "bytes": source.stat().st_size}


def create_backup(
    output: Path, journal: Path = DEFAULT_JOURNAL, auth: Path = DEFAULT_AUTH,
    live: Path = DEFAULT_LIVE, paper: Path | None = None,
) -> Path:
    sources = (journal.resolve(), auth.resolve(), live.resolve())
    if len(set(sources)) != 3:
        raise ValueError("state domains must use distinct database paths")
    if any(not source.is_file() or source.stat().st_size == 0 for source in sources):
        raise ValueError("required source database is missing or empty; backup refused")
    output = output.resolve()
    if output.suffix.lower() != ".zip":
        output.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        output = output / f"nobitrader-state-{stamp}.zip"
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if output.exists():
        raise FileExistsError("backup already exists; choose another output name")
    with tempfile.TemporaryDirectory(prefix="nobi-backup-") as raw_tmp:
        tmp = Path(raw_tmp)
        files = {"journal.db": journal, "auth.db": auth, "live_execution.db": live}
        manifest_files: dict[str, dict[str, object]] = {}
        extra: dict[str, Path] = {}
        for name, source in files.items():
            snap = tmp / name
            _snapshot(source, snap)
            manifest_files[name] = {"kind": "sqlite", "sha256": _sha256(snap),
                                    "bytes": snap.stat().st_size}
        # The paper account is one JSON document, not a database: it is copied
        # rather than snapshotted, and `verify_archive` parses it instead of
        # running SQLite's integrity check on it.
        paper_src = Path(paper if paper is not None else DEFAULT_PAPER).expanduser()
        if paper_src.is_file():
            snap = tmp / PAPER_MEMBER
            shutil.copy2(paper_src, snap)
            manifest_files[PAPER_MEMBER] = _paper_meta(snap)
            extra[PAPER_MEMBER] = snap
        else:
            # Loud, not fatal: losing the journal archive because the account file
            # moved would trade one gap for a worse one. The status record carries
            # `paper_state: {present: false}` so the gap is visible from /api/health.
            manifest_files[PAPER_MEMBER] = {"present": False, "missing": str(paper_src)}
        manifest = {
            "format": FORMAT_VERSION,
            "created_at": datetime.now(UTC).isoformat(),
            "product": "nobitrader",
            "contains_secrets": False,  # excludes environment/API credentials, NOT public data
            "sensitive_account_data": True,
            "consistency": "per-database; not a cross-database transaction",
            "files": manifest_files,
        }
        (tmp / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        fd, raw_partial = tempfile.mkstemp(prefix=".nobi-backup-", dir=output.parent)
        partial = Path(raw_partial)
        try:
            with os.fdopen(fd, "w+b") as file:
                with zipfile.ZipFile(file, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    for name in ("manifest.json", *files, *extra):
                        archive.write(tmp / name, name)
                file.flush()
                os.fsync(file.fileno())
            os.replace(partial, output)
        finally:
            partial.unlink(missing_ok=True)
    return output


def _safe_member(archive: zipfile.ZipFile, name: str, destination: Path) -> Path:
    if name not in archive.namelist():
        raise ValueError(f"backup is missing {name}")
    target = (destination / name).resolve()
    if target.parent != destination.resolve():
        raise ValueError("unsafe archive member")
    with archive.open(name) as source, target.open("wb") as sink:
        shutil.copyfileobj(source, sink)
    return target


def write_status(output: Path, payload: dict[str, object]) -> Path:
    """Record the outcome of one run, atomically, next to the archives.

    Written on success *and* on failure. `age` is the whole point: a job that
    stopped running (timer disabled, unit masked, clock wrong) leaves the last
    successes behind, and only a timestamp can tell "fine" from "stopped three
    days ago".
    """
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = output / STATUS_NAME
    record = {"at": datetime.now(UTC).isoformat(), "host": socket.gethostname(), **payload}
    fd, raw_partial = tempfile.mkstemp(prefix=".backup-state-", dir=output)
    partial = Path(raw_partial)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, default=str)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        partial.chmod(0o644)
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    return target


def read_status(output: Path) -> dict[str, object] | None:
    """The last recorded run, or None. Never raises on a half-written file."""
    target = Path(output) / STATUS_NAME
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def verify_archive(archive_path: Path) -> dict[str, object]:
    """Prove an archive is restorable *without* touching any live database.

    A backup nobody has opened is a hypothesis. This reads the manifest, checks
    every database against its recorded SHA-256 and size, and runs SQLite's own
    ``PRAGMA integrity_check`` on the extracted copy — the same three checks
    ``restore_backup`` performs before it replaces anything, minus the replacing.
    Raises on any problem so the job's exit code and alert are honest.
    """
    archive_path = Path(archive_path)
    if not archive_path.is_file():
        raise FileNotFoundError(f"archive not found: {archive_path}")
    with tempfile.TemporaryDirectory(prefix="nobi-verify-") as raw_tmp:
        tmp = Path(raw_tmp)
        with zipfile.ZipFile(archive_path) as archive:
            manifest = json.loads(_safe_member(archive, "manifest.json", tmp).read_text(encoding="utf-8"))
            if manifest.get("product") != "nobitrader":
                raise ValueError("unsupported backup format")
            archive_format = manifest.get("format")
            if archive_format not in (1, FORMAT_VERSION):
                raise ValueError(f"unsupported backup format version: {archive_format}")
            recorded = manifest.get("files")
            if not isinstance(recorded, dict) or not recorded:
                raise ValueError("manifest lists no files")
            files: dict[str, dict[str, object]] = {}
            for name, meta in recorded.items():
                if (meta or {}).get("present") is False:
                    # Absent at backup time; the manifest says so and there is
                    # nothing to verify. Reported, never silently skipped.
                    files[str(name)] = {"present": False}
                    continue
                path = _safe_member(archive, str(name), tmp)
                digest = _sha256(path)
                expected = str((meta or {}).get("sha256") or "")
                if not expected or not secrets_compare(digest, expected):
                    raise ValueError(f"checksum mismatch for {name}")
                size = path.stat().st_size
                if size == 0:
                    what = "file" if name == PAPER_MEMBER else "database"
                    raise ValueError(f"empty archived {what}: {name}")
                if meta.get("bytes") is not None and int(meta["bytes"]) != size:
                    raise ValueError(f"size mismatch for {name}")
                if meta.get("kind") == "json" or name.endswith(".json"):
                    try:
                        payload = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError) as exc:
                        raise ValueError(f"archived JSON is corrupt: {name}") from exc
                    if not isinstance(payload, dict) or not payload:
                        raise ValueError(f"archived JSON is not a non-empty object: {name}")
                    files[name] = {"sha256": digest, "bytes": size, "keys": len(payload)}
                    continue
                with contextlib.closing(sqlite3.connect(
                    path.resolve().as_uri() + "?mode=ro", uri=True,
                )) as conn:
                    result = conn.execute("PRAGMA integrity_check").fetchone()
                    tables = conn.execute(
                        "SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()
                if not result or result[0] != "ok":
                    raise ValueError(f"database integrity check failed for {name}")
                files[name] = {"sha256": digest, "bytes": size,
                               "tables": int(tables[0] if tables else 0)}
    return {
        "ok": True,
        "archive": str(archive_path),
        "format": archive_format,
        "created_at": manifest.get("created_at"),
        "files": files,
    }


def _archive_stamp(path: Path) -> datetime | None:
    match = _ARCHIVE_RE.match(path.name)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def prune(output: Path, *, keep_daily: int = 7, keep_weekly: int = 4,
          now: datetime | None = None, protect: tuple[Path, ...] = ()) -> dict[str, object]:
    """Keep 7 daily and 4 weekly archives; delete the rest. Nothing else is touched.

    The policy is a *union*, not two passes: a file survives if it is the newest
    sample of its day and that day is one of the newest ``keep_daily`` days, **or**
    if it is the newest sample of its ISO week and that week is one of the newest
    ``keep_weekly`` weeks. So a month of daily backups collapses to seven dailies
    plus the weekly spines, which is what "7 daily / 4 weekly" is supposed to mean
    — running two independent deletions would keep deleting each other's survivors.

    Only ``nobitrader-state-YYYYmmddTHHMMSSZ.zip`` files are considered, so a hand
    copy an operator dropped in the directory can never be deleted by a timer.
    """
    if keep_daily < 0 or keep_weekly < 0:
        raise ValueError("retention counts must be >= 0")
    output = Path(output)
    protected = {p.resolve() for p in protect}
    candidates: list[tuple[datetime, Path]] = []
    if output.is_dir():
        for path in output.glob(ARCHIVE_GLOB):
            stamp = _archive_stamp(path)
            if stamp is not None and path.is_file():
                candidates.append((stamp, path))
    candidates.sort(key=lambda item: (item[0], item[1].name), reverse=True)

    by_day: dict[str, list[Path]] = {}
    by_week: dict[str, list[Path]] = {}
    for stamp, path in candidates:                     # newest first
        by_day.setdefault(stamp.date().isoformat(), []).append(path)
        by_week.setdefault(f"{stamp.isocalendar()[0]}-W{stamp.isocalendar()[1]:02d}", []).append(path)

    keep: set[Path] = set(protected)
    for day in list(by_day)[:keep_daily]:
        keep.add(by_day[day][0])
    for week in list(by_week)[:keep_weekly]:
        keep.add(by_week[week][0])

    deleted: list[str] = []
    freed = 0
    for _stamp, path in candidates:
        if path in keep or path.resolve() in protected:
            continue
        try:
            size = path.stat().st_size
            path.unlink()
        except OSError as exc:                          # report, never abort the job
            deleted.append(f"{path.name} (kept: {exc})")
            continue
        freed += size
        deleted.append(path.name)

    return {
        "policy": {"keep_daily": keep_daily, "keep_weekly": keep_weekly,
                   "now": (now or datetime.now(UTC)).isoformat()},
        "considered": len(candidates),
        "kept": sorted(p.name for p in keep if p.exists()),
        "deleted": deleted,
        "bytes_freed": freed,
        "total_bytes": sum(p.stat().st_size for p in keep if p.exists()),
    }


def _alert(text: str, *, timeout: float = 8.0) -> dict[str, object]:
    """Send one Telegram line from the job itself; never raise, never hang.

    Deliberately does *not* import `server/notify.py`: this job must run when the
    app is down, wedged or mid-upgrade, which is exactly when `notify` may not be
    importable. Same two environment keys, stdlib-only transport.
    """
    token = os.getenv("NBX_TELEGRAM_TOKEN", "").strip()
    chat = os.getenv("NBX_TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        return {"sent": False, "reason": "not-configured"}
    text = f"{text}\nhost: {socket.gethostname()}"
    body = json.dumps({"chat_id": chat, "text": text[:4000],
                       "disable_web_page_preview": True}).encode("utf-8")
    request = urllib.request.Request(       # fixed https URL, never user input
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return {"sent": response.status == 200}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"sent": False, "reason": f"{type(exc).__name__}"}


def restore_backup(
    archive_path: Path,
    journal: Path = DEFAULT_JOURNAL,
    auth: Path = DEFAULT_AUTH,
    live: Path = DEFAULT_LIVE,
    paper: Path | None = None,
    *,
    force: bool = False,
    offline: bool = False,
) -> None:
    if not force:
        raise ValueError("restore is destructive; pass --force")
    if not offline:
        raise ValueError("restore requires stopped service and all writers; pass --offline")
    with tempfile.TemporaryDirectory(prefix="nobi-restore-") as raw_tmp:
        tmp = Path(raw_tmp)
        with zipfile.ZipFile(archive_path, "r") as archive:
            manifest_path = _safe_member(archive, "manifest.json", tmp)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            archive_format = manifest.get("format")
            if archive_format not in (1, FORMAT_VERSION) or manifest.get("product") != "nobitrader":
                raise ValueError("unsupported backup format")
            names = ["journal.db", "auth.db"]
            if archive_format >= 2:
                names.append("live_execution.db")
            # A v3 archive may hold the paper account. Restore it with the rest:
            # restoring the databases while leaving a newer, inconsistent
            # paper_state.json behind is how an account loses its own history.
            paper_in_archive = (
                archive_format >= 3 and PAPER_MEMBER in archive.namelist()
                and (manifest.get("files", {}).get(PAPER_MEMBER, {}).get("present") is not False)
            )
            if paper_in_archive:
                names.append(PAPER_MEMBER)
            extracted: dict[str, Path] = {}
            for name in names:
                path = _safe_member(archive, name, tmp)
                expected = manifest.get("files", {}).get(name, {}).get("sha256")
                if not expected or not secrets_compare(_sha256(path), str(expected)):
                    raise ValueError(f"checksum mismatch for {name}")
                if path.stat().st_size == 0:
                    what = "file" if name == PAPER_MEMBER else "database"
                    raise ValueError(f"empty archived {what}: {name}")
                if name == PAPER_MEMBER:
                    try:
                        if not isinstance(json.loads(path.read_text(encoding="utf-8")), dict):
                            raise ValueError("not an object")
                    except ValueError as exc:
                        raise ValueError("archived paper state is corrupt") from exc
                    extracted[name] = path
                    continue
                with contextlib.closing(sqlite3.connect(
                    path.resolve().as_uri() + "?mode=ro", uri=True,
                )) as conn:
                    result = conn.execute("PRAGMA integrity_check").fetchone()
                    if not result or result[0] != "ok":
                        raise ValueError(f"database integrity check failed for {name}")
                extracted[name] = path
        destinations = {"journal.db": journal, "auth.db": auth, "live_execution.db": live,
                        PAPER_MEMBER: Path(paper if paper is not None else DEFAULT_PAPER).expanduser()}
        targets = [destinations[name].resolve() for name in extracted]
        if len(set(targets)) != len(targets):
            raise ValueError("restore destinations must be distinct")
        if archive_path.resolve() in targets:
            raise ValueError("archive cannot also be a restore destination")
        for target in targets:
            if target.name == PAPER_MEMBER:
                continue
            if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
                raise ValueError("SQLite sidecars exist; stop/checkpoint all writers before offline restore")
        # Stage ALL replacements and undo copies before replacing the first DB.
        # Roll back ordinary failures. This is not crash-atomic across files;
        # --offline is an operator attestation, never a proof that writers stopped.
        stages: list[tuple[Path, Path, Path | None]] = []
        directories: list[Path] = []
        changed: list[tuple[Path, Path | None]] = []
        cleanup = True
        try:
            for name, destination in zip(extracted, targets, strict=True):
                destination.parent.mkdir(parents=True, exist_ok=True)
                directory = Path(tempfile.mkdtemp(prefix=".nobi-restore-", dir=destination.parent))
                directories.append(directory)
                staged = directory / "replacement.db"
                shutil.copy2(extracted[name], staged)
                staged.chmod(0o600)
                previous = directory / "previous.db" if destination.exists() else None
                if previous is not None:
                    shutil.copy2(destination, previous)
                    previous.chmod(0o600)
                recovery = directory / "recovery.json"
                recovery.write_text(json.dumps({
                    "destination": str(destination), "previous_exists": previous is not None,
                    "previous_sha256": _sha256(previous) if previous is not None else None,
                }), encoding="utf-8")
                recovery.chmod(0o600)
                stages.append((destination, staged, previous))
            for destination, staged, previous in stages:
                os.replace(staged, destination)
                changed.append((destination, previous))
        except BaseException:
            try:
                for destination, previous in reversed(changed):
                    if previous is None:
                        destination.unlink(missing_ok=True)
                    else:
                        os.replace(previous, destination)
            except OSError as exc:
                cleanup = False
                raise RuntimeError("restore rollback incomplete; private recovery copies retained") from exc
            raise
        finally:
            if cleanup:
                for directory in directories:
                    shutil.rmtree(directory)


def secrets_compare(left: str, right: str) -> bool:
    """Constant-time comparison without making the archive checksum a secret."""
    import secrets

    return secrets.compare_digest(left, right)


def _human(result: dict[str, object]) -> str:
    archive = result.get("archive")
    parts = [str(archive)]
    verified = result.get("verify")
    if isinstance(verified, dict) and verified.get("ok"):
        checked = (verified.get("files") or {}).values()
        dbs = sum(1 for f in checked if isinstance(f, dict) and "tables" in f)
        docs = sum(1 for f in checked if isinstance(f, dict) and "keys" in f)
        parts.append(f"verified={dbs}db" + (f"+{docs}file" if docs else ""))
        missing = [n for n, f in (verified.get("files") or {}).items()
                   if isinstance(f, dict) and f.get("present") is False]
        if missing:
            parts.append("MISSING=" + ",".join(missing))
    pruned = result.get("prune")
    if isinstance(pruned, dict):
        parts.append(f"pruned={len(pruned.get('deleted') or [])}"
                     f"/kept={len(pruned.get('kept') or [])}")
    return " ".join(parts)


def _daily_backup(args: argparse.Namespace) -> int:
    """One run of the daily job: snapshot, prove it, prune, and say what happened."""
    try:
        archive = create_backup(args.output, args.journal, args.auth, args.live,
                                getattr(args, "paper", None))
        result: dict[str, object] = {"ok": True, "archive": str(archive),
                                     "bytes": archive.stat().st_size}
        if args.verify:
            result["verify"] = verify_archive(archive)
        if args.keep_daily or args.keep_weekly:
            result["prune"] = prune(args.output, keep_daily=args.keep_daily,
                                    keep_weekly=args.keep_weekly, protect=(archive,))
        pruned_now = result.get("prune")
        deleted_now = len(pruned_now["deleted"]) if isinstance(pruned_now, dict) else 0
        result["alert"] = (_alert(
            "✅ nobi backup ok\n"
            f"archive: {archive.name} ({archive.stat().st_size // (1024 * 1024)} MB)\n"
            f"verified: {'yes' if args.verify else 'skipped'} · pruned: {deleted_now}")
            if args.notify_success else {"sent": False, "reason": "not-requested"})
    except Exception as exc:                       # one bad night must not stop the timer
        message = f"❌ nobi backup FAILED: {type(exc).__name__}: {exc}"
        alert = _alert(message) if args.notify else {"sent": False, "reason": "not-requested"}
        # A failed status write must not mask the real error.
        with contextlib.suppress(OSError):
            write_status(args.output, {"ok": False,
                                       "error": f"{type(exc).__name__}: {exc}",
                                       "alert": alert})
        # The human line always goes to stderr, even under --json: systemd writes
        # stderr to the journal, and a failure that exists only inside a JSON blob
        # is a failure nobody reads. `alert: not-configured` then gets its own line,
        # because "the alert was skipped because no bot exists" is the one thing an
        # operator must not have to infer from a JSON key.
        print(message, file=sys.stderr)
        if not alert.get("sent"):
            print("   alert not delivered: "
                  + ("Telegram not configured — set NBX_TELEGRAM_TOKEN and "
                     "NBX_TELEGRAM_CHAT_ID in /etc/nobi/nobi.env"
                     if alert.get("reason") == "not-configured"
                     else f"{alert.get('reason')}"),
                  file=sys.stderr)
        if args.json:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}",
                              "alert": alert}, ensure_ascii=False))
        return 1

    pruned_block = result.get("prune")
    kept_names = pruned_block.get("kept") if isinstance(pruned_block, dict) else None
    gone_names = pruned_block.get("deleted") if isinstance(pruned_block, dict) else None
    verify_block = result.get("verify")
    verified_files: dict[str, object] = (verify_block.get("files") or {}
                                         if isinstance(verify_block, dict) else {})
    paper_entry = verified_files.get(PAPER_MEMBER)
    paper_entry = paper_entry if isinstance(paper_entry, dict) else {}
    write_status(args.output, {
        "ok": True,
        "archive": Path(str(result["archive"])).name,
        "bytes": result.get("bytes"),
        "paper_state": {
            "present": bool(paper_entry.get("bytes")),
            "bytes": paper_entry.get("bytes"),
        },
        "verified": bool(isinstance(result.get("verify"), dict)),
        "pruned": len(gone_names or []),
        "kept": len(kept_names or []),
        "alert": result.get("alert"),
    })
    if args.json:
        print(json.dumps(result, ensure_ascii=False, default=str))
    else:
        print(_human(result))
        pruned = result.get("prune")
        deleted = pruned.get("deleted") if isinstance(pruned, dict) else None
        for name in deleted or []:
            print(f"pruned: {name}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    backup = sub.add_parser("backup")
    backup.add_argument("--output", type=Path, default=DEFAULT_BACKUP_DIR)
    backup.add_argument("--journal", type=Path, default=DEFAULT_JOURNAL)
    backup.add_argument("--auth", type=Path, default=DEFAULT_AUTH)
    backup.add_argument("--live", type=Path, default=DEFAULT_LIVE)
    # Opt-in by default: the unit passes it explicitly so the path is visible in
    # `systemctl cat`, and so a moved data directory is a one-line change.
    backup.add_argument("--paper", type=Path, default=None,
                        help=f"paper state JSON to archive (default: env NBX_PAPER_STATE or {DEFAULT_PAPER})")
    # On by default: an unverified archive is a hypothesis, and the whole point of
    # a timer is that no operator is watching.
    backup.add_argument("--verify", dest="verify", action="store_true", default=True,
                        help="re-open the archive and check hashes + SQLite integrity (default)")
    backup.add_argument("--no-verify", dest="verify", action="store_false")
    backup.add_argument("--keep-daily", type=int, default=7)
    backup.add_argument("--keep-weekly", type=int, default=4)
    backup.add_argument("--notify", dest="notify", action="store_true", default=True,
                        help="Telegram alert on failure (needs NBX_TELEGRAM_TOKEN + CHAT_ID)")
    backup.add_argument("--no-notify", dest="notify", action="store_false")
    backup.add_argument("--notify-success", action="store_true", default=False,
                        help="also send one line when the backup succeeds (noisy; opt-in)")
    backup.add_argument("--json", action="store_true", help="machine-readable result on stdout")
    verify_cmd = sub.add_parser("verify", help="check an archive without touching live data")
    verify_cmd.add_argument("archive", type=Path)
    status_cmd = sub.add_parser("status", help="print the last run's outcome")
    status_cmd.add_argument("--output", type=Path, default=DEFAULT_BACKUP_DIR)
    prune_cmd = sub.add_parser("prune", help="apply the retention policy only")
    prune_cmd.add_argument("--output", type=Path, default=DEFAULT_BACKUP_DIR)
    prune_cmd.add_argument("--keep-daily", type=int, default=7)
    prune_cmd.add_argument("--keep-weekly", type=int, default=4)
    restore = sub.add_parser("restore")
    restore.add_argument("archive", type=Path)
    restore.add_argument("--journal", type=Path, required=True)
    restore.add_argument("--auth", type=Path, required=True)
    restore.add_argument("--live", type=Path, required=True)
    restore.add_argument("--paper", type=Path, default=None,
                         help="where to put paper_state.json from a v3 archive")
    restore.add_argument("--force", action="store_true")
    restore.add_argument("--offline", action="store_true",
                         help="attest that the service and ALL database writers are stopped")
    args = parser.parse_args(argv)

    if args.command == "backup":
        return _daily_backup(args)
    if args.command == "verify":
        try:
            print(json.dumps(verify_archive(args.archive), ensure_ascii=False, default=str))
        except Exception as exc:
            print(f"verify failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "status":
        payload = read_status(args.output)
        if payload is None:
            print(f"no run recorded in {args.output / STATUS_NAME}", file=sys.stderr)
            return 1
        print(json.dumps(payload, ensure_ascii=False, default=str))
        return 0 if payload.get("ok") else 1
    if args.command == "prune":
        print(json.dumps(prune(args.output, keep_daily=args.keep_daily,
                               keep_weekly=args.keep_weekly), ensure_ascii=False, default=str))
        return 0
    restore_backup(args.archive, args.journal, args.auth, args.live, args.paper,
                   force=args.force, offline=args.offline)
    print("restore complete; restart nobitrader before accepting traffic")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
