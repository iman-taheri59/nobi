"""Net reporting uses recorded per-row fees; missing historical values stay missing."""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location("pump_phase2", ROOT / "scripts" / "pump_chase_backfill.py")
assert spec is not None and spec.loader is not None
pump = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pump)


def test_pump_net_summary_and_render():
    def row(gross, net):
        return {"fwd": {}, "outcomes": {"H1": {"hit_sl": 0, "r_multiple": gross, "r_net": net}}}
    result = pump.summarise([row(1.0, .8), row(3.0, None), row(2.0, .4), row(None, None)])["all"]
    assert result["H1_R"] == 2.0
    assert result["H1_R_net"] == .6
    assert result["H1_R_net_n"] == 2
    assert result["H1_R_n"] == 3
    assert result["H1_paired_gross"] == 1.5 and result["H1_paired_net"] == .6
    assert result["H1_paired_n"] == 2
    rep = {"rows": 4, "longs": 4, "depth_rows": 0, "base": result,
           "run_atr": {"test": result}, "back_4h_pct": {}, "pctB": {}, "depth": {},
           "depth_quantiles": {}, "rules": {"test rule": {"removed": result, "kept": result}}}
    report = pump.render(rep, "test.db", None)
    assert report.count("H1 R̄net (n)") == 6
    assert "0.6 (n=2)" in report


def test_pump_missing_net_and_missing_gross_are_not_invented():
    rows = [{"fwd": {}, "outcomes": {"H1": {"hit_sl": 0, "r_multiple": None}}}]
    result = pump.summarise(rows)["all"]
    assert result["H1_R"] is None
    assert result["H1_R_net"] is None and result["H1_R_net_n"] == 0
    assert "None (n=0)" in pump.fmt(result)


def test_pump_cli_excludes_legacy_irt_and_reports_count(tmp_path, monkeypatch, capsys):
    import json
    import sqlite3
    path = tmp_path / "pump.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
        CREATE TABLE signal_log(id INTEGER, ts INTEGER, symbol TEXT, timeframe TEXT, direction TEXT,
          ta_score REAL, fa_score REAL, liquidity_score REAL, composite REAL, entry REAL, stop REAL, atr REAL,
          features TEXT, origin TEXT, voided_at INT, scan_cycle_id INT, price_contract TEXT);
        CREATE TABLE signal_outcomes(signal_id INT, horizon_key TEXT, mae_pct REAL, mfe_pct REAL, hit_sl INT,
          hit_tp1 INT, r_multiple REAL, return_pct REAL, r_net REAL);
        CREATE TABLE gate_shadow(symbol TEXT, ts INT, depth_usd REAL, timeframe TEXT);
        """)
        feat = json.dumps({"diagnostics": {"pctB": 1.2}})
        for ident, sym, contract in [(1, "XIRT", None), (2, "YIRT", "irt-toman-v2")]:
            conn.execute("INSERT INTO signal_log VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (ident, 1800000000, sym, "15m", "LONG", 90, 50, 50, 75, 100, 95, 2, feat, "live", None, 1, contract))
            conn.execute("INSERT INTO signal_outcomes(signal_id,horizon_key,r_multiple,hit_sl,r_net) VALUES(?, 'H1', ?, 0, ?)",
                         (ident, ident, ident-.2))
    before = path.read_bytes()
    monkeypatch.setattr(sys, "argv", ["pump_chase_backfill.py", str(path)])
    assert pump.main() == 0
    out = capsys.readouterr().out
    assert "excluded 1 IRT rows of 2" in out
    assert "live LONGs **1**" in out
    assert "1.8 (n=1)" in out
    assert path.read_bytes() == before


def test_pump_cli_handles_all_excluded(tmp_path, monkeypatch, capsys):
    import sqlite3
    path = tmp_path / "pump.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
        CREATE TABLE signal_log(id INTEGER, ts INTEGER, symbol TEXT, timeframe TEXT, direction TEXT,
          ta_score REAL, fa_score REAL, liquidity_score REAL, composite REAL, entry REAL, stop REAL, atr REAL,
          features TEXT, origin TEXT, voided_at INT, scan_cycle_id INT, price_contract TEXT);
        CREATE TABLE signal_outcomes(signal_id INT, horizon_key TEXT, mae_pct REAL, mfe_pct REAL, hit_sl INT,
          hit_tp1 INT, r_multiple REAL, return_pct REAL);
        CREATE TABLE gate_shadow(symbol TEXT, ts INT, depth_usd REAL, timeframe TEXT);
        INSERT INTO signal_log VALUES(1,1800000000,'XIRT','15m','LONG',90,50,50,75,100,95,2,'{}','live',NULL,1,NULL);
        """)
    monkeypatch.setattr(sys, "argv", ["pump_chase_backfill.py", str(path)])
    assert pump.main() == 0
    out = capsys.readouterr().out
    assert "excluded 1 IRT rows of 1" in out
    assert "live LONGs **0**" in out


def test_pump_net_only_row_not_added_to_pairs():
    def row(gross, net):
        return {"fwd": {}, "outcomes": {"H1": {"hit_sl": None, "r_multiple": gross, "r_net": net}}}
    result = pump.summarise([row(1.0, .8), row(None, .2)])["all"]
    assert result["H1_R_n"] == 1 and result["H1_R_net_n"] == 2
    assert result["H1_paired_n"] == 1 and result["H1_paired_gross"] == 1.0
    assert result["H1_paired_net"] == .8 and result["H1_stop_n"] == 0
