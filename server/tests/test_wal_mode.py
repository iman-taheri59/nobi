# mypy: check_untyped_defs = False
"""Every writer database runs in WAL (quick win, 2026-12-24).

Only `journal.py` set `journal_mode=WAL` before this; `auth`, `gate_ledger`
and `live_execution` still used the rollback default, so a dashboard read
queued behind a writer and a crash mid-write risked the journal file. WAL
removes the queue and the corruption window; `synchronous=NORMAL` is the same
deliberate tradeoff journal.py already documents (durable across process
crashes; a power cut can lose the last commit, never the file).

The backup path is already WAL-safe: `scripts/state_backup.py` snapshots with
SQLite's online backup API and `restore_backup` checks `-wal`/`-shm`
sidecars, so no backup change is needed here.

`price_alerts` and `signal_cycles` open through `journal.connect`, so they
inherit WAL from the same statement this file checks for the journal.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auth
import gate_ledger
import live_execution


def _mode(conn) -> str:
    return str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()


def test_journal_is_wal(tmp_path):
    import journal
    conn = journal.connect(tmp_path / "journal.db")
    try:
        assert _mode(conn) == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1, "NORMAL"
    finally:
        conn.close()


def test_auth_is_wal(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "AUTH_DB", tmp_path / "auth.db")
    conn = auth.connect()
    try:
        assert _mode(conn) == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1, "NORMAL"
    finally:
        conn.close()


def test_gate_ledger_is_wal(tmp_path):
    conn = gate_ledger.connect(tmp_path / "gates.db")
    try:
        assert _mode(conn) == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1, "NORMAL"
    finally:
        conn.close()


def test_live_execution_ledger_is_wal(tmp_path):
    ledger = live_execution.ExecutionLedger(tmp_path / "live.db")
    conn = ledger._connect()
    try:
        assert _mode(conn) == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1, "NORMAL"
    finally:
        conn.close()
