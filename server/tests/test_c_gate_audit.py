"""The `C_gate` audit has to be able to say no.

ADR-0050 added a regime gate; ADR-0051 recorded a `C_gate` shadow arm next to
the live verdict. The arm existed, the averages were printed, and nobody could
answer the one question that mattered: *did the gate remove the rows it says it
removes?* Section 5 of the diagnostic cannot answer it, because a blocked row
produces no `A_live` row to compare against — the gate's whole effect is what
it deleted.

The blocker: `shadow_arms` knew only about `risk-off`, so in an `fx-shock`
regime the arm recorded "nothing blocks" while the live path was blocking. On a
`neutral` day that defect is invisible, which is why the claim stayed unproven.
The audit compares the recorded regime against the engine's own
`BLOCKING_STATES` instead, so it can be measured on any day's data.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "journal_diagnostic_gate", ROOT / "scripts" / "journal_diagnostic.py")
assert _spec is not None and _spec.loader is not None
jd = importlib.util.module_from_spec(_spec)
sys.modules["journal_diagnostic_gate"] = jd
_spec.loader.exec_module(jd)


def _db(tmp_path: Path) -> Path:
    """A journal with one LONG per row: (symbol, regime, c_gate_direction)."""
    import journal

    path = tmp_path / "journal.db"
    conn = sqlite3.connect(path)
    conn.executescript(journal.SCHEMA)
    have = {r[1] for r in conn.execute("PRAGMA table_info(signal_log)")}
    for col in ("voided_at", "void_reason"):  # added by _migrate, not by SCHEMA
        if col not in have:
            conn.execute(f"ALTER TABLE signal_log ADD COLUMN {col} TEXT")
    conn.commit()
    conn.close()
    return path


def _insert(path: Path, rows: list[tuple[str, str, str]]) -> None:
    conn = sqlite3.connect(path)
    base = int(time.time()) - len(rows) * 3600
    for i, (symbol, regime, c_gate) in enumerate(rows):
        feats = {"market_regime": regime, "shadow_arms": {
            "A_live": {"direction": "LONG"},
            "C_gate": {"direction": c_gate, "composite": 70.0},
        }}
        conn.execute(
            """INSERT INTO signal_log(ts,symbol,timeframe,direction,ta_score,fa_score,
                   liquidity_score,composite,rank_in_cycle,regime,entry,stop,tp1,tp2,atr,
                   features,source,origin,config_hash,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (base + i * 3600, symbol, "15m", "LONG", 70, 55, 50, 70.0, i, regime,
             100.0, 95.0, 106.0, 110.0, 1.0, json.dumps(feats), "scan", "live",
             "h-test", base + i * 3600),
        )
    conn.commit()
    conn.close()


def _section(capsys, path: Path) -> str:
    argv = sys.argv
    sys.argv = ["journal_diagnostic.py", str(path)]
    try:
        jd.main()
    finally:
        sys.argv = argv
    out = capsys.readouterr().out
    body = out.split("3c) C_gate audit", 1)[1].split("\n4)", 1)[0]
    return body.replace("\n", " ")


def test_a_leak_in_a_blocking_state_is_reported_as_broken(tmp_path, capsys):
    """The pre-fix engine: `fx-shock` LONGs passed the gate. Must be flagged."""
    path = _db(tmp_path)
    _insert(path, [
        ("BTCUSDT", "risk-off", "NEUTRAL"),
        ("ETHUSDT", "fx-shock", "LONG"),   # the defect
        ("SOLUSDT", "fx-shock", "LONG"),   # the defect
        ("ADAUSDT", "neutral", "LONG"),
    ])
    body = _section(capsys, path)
    assert "C_gate said LONG inside a blocking state       2" in body
    assert "verdict: BROKEN" in body or "verdict: LEAKING" in body
    assert "fx-shock" in body and "risk-off" in body


def test_a_gate_that_holds_is_not_reported_as_broken(tmp_path, capsys):
    path = _db(tmp_path)
    _insert(path, [
        ("BTCUSDT", "risk-off", "NEUTRAL"),
        ("ETHUSDT", "fx-shock", "NEUTRAL"),
        ("ADAUSDT", "neutral", "LONG"),
        ("DOTUSDT", "risk-on", "LONG"),
    ])
    body = _section(capsys, path)
    assert "C_gate said LONG inside a blocking state       0" in body
    assert "verdict: CONSISTENT" in body


def test_an_all_neutral_window_says_no_evidence_instead_of_passing(tmp_path, capsys):
    """The failure mode of the old claim: a quiet day was read as a working gate."""
    path = _db(tmp_path)
    _insert(path, [
        ("BTCUSDT", "neutral", "LONG"),
        ("ETHUSDT", "neutral", "LONG"),
        ("ADAUSDT", "risk-on", "LONG"),
    ])
    body = _section(capsys, path)
    assert "rows a blocking state should have removed       0" in body
    assert "verdict: NO EVIDENCE" in body
    assert "Not the" not in body  # one sentence, not two fragments
    assert "not the same as 'it works'" in body.lower() or "Not the same as" in body


def test_a_second_filter_in_a_passing_state_is_named(tmp_path, capsys):
    """A refusal outside a blocking state is not the regime gate; say so."""
    path = _db(tmp_path)
    _insert(path, [
        ("BTCUSDT", "risk-off", "NEUTRAL"),
        ("ADAUSDT", "neutral", "NEUTRAL"),   # refused in a passing regime
        ("DOTUSDT", "risk-on", "LONG"),
    ])
    body = _section(capsys, path)
    assert "C_gate refused a row in a passing state        1" in body
    assert "verdict: GATE HOLDS, SECOND FILTER ACTIVE" in body


def test_rows_without_an_arm_are_not_measured(tmp_path, capsys):
    """Pre-ADR-0051 rows carry no verdict; the audit must not invent one."""
    import journal

    path = _db(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        """INSERT INTO signal_log(ts,symbol,timeframe,direction,regime,entry,stop,
               tp1,tp2,atr,features,created_at,origin)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (int(time.time()) - 3600, "BTCUSDT", "15m", "LONG", "risk-off",
         100.0, 95.0, 106.0, 110.0, 1.0, json.dumps({"market_regime": "risk-off"}),
         int(time.time()), "live"),
    )
    conn.commit()
    conn.close()
    assert journal.SCHEMA  # the schema imported is the one the fixture used
    body = _section(capsys, path)
    assert "verdict: NOT MEASURABLE" in body
    assert "predate ADR-0051" in body


def test_market_regime_takes_precedence_over_ta_regime(tmp_path, capsys):
    path = _db(tmp_path)
    _insert(path, [("BTCUSDT", "risk-off", "NEUTRAL"), ("ETHUSDT", "neutral", "LONG")])
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE signal_log SET regime='passing'")
    body = _section(capsys, path)
    assert "regime risk-off" in body and "regime neutral" in body
    assert "rows a blocking state should have removed       1" in body
    assert "verdict: CONSISTENT" in body


def test_missing_blocking_verdict_is_not_reported_as_success(tmp_path, capsys):
    path = _db(tmp_path)
    _insert(path, [("BTCUSDT", "risk-off", "NEUTRAL"), ("ETHUSDT", "risk-off", "NEUTRAL")])
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE signal_log SET features=json_remove(features, '$.shadow_arms.C_gate') WHERE symbol='ETHUSDT'")
    body = _section(capsys, path)
    assert "verdict: INCOMPLETE" in body
    assert "verdict: CONSISTENT" not in body


def test_unknown_ta_regime_does_not_prove_no_blocking_state(tmp_path, capsys):
    path = _db(tmp_path)
    _insert(path, [("BTCUSDT", "risk-off", "NEUTRAL"), ("ETHUSDT", "neutral", "LONG")])
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE signal_log SET regime='passing', features=json_remove(features, '$.market_regime') WHERE symbol='BTCUSDT'")
    body = _section(capsys, path)
    assert "verdict: INCOMPLETE" in body
    assert "verdict: NO EVIDENCE" not in body


def test_arm_net_uses_same_outcome_source_and_counts_missing(tmp_path, capsys, monkeypatch):
    path = _db(tmp_path)
    _insert(path, [("BTCUSDT", "neutral", "LONG"), ("ETHUSDT", "neutral", "LONG")])
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE signal_outcomes ADD COLUMN r_net REAL")
        ids = [r[0] for r in conn.execute("SELECT id FROM signal_log ORDER BY id")]
        # Live k is unknown; it must never replace or borrow from a shadow outcome.
        conn.execute("INSERT INTO signal_outcomes(signal_id,horizon_key,r_multiple,hit_sl,r_net) VALUES(?, 'H1', 1.0, 0, NULL)", (ids[0],))
        conn.execute("INSERT INTO signal_shadow_outcomes(signal_id,horizon_key,risk_k,r_multiple,hit_sl,r_net) VALUES(?, 'H1', 2, 4.0, 0, 3.0)", (ids[0],))
        conn.execute("INSERT INTO signal_shadow_outcomes(signal_id,horizon_key,risk_k,r_multiple,hit_sl,r_net) VALUES(?, 'H1', 2, 2.0, 0, 1.5)", (ids[1],))
        conn.execute("INSERT INTO signal_shadow_outcomes(signal_id,horizon_key,risk_k,r_multiple,hit_sl,r_net) VALUES(?, 'H1', 3, 3.0, 0, 2.5)", (ids[1],))
    monkeypatch.setattr(sys, "argv", ["journal_diagnostic.py", str(path)])
    jd.main()
    out = capsys.readouterr().out
    section = out.split("5) Shadow arms", 1)[1]
    for name in ("A_live", "C_gate"):
        lines = [line for line in section.splitlines() if line.strip().startswith(name)]
        k2 = next(line for line in lines if " k2 " in line)
        k3 = next(line for line in lines if " k3 " in line)
        live = next(line for line in lines if " live-k-unknown " in line)
        assert "gross=+3.000 (n=2)" in k2 and "net=+2.250 (n=2)" in k2
        assert "gross=+3.000 (n=1)" in k3 and "net=+2.500 (n=1)" in k3
        assert "gross=+1.000 (n=1)" in live and "net=— (n=0)" in live


def test_arm_net_legacy_missing_columns_is_unavailable(tmp_path, capsys, monkeypatch):
    path = _db(tmp_path)
    _insert(path, [("BTCUSDT", "neutral", "LONG")])
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE signal_shadow_outcomes DROP COLUMN r_net")
        sid = conn.execute("SELECT id FROM signal_log").fetchone()[0]
        conn.execute("INSERT INTO signal_shadow_outcomes(signal_id,horizon_key,risk_k,r_multiple,hit_sl) VALUES(?, 'H1', 2, 1.0, 0)", (sid,))
    monkeypatch.setattr(sys, "argv", ["journal_diagnostic.py", str(path)])
    jd.main()
    section = capsys.readouterr().out.split("5) Shadow arms", 1)[1]
    assert "— (n=0)" in section


def test_price_contract_seams_and_legacy_irt_excluded(tmp_path, capsys, monkeypatch):
    """No return spans mismatched labels; unknown IRT scale is never qualified."""
    path = _db(tmp_path)
    _insert(path, [(f"COIN{i}USDT", "neutral", "LONG") for i in range(10)])
    examples = [
        # symbol, time offset, entry, contract
        ("BTCUSDT", 0, 1000, None), ("BTCUSDT", 3600, 100, "usdt-v1"),
        ("ETHUSDT", 0, 100, "usdt-v1"), ("ETHUSDT", 3600, 102, "usdt-v1"),
        ("XIRT", 0, 1000, None), ("XIRT", 3600, 100, "irt-toman-v2"),
        ("YIRT", 0, 100, "irt-toman-v2"), ("YIRT", 3600, 101, "irt-toman-v2"),
        ("SOLUSDT", 0, 100, None), ("SOLUSDT", 3600, 103, None),
    ]
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE signal_log ADD COLUMN price_contract TEXT")
        ids = [x[0] for x in conn.execute("SELECT id FROM signal_log ORDER BY id")]
        for sid, (symbol, offset, entry, contract) in zip(ids, examples, strict=True):
            conn.execute("UPDATE signal_log SET symbol=?, ts=?, entry=?, price_contract=? WHERE id=?",
                         (symbol, 1800000000 + offset, entry, contract, sid))
    monkeypatch.setattr(sys, "argv", ["journal_diagnostic.py", str(path)])
    jd.main()
    out = capsys.readouterr().out
    assert "excluded from forward-return anchors: 1 IRT rows" in out
    assert "null=4" in out and '"irt-toman-v2"=3' in out and '"usdt-v1"=3' in out
    section1 = out.split("1) forward return", 1)[1].split("2) Spearman", 1)[0]
    one_hour = next(line for line in section1.splitlines() if line.startswith("1h"))
    assert "+2.000% (n=3)" in one_hour
    assert "-90.000%" not in out


def test_pre_migration_db_has_no_qualified_irt_anchors(tmp_path, capsys, monkeypatch):
    path = _db(tmp_path)  # SCHEMA alone is pre-price_contract migration
    _insert(path, [("XIRT", "neutral", "LONG"), ("XIRT", "neutral", "LONG")])
    monkeypatch.setattr(sys, "argv", ["journal_diagnostic.py", str(path)])
    jd.main()
    out = capsys.readouterr().out
    assert "excluded from forward-return anchors: 2 IRT rows" in out
    section1 = out.split("1) forward return", 1)[1].split("2) Spearman", 1)[0]
    assert "(n=" not in section1


def test_irt_unknown_outcomes_and_shadow_arms_excluded_but_gate_audit_kept(tmp_path, capsys, monkeypatch):
    path = _db(tmp_path)
    _insert(path, [("XIRT", "risk-off", "NEUTRAL"), ("YIRT", "neutral", "LONG")])
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE signal_log ADD COLUMN price_contract TEXT")
        conn.execute("UPDATE signal_log SET price_contract='irt-toman-v2' WHERE symbol='YIRT'")
        for sid, symbol in conn.execute("SELECT id,symbol FROM signal_log").fetchall():
            value = 10 if symbol == "XIRT" else 1
            conn.execute("INSERT INTO signal_outcomes(signal_id,horizon_key,r_multiple,hit_sl) VALUES(?, 'H1', ?, 0)", (sid, value))
            conn.execute("INSERT INTO signal_shadow_outcomes(signal_id,horizon_key,risk_k,r_multiple,hit_sl,r_net) VALUES(?, 'H1', 3, ?, 0, ?)", (sid, value, value-.2))
    monkeypatch.setattr(sys, "argv", ["journal_diagnostic.py", str(path)])
    jd.main()
    out = capsys.readouterr().out
    section3 = out.split("3) outcomes", 1)[1].split("3b)", 1)[0]
    assert "excluded 1 outcome records" in section3 and "gross=+1.000" in section3
    section3c = out.split("3c) C_gate", 1)[1].split("4)", 1)[0]
    assert "regime risk-off" in section3c and "blocking state should have removed       1" in section3c
    section5 = out.split("5) Shadow arms", 1)[1]
    assert "ineligible IRT=1" in section5
    assert "+10.000" not in section5 and "+9.800" not in section5
    assert "+0.800 (n=1)" in section5


def test_gate_excludes_voided_backfill_and_unknown_even_with_market_label(tmp_path, capsys):
    path = _db(tmp_path)
    _insert(path, [("AUSDT", "risk-off", "NEUTRAL"), ("BUSDT", "risk-off", "LONG"),
                   ("CUSDT", "risk-off", "LONG"), ("DUSDT", "risk-off", "LONG"),
                   ("EUSDT", "neutral", "LONG")])
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE signal_log SET voided_at=1 WHERE symbol='BUSDT'")
        conn.execute("UPDATE signal_log SET origin='backfill' WHERE symbol='CUSDT'")
        conn.execute("UPDATE signal_log SET origin=NULL WHERE symbol='DUSDT'")
        # A missing market regime must remain unknown even when TA text matches a valid market state.
        conn.execute("UPDATE signal_log SET regime='risk-off', features=json_remove(features,'$.market_regime') WHERE symbol='EUSDT'")
    body = _section(capsys, path)
    assert "voided=1" in body and "non-live/unknown-origin=2" in body
    assert "backfill" in body and "<NULL>" in body
    assert "regime not-recorded" in body and "verdict: INCOMPLETE" in body
    assert "C_gate said LONG inside a blocking state       0" in body
    assert "TA regime (display only" in body


def test_arm_excludes_voided_and_nonlive_rows(tmp_path, capsys, monkeypatch):
    path = _db(tmp_path)
    _insert(path, [(s, "neutral", "LONG") for s in ("AUSDT", "BUSDT", "CUSDT", "DUSDT")])
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE signal_log SET voided_at=1 WHERE symbol='BUSDT'")
        conn.execute("UPDATE signal_log SET origin='backfill' WHERE symbol='CUSDT'")
        conn.execute("UPDATE signal_log SET origin=NULL WHERE symbol='DUSDT'")
        for sid, sym in conn.execute("SELECT id,symbol FROM signal_log").fetchall():
            value = 1 if sym == 'AUSDT' else 99
            conn.execute("INSERT INTO signal_shadow_outcomes(signal_id,horizon_key,risk_k,r_multiple,r_net) VALUES(?, 'H1',2,?,?)", (sid,value,value))
    monkeypatch.setattr(sys, "argv", ["journal_diagnostic.py", str(path)])
    jd.main()
    section = capsys.readouterr().out.split("5) Shadow arms", 1)[1]
    assert "voided=1" in section and "non-live/unknown-origin=2" in section
    assert "gross=+1.000 (n=1)" in section and "+99.000" not in section


def test_paired_means_and_counts():
    stats = jd.r_summary([(1., .8, 0), (3., None, None), (2., .4, 1), (None, None, None)])
    assert stats["gross_n"] == 3 and stats["gross"] == 2
    assert stats["net_n"] == 2 and stats["net"] == pytest.approx(.6)
    assert stats["paired_n"] == 2 and stats["paired_gross"] == 1.5
    assert stats["paired_net"] == pytest.approx(.6) and stats["stop_n"] == 2
    assert "paired gross=+1.500 net=+0.600 (n=2)" in jd.fmt_r_summary(stats)


def test_actual_report_same_row_paired_means_all_sources(tmp_path, capsys, monkeypatch):
    path = _db(tmp_path)
    _insert(path, [(f"C{i}USDT", "neutral", "LONG") for i in range(4)])
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE signal_outcomes ADD COLUMN r_net REAL")
        ids = [r[0] for r in conn.execute("SELECT id FROM signal_log ORDER BY id")]
        for sid, gross, net in zip(ids, (1., 3., 2., None), (.8, None, .4, None), strict=True):
            conn.execute("INSERT INTO signal_outcomes(signal_id,horizon_key,r_multiple,r_net) VALUES(?, 'H1',?,?)", (sid,gross,net))
            conn.execute("INSERT INTO signal_shadow_outcomes(signal_id,horizon_key,risk_k,r_multiple,r_net) VALUES(?, 'H1', 2, ?, ?)", (sid,gross,net))
    monkeypatch.setattr(sys, "argv", ["journal_diagnostic.py", str(path)])
    jd.main()
    text = capsys.readouterr().out
    outcome = text.split("3) outcomes", 1)[1].split("3b)", 1)[0]
    arms = text.split("5) Shadow arms", 1)[1]
    assert "gross=+2.000 (n=3) net=+0.600 (n=2) paired gross=+1.500 net=+0.600 (n=2)" in outcome
    k2 = next(line for line in arms.splitlines() if line.strip().startswith("A_live") and " k2 " in line)
    assert "gross=+2.000 (n=3) net=+0.600 (n=2) paired gross=+1.500 net=+0.600 (n=2)" in k2


def test_gate_does_not_filter_by_price_or_price_contract(tmp_path, capsys):
    path = _db(tmp_path)
    _insert(path, [("XIRT", "risk-off", "LONG")])
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE signal_log SET entry=0 WHERE symbol='XIRT'")
    body = _section(capsys, path)
    assert "rows a blocking state should have removed       1" in body
    assert "verdict: BROKEN" in body


def test_arm_k_unavailable_without_shadow_table(tmp_path, capsys, monkeypatch):
    path = _db(tmp_path)
    _insert(path, [("BTCUSDT", "neutral", "LONG")])
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE signal_shadow_outcomes")
        sid = conn.execute("SELECT id FROM signal_log").fetchone()[0]
        conn.execute("INSERT INTO signal_outcomes(signal_id,horizon_key,r_multiple) VALUES(?, 'H1', 5)", (sid,))
    monkeypatch.setattr(sys, "argv", ["journal_diagnostic.py", str(path)])
    jd.main()
    section = capsys.readouterr().out.split("5) Shadow arms", 1)[1]
    lines = [line for line in section.splitlines() if line.strip().startswith("A_live")]
    assert "gross=— (n=0)" in next(line for line in lines if " k2 " in line)
    assert "gross=+5.000 (n=1)" in next(line for line in lines if " live-k-unknown " in line)
