# mypy: check_untyped_defs = False
"""The unattended digest says what happened, and says it without inventing counts.

The whole reason `scripts/nobi_digest.py` exists is that nobody is watching the
dashboard. So the two ways it could betray that purpose are pinned here:

* it must read a live database **without** being able to write it;
* a 3.3.1 aggregate refusal row (one row, `global: true`, `count: N`) must be
  counted as N attempts — not as 1 (which understates the outage) and not as one
  row per symbol (which invents events that were never written).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import pytest
from scripts import nobi_digest as tool

NOW = 1_798_300_000.0          # a fixed clock: the digest is read as numbers, not as "now"


def _ts(value: float) -> str:
    return datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%dT%H:%MZ")


@pytest.fixture()
def journal(tmp_path):
    """A journal shaped like the real one, with only the tables the digest reads."""
    path = tmp_path / "journal.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE scan_cycles (id TEXT PRIMARY KEY, timeframe TEXT, origin TEXT, status TEXT,
          started_at INTEGER, completed_at INTEGER, engine_version TEXT, config_hash TEXT,
          universe_count INTEGER, scored_count INTEGER, emitted_count INTEGER,
          error_count INTEGER DEFAULT 0, source_summary TEXT, error_summary TEXT);
        CREATE TABLE scan_candidates (id INTEGER PRIMARY KEY AUTOINCREMENT, scan_cycle_id TEXT,
          symbol TEXT, timeframe TEXT, state TEXT, rank_in_cycle INTEGER, composite REAL,
          signal_id INTEGER, gate_code TEXT, gate_passed INTEGER, created_at INTEGER);
        CREATE TABLE gate_verdict_reasons (candidate_id INTEGER, reason_code TEXT,
          reason_group TEXT, ordinal INTEGER, evidence TEXT, PRIMARY KEY(candidate_id, reason_code));
        CREATE TABLE audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, action TEXT,
          actor TEXT, result TEXT, detail TEXT, client TEXT);
        CREATE TABLE signal_log (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, symbol TEXT,
          timeframe TEXT, direction TEXT, ta_score REAL, fa_score REAL, liquidity_score REAL,
          composite REAL, rank_in_cycle INTEGER, regime TEXT, entry REAL, stop REAL, tp1 REAL,
          tp2 REAL, atr REAL, features TEXT, source TEXT, origin TEXT, config_hash TEXT,
          created_at INTEGER);
        CREATE TABLE signal_outcomes (signal_id INTEGER, horizon_key TEXT, resolved_at INTEGER,
          exit_ts INTEGER, exit_price REAL, mfe_pct REAL, mae_pct REAL, hit_tp1 INTEGER,
          hit_sl INTEGER, timeout INTEGER, r_multiple REAL, return_pct REAL, bars_used INTEGER,
          ambiguous INTEGER DEFAULT 0, hit_tp2 INTEGER DEFAULT 0, exit_reason TEXT,
          dataset_hash TEXT, dataset_rows INTEGER, dataset_start INTEGER, dataset_end INTEGER,
          PRIMARY KEY (signal_id, horizon_key));
        """
    )
    conn.execute(
        "INSERT INTO scan_cycles (id,timeframe,origin,status,started_at,completed_at,engine_version,"
        "config_hash,universe_count,scored_count,emitted_count) VALUES"
        " ('c1','15m','scan-loop','completed',?,?, '1.8.0','h',39,39,4)",
        (int(NOW) - 120, int(NOW) - 111),
    )
    for i in range(4):
        conn.execute(
            "INSERT INTO scan_candidates (scan_cycle_id,symbol,timeframe,state,rank_in_cycle,"
            "composite,gate_code,gate_passed,created_at) VALUES ('c1',?,'15m',?,?,?,?,?,?)",
            (f"SYM{i}", "gate-passed" if i < 2 else "gate-blocked", i + 1, 70 - i,
             "ok" if i < 2 else "spread", int(i < 2), int(NOW) - 120),
        )
    conn.execute(
        "INSERT INTO gate_verdict_reasons VALUES (3,'spread','market',0,'{}'), (4,'spread','market',0,'{}'),"
        " (4,'score-low','signal-quality',1,'{}')"
    )
    conn.executemany(
        "INSERT INTO audit_log (ts,action,actor,result,detail) VALUES (?,?,?,?,?)",
        [
            # A 3.3.1 aggregate row: ONE row standing for FOUR refusals.
            (int(NOW) - 200, "paper.order.auto-approve", "auto-approve", "blocked",
             json.dumps({"tf": "15m", "reason": "scan-too-old", "global": True, "count": 4,
                         "symbols": ["SYM0", "SYM1", "SYM2", "SYM3"]})),
            # Two per-symbol rows, the pre-3.3.1 shape.
            (int(NOW) - 190, "paper.order.auto-approve", "auto-approve", "blocked",
             json.dumps({"symbol": "SYM0", "tf": "15m", "reason": "queue-signal-expired"})),
            (int(NOW) - 180, "paper.order.auto-approve", "auto-approve", "blocked",
             json.dumps({"symbol": "SYM1", "tf": "15m", "reason": "queue-signal-expired"})),
            (int(NOW) - 170, "paper.order.auto-approve", "auto-approve", "ok",
             json.dumps({"symbol": "SYM2", "tf": "15m"})),
        ],
    )
    conn.executemany(
        "INSERT INTO signal_log (ts,symbol,timeframe,direction,ta_score,composite,entry,stop,tp1,tp2,atr)"
        " VALUES (?,?,'15m','LONG',70,70,100,97,104,108,1.0)",
        [(int(NOW) - 3600, "SYM0"), (int(NOW) - 3600, "SYM1")],
    )
    conn.executemany(
        "INSERT INTO signal_outcomes (signal_id,horizon_key,resolved_at,r_multiple,hit_sl,hit_tp1)"
        " VALUES (?,?,?,?,?,?)",
        [(1, "H2", int(NOW) - 600, 2.0, 0, 1), (2, "H2", int(NOW) - 600, -1.0, 1, 0)],
    )
    conn.commit()
    conn.close()
    state = tmp_path / "paper_state.json"
    state.write_text(json.dumps({
        "equity": 80_000.0, "start_equity": 100_000.0, "peak_equity": 100_000.0,
        "halted": True, "halt_reasons": ["consecutive-stop-halt"], "ts": _ts(NOW - 60),
        "positions": {"a": {"state": "OPEN"}, "b": {"state": "CLOSED"}},
    }), encoding="utf-8")
    return path, state


def _args(db, state, **kw):
    args = type("A", (), {})()
    args.db, args.paper_state = db, state
    args.hours, args.top = 24.0, 8
    args.expect_scan_s, args.lang = 900.0, "en"
    for k, v in kw.items():
        setattr(args, k, v)
    return args


def test_an_aggregate_refusal_counts_as_the_attempts_it_represents(journal):
    db, state = journal
    digest = tool.build_digest(_args(db, state), now=NOW)
    ex = digest["exec"]
    assert ex["blocked"] == 3                     # three audit rows
    assert ex["blocked_attempts"] == 6            # 4 (aggregate) + 1 + 1
    assert ex["placed"] == 1
    reasons = {r["reason"]: r["n"] for r in ex["reasons"]}
    assert reasons["scan-too-old [global]"] == 4
    assert reasons["queue-signal-expired"] == 2


def test_only_ok_rows_count_as_placed(journal):
    db, state = journal
    digest = tool.build_digest(_args(db, state), now=NOW)
    assert digest["exec"]["placed"] == 1
    assert digest["exec"]["last_ok_at"] == int(NOW) - 170


def test_the_population_behind_the_filter_is_reported(journal):
    db, state = journal
    digest = tool.build_digest(_args(db, state), now=NOW)
    assert digest["filter"]["total"] == 4
    assert digest["filter"]["states"] == {"gate-passed": 2, "gate-blocked": 2}
    codes = {r["code"]: r["n"] for r in digest["filter"]["reasons"]}
    assert codes["spread"] == 2 and codes["score-low"] == 1


def test_outcomes_are_read_without_any_order(journal):
    db, state = journal
    digest = tool.build_digest(_args(db, state), now=NOW)
    h2 = digest["quality"]["horizons"]["H2"]
    assert h2["resolved"] == 2
    assert h2["mean_r"] == pytest.approx(0.5)
    assert h2["stop_pct"] == pytest.approx(50.0)
    assert h2["hit_pct"] == pytest.approx(50.0)


def test_a_paused_account_is_at_the_top_of_the_alerts(journal):
    db, state = journal
    digest = tool.build_digest(_args(db, state), now=NOW)
    assert any("PAUSED" in a and "consecutive-stop-halt" in a for a in digest["alerts"])
    assert digest["risk"]["drawdown_pct"] == pytest.approx(-20.0)
    assert digest["risk"]["open_positions"] == 1


def test_the_stale_ceiling_alert_uses_the_same_unit_as_its_denominator(journal):
    """4 of 6 represented attempts were `scan-too-old` — 67 %, not 400 %."""
    db, state = journal
    digest = tool.build_digest(_args(db, state), now=NOW)
    stale = [a for a in digest["alerts"] if "scan-too-old" in a]
    assert stale and "67%" in stale[0]


def test_a_missing_journal_is_a_finding_not_a_crash(tmp_path):
    digest = tool.build_digest(_args(tmp_path / "nope.db", tmp_path / "none.json"), now=NOW)
    assert digest["db"]["exists"] is False
    assert digest["alerts"] and "journal not found" in digest["alerts"][0]


def test_the_database_is_opened_read_only(journal):
    db, _state = journal
    conn = tool.connect_ro(db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO audit_log (ts,action) VALUES (0,'tamper')")
    finally:
        conn.close()


def test_the_telegram_body_keeps_the_alerts_when_it_is_truncated(journal):
    db, state = journal
    digest = tool.build_digest(_args(db, state), now=NOW)
    body = tool.telegram_text(digest, "fa", limit=300)
    assert len(body) <= 600                        # trimmed, not the whole page
    assert "هشدارها" in body                       # ... and the alerts survived
    assert "متوقف" in body


def test_persian_labels_do_not_translate_the_reason_codes(journal):
    db, state = journal
    digest = tool.build_digest(_args(db, state, lang="fa"), now=NOW)
    page = tool.render(digest, "fa")
    assert "scan-too-old" in page                   # a code stays a code
    assert "مسیر اجرا" in page


# ------------------------------ the delivery ------------------------------- #
def test_the_env_file_borrows_only_the_two_telegram_keys(tmp_path):
    """The digest must never drag the application's secrets around: it reads the
    two keys the backend already uses and nothing else."""
    env = tmp_path / "nobi.env"
    env.write_text(
        'NBX_API_TOKEN="should-not-be-read"\n'
        "NBX_TELEGRAM_TOKEN=123:abc\n"
        "NBX_TELEGRAM_CHAT_ID=-100200\n"
        "NBX_NOBITEX_API_SECRET=should-not-be-read\n",
        encoding="utf-8",
    )
    found = tool.read_env_file(str(env))
    assert found == {"NBX_TELEGRAM_TOKEN": "123:abc", "NBX_TELEGRAM_CHAT_ID": "-100200"}


def test_without_credentials_nothing_is_sent_and_nothing_is_raised(monkeypatch):
    def forbidden(*_a, **_k):
        raise AssertionError("network reached without credentials")

    monkeypatch.setattr(tool.urllib.request, "urlopen", forbidden)
    result = tool.send_telegram("hello", token="", chat_id="")
    assert result == {"sent": False, "transport": "telegram", "reason": "not-configured"}


def test_a_rejected_delivery_is_reported_not_raised(monkeypatch):
    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, _n):
            return b'{"ok":false,"description":"chat not found"}'

    monkeypatch.setattr(tool.urllib.request, "urlopen", lambda *a, **k: _Resp())
    result = tool.send_telegram("hello", token="t", chat_id="c")
    assert result["sent"] is False and result["reason"] == "telegram-rejected"


def test_a_successful_delivery_reports_sent(monkeypatch):
    seen = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, _n):
            return b'{"ok":true}'

    def fake_urlopen(url, data=None, timeout=None):
        seen["url"], seen["data"] = url, data or b""
        return _Resp()

    monkeypatch.setattr(tool.urllib.request, "urlopen", fake_urlopen)
    result = tool.send_telegram("سلام", token="secret-token", chat_id="-1")
    assert result["sent"] is True
    assert seen["url"].endswith("/sendMessage")
    assert "secret-token" in seen["url"]          # the token stays in the URL...
    assert b"chat_id=-1" in seen["data"]
