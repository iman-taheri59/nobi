"""Regression tests for independent review of phase 2 v5 (synthetic data)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd
import pytest

import journal

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import journal_diagnostic as jd  # noqa: E402
import pump_chase_backfill as pump  # noqa: E402
import shadow_backfill as sb  # noqa: E402
from price_contract_observations import from_rows  # noqa: E402


def test_real_resolver_arm_coverage_and_missing_record(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(journal, "RISK_K", 2.0)
    monkeypatch.setattr(journal, "SHADOW_RISK_KS", (3.0,))
    path = tmp_path / "journal.db"
    conn = journal.connect(path)
    start = 1_700_000_000
    df = pd.DataFrame([{"t": pd.Timestamp(start + i * 900, unit="s"),
                        "o": 100., "h": 100.4, "l": 99.6, "c": 100., "v": 1.}
                       for i in range(400)])
    ts = start + 11 * 900
    for sym, direction in (("AAAUSDT", "LONG"), ("BBBUSDT", "NEUTRAL")):
        row = journal.make_row({"symbol": sym, "tf": "15m", "direction": direction, "score": 70,
                                "liquidity_score": 60, "composite": 70, "lastClose": 100.,
                                "risk": {"atr": .5}, "shadow_any_long": True,
                                "shadow_arms": {"B_fa_liq": {"direction": "LONG"},
                                                "D_empty": {"direction": "LONG"}}},
                               ts, origin="live", source="test")
        assert row is not None
        journal.insert_rows(conn, [row])
        journal.resolve_symbol(conn, sym, "15m", df)
    # A third eligible arm selection has no outcomes at all.
    row = journal.make_row({"symbol": "CCCUSDT", "tf": "15m", "direction": "NEUTRAL", "score": 70,
                            "liquidity_score": 60, "composite": 70, "lastClose": 100.,
                            "risk": {"atr": .5}, "shadow_any_long": True,
                            "shadow_arms": {"D_empty": {"direction": "LONG"}}},
                           ts, origin="live", source="test")
    assert row is not None
    journal.insert_rows(conn, [row])
    # D_empty is a single no-outcome arm after removing its labels from the resolved rows.
    conn.execute("UPDATE signal_log SET features=json_remove(features,'$.shadow_arms.D_empty') WHERE symbol!='CCCUSDT'")
    conn.commit()
    conn.close()
    monkeypatch.setattr(sys, "argv", ["journal_diagnostic.py", str(path)])
    assert jd.main() == 0
    text = capsys.readouterr().out.split("5) Shadow arms", 1)[1]
    assert "B_fa_liq: selected LONG=2 (live-LONG=1, shadow-only=1)" in text
    k2 = next(x for x in text.splitlines() if x.strip().startswith("B_fa_liq") and " k2 " in x)
    k3 = next(x for x in text.splitlines() if x.strip().startswith("B_fa_liq") and " k3 " in x)
    assert "records=1 missing=1" in k2 and "missing live-LONG=1 shadow-only=0" in k2
    assert "records=2 missing=0" in k3
    assert "D_empty: selected LONG=1" in text
    assert "records=0 missing=1" in next(x for x in text.splitlines() if x.strip().startswith("D_empty") and " k2 " in x)
    assert "A_live" in text and "live-k-unknown" in text


def test_seam_forward_lookback_including_filtered_irt():
    rows = [{"symbol": "XIRT", "contract": "irt-toman-v2", "ts": 1_800_000_000, "entry": 100.},
            {"symbol": "XIRT", "contract": None, "ts": 1_800_001_800, "entry": 102.},
            {"symbol": "XIRT", "contract": "irt-toman-v2", "ts": 1_800_003_600, "entry": 120.}]
    eligible, _ = sb.price_evidence_filter(rows)
    timeline = from_rows(rows)  # excluded IRT remains a seam observation
    fwd = sb.attach_forward_returns(eligible, observations=timeline)
    back = pump.attach_lookback(eligible, observations=timeline)
    assert eligible[0]["fwd"]["1h"] is None and fwd["1h"] == 1
    assert eligible[-1]["back"]["1h"] is None and back["1h"] == 1


def test_same_contract_intervals_remain_usable():
    rows: list[dict] = [{"symbol": "BTCUSDT", "contract": "v1", "ts": 1_800_000_000, "entry": 100.},
            {"symbol": "BTCUSDT", "contract": "v1", "ts": 1_800_003_600, "entry": 102.}]
    assert sb.attach_forward_returns(rows)["1h"] == 0
    assert pump.attach_lookback(rows)["1h"] == 0
    assert rows[0]["fwd"]["1h"] == pytest.approx(2.)
    assert rows[1]["back"]["1h"] == pytest.approx(2.)


def test_diagnostic_seams_and_contract_stratification(tmp_path, monkeypatch, capsys):
    path = tmp_path / "journal.db"
    conn = journal.connect(path)
    rows = [(1_800_000_000,100,None), (1_800_003_600,102,None),
            (1_800_010_000,100,"usdt-v1"), (1_800_013_600,98,"usdt-v1"),
            (1_800_020_000,100,"usdt-v1"), (1_800_021_800,105,None), (1_800_023_600,120,"usdt-v1")]
    for ts, price, contract in rows:
        conn.execute("INSERT INTO signal_log(ts,symbol,timeframe,direction,entry,features,origin,created_at,price_contract) "
                     "VALUES(?, 'BTCUSDT','15m','LONG',?,'{}','live',?,?)", (ts,price,ts,contract))
    conn.commit()
    conn.close()
    monkeypatch.setattr(sys, "argv", ["journal_diagnostic.py", str(path)])
    assert jd.main() == 0
    text = capsys.readouterr().out
    assert "EXPLORATORY MIXED-CONTRACT AGGREGATE" in text
    assert "observed seam exclusions=1" in text
    assert "Contract-specific report: null" in text and 'Contract-specific report: "usdt-v1"' in text
    null = text.split("Contract-specific report: null", 1)[1].split("Contract-specific report:", 1)[0]
    explicit = text.split('Contract-specific report: "usdt-v1"', 1)[1]
    assert "+2.000% (n=1)" in null and "-2.000% (n=1)" in explicit
    assert "+20.000%" not in text


def test_shadow_cli_paper_slip_null_r_md_and_json(tmp_path, monkeypatch, capsys):
    path = tmp_path / "journal.db"
    conn = journal.connect(path)
    conn.execute("INSERT INTO signal_log(ts,symbol,timeframe,direction,entry,features,origin,created_at) "
                 "VALUES(1800000000,'BTCUSDT','15m','LONG',100,'{}','live',1800000000)")
    conn.commit()
    conn.close()
    paper = tmp_path / "paper.json"
    paper.write_text(json.dumps({"orders": [{"kind":"close", "ts":1800000000, "extra": {
        "reason":"sl-hit", "stop_slip_pct":1., "stop_slip_r":None}}]}), encoding="utf-8")
    for as_json in (False, True):
        monkeypatch.setattr(sys, "argv", ["shadow_backfill.py", str(path), "--paper", str(paper)] + (["--json"] if as_json else []))
        assert sb.main() == 0
        out = capsys.readouterr().out
        if as_json:
            slip = json.loads(out)["stop_slip"]
            assert slip["n"] == 1 and slip["r"]["n"] == 0 and slip["r"]["mean"] is None
        else:
            assert "mean +1.000%" in out and "in R: mean — (n=0)" in out


def test_stratified_shadow_and_pump_full_report(tmp_path, monkeypatch, capsys):
    path = tmp_path / "journal.db"
    conn = journal.connect(path)
    conn.execute("CREATE TABLE gate_shadow(symbol TEXT, ts INT, depth_usd REAL, timeframe TEXT)")
    for ident, contract in enumerate((None, "usdt-v1"), 1):
        conn.execute("INSERT INTO signal_log(ts,symbol,timeframe,direction,entry,features,origin,created_at,price_contract) "
                     "VALUES(?, ?, '15m','LONG',100,'{}','live',?,?)", (1800000000, f"C{ident}USDT",1800000000,contract))
    conn.commit()
    conn.close()
    monkeypatch.setattr(sys, "argv", ["shadow_backfill.py", str(path), "--json"])
    assert sb.main() == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["mixed_contracts"] is True and len(rep["by_contract"]) == 2
    assert {x["contract"] for x in rep["by_contract"]} == {None, "usdt-v1"}
    assert all(x["report"]["arms"]["live"]["long"] == 1 for x in rep["by_contract"])
    monkeypatch.setattr(sys, "argv", ["pump_chase_backfill.py", str(path)])
    assert pump.main() == 0
    out = capsys.readouterr().out
    assert "EXPLORATORY MIXED-CONTRACT AGGREGATE" in out
    assert "Contract cohort: `null`" in out and 'Contract cohort: `"usdt-v1"`' in out


def test_shadow_and_pump_cli_observe_excluded_middle_irt(tmp_path, monkeypatch, capsys):
    path = tmp_path / "journal.db"
    conn = journal.connect(path)
    conn.execute("CREATE TABLE gate_shadow(symbol TEXT, ts INT, depth_usd REAL, timeframe TEXT)")
    for ts, entry, contract in ((1_800_000_000, 100., "irt-toman-v2"),
                                 (1_800_001_800, 102., None),
                                 (1_800_003_600, 120., "irt-toman-v2")):
        conn.execute("INSERT INTO signal_log(ts,symbol,timeframe,direction,entry,features,origin,created_at,price_contract) "
                     "VALUES(?,'XIRT','15m','LONG',?,'{}','live',?,?)", (ts,entry,ts,contract))
    conn.commit()
    conn.close()
    monkeypatch.setattr(sys, "argv", ["shadow_backfill.py", str(path), "--json"])
    assert sb.main() == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["price_contract_quality"]["excluded_irt_rows"] == 1
    assert rep["observed_seam_exclusions"]["1h"] == 1
    assert rep["arms"]["live"]["fwd"]["1h"]["n"] == 0
    monkeypatch.setattr(sys, "argv", ["pump_chase_backfill.py", str(path)])
    assert pump.main() == 0
    text = capsys.readouterr().out
    assert "'forward': {'1h': 1" in text and "'lookback': {'1h': 1" in text
    assert "20.0" not in text


def test_present_all_null_outcome_is_not_missing(tmp_path, monkeypatch, capsys):
    path = tmp_path / "journal.db"
    conn = journal.connect(path)
    conn.execute("INSERT INTO signal_log(ts,symbol,timeframe,direction,entry,features,origin,created_at) "
                 "VALUES(1800000000,'BTCUSDT','15m','LONG',100,?,'live',1800000000)",
                 (json.dumps({"shadow_arms": {"B": {"direction": "LONG"}}}),))
    sid = conn.execute("SELECT id FROM signal_log").fetchone()[0]
    conn.execute("INSERT INTO signal_shadow_outcomes(signal_id,horizon_key,risk_k) VALUES(?, 'H1', 2)", (sid,))
    conn.commit()
    conn.close()
    monkeypatch.setattr(sys, "argv", ["journal_diagnostic.py", str(path)])
    assert jd.main() == 0
    text = capsys.readouterr().out.split("5) Shadow arms", 1)[1]
    line = next(x for x in text.splitlines() if x.strip().startswith("B ") and " k2 " in x)
    assert "gross=— (n=0)" in line and "records=1 missing=0" in line
