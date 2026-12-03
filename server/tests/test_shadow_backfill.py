"""`scripts/shadow_backfill.py` — the retrospective must not invent returns."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("shadow_backfill", ROOT / "scripts" / "shadow_backfill.py")
assert _spec and _spec.loader
sb = importlib.util.module_from_spec(_spec)
sys.modules["shadow_backfill"] = sb
_spec.loader.exec_module(sb)


def _db(tmp_path: Path) -> Path:
    db = tmp_path / "journal.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
    CREATE TABLE signal_log(id INTEGER PRIMARY KEY, ts INT, symbol TEXT, timeframe TEXT, direction TEXT,
      ta_score REAL, fa_score REAL, liquidity_score REAL, composite REAL, entry REAL, stop REAL, atr REAL,
      features TEXT, origin TEXT, voided_at INT, scan_cycle_id INT, price_contract TEXT);
    CREATE TABLE signal_outcomes(signal_id INT, horizon_key TEXT, mae_pct REAL, mfe_pct REAL, hit_sl INT,
      hit_tp1 INT, r_multiple REAL, return_pct REAL);
    """)
    feat = json.dumps({"veto_severe": None})
    rows: list[tuple] = []
    t0 = 1_800_000_000
    # XIRT: live NEUTRAL (TA 60) but FA/liq 100 -> D_comp composite 0.55*60+0.25*100+0.2*100 = 78 -> LONG
    rows.append((1, t0, "XIRT", "15m", "NEUTRAL", 60, 100, 100, 78.0, 100.0, 99.0, 0.5, feat, "live", None, 1, "irt-toman-v2"))
    rows.append((2, t0 + 3600, "XIRT", "15m", "NEUTRAL", 60, 100, 100, 78.0, 102.0, 99.0, 0.5, feat, "live", None, 2, "irt-toman-v2"))
    # YIRT: a rial->toman seam between the two rows must not become a -90 % return
    rows.append((3, t0, "YIRT", "15m", "LONG", 90, 50, 50, 74.5, 1000.0, 990.0, 5, feat, "live", None, 1, None))
    rows.append((4, t0 + 3600, "YIRT", "15m", "LONG", 90, 50, 50, 74.5, 100.0, 99.0, 0.5, feat, "live", None, 2, "irt-toman-v2"))
    conn.executemany("INSERT INTO signal_log VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.execute("INSERT INTO signal_outcomes VALUES (3,'H2',-0.5,1.0,1,0,-1.0,-1.0)")
    conn.commit()
    conn.close()
    return db


def test_arms_rescored_and_seam_ignored(tmp_path):
    rows = sb.load(_db(tmp_path), "15m")
    sb.attach_forward_returns(rows)
    by_id = {r["id"]: r for r in rows}
    assert by_id[1]["fwd"]["1h"] == pytest.approx(2.0)  # XIRT 100 -> 102
    assert by_id[3]["fwd"]["1h"] is None            # seam: different price contract, no return
    rep = sb.evaluate(rows)
    assert rep["arms"]["live"]["long"] == 2         # YIRT twice
    assert rep["arms"]["D_comp"]["long"] == 4       # + both XIRT rows
    assert rep["arms"]["D_comp"]["fwd"]["1h"]["n"] == 1 and rep["arms"]["D_comp"]["fwd"]["1h"]["mean_pct"] == 2.0
    assert rep["k3_bound"]["available"] is False
    assert rep["k3_bound"]["stopped_at_k2_H2"] is None
    md = sb.to_markdown(rep, "journal.db")
    assert "| D_comp | 4 |" in md


# ---- 2.5.2: day-of-week slice (Asia/Tehran; Sat–Wed vs Thu–Fri) -------------
class _Args:
    def __init__(self, **kw):
        self.weekdays_only = kw.get("weekdays_only", False)
        self.weekend_only = kw.get("weekend_only", False)
        self.days = kw.get("days")
        self.tz = kw.get("tz", "Asia/Tehran")


def test_day_filter_splits_iranian_week_without_mutating_rows():
    # 2026-11-05 is a Thursday, 2026-11-07 a Saturday (UTC). 20:30 UTC on a
    # Wednesday is already Thursday 00:00 in Tehran (+3:30) — the slice must
    # follow the venue's clock, not UTC.
    import datetime as dt
    def ts(y, m, d, hh=12, mm=0):
        return int(dt.datetime(y, m, d, hh, mm, tzinfo=dt.UTC).timestamp())
    rows = [
        {"ts": ts(2026, 11, 5), "k": "thu"},        # Thursday noon UTC -> Thu in Tehran
        {"ts": ts(2026, 11, 6), "k": "fri"},        # Friday
        {"ts": ts(2026, 11, 7), "k": "sat"},        # Saturday
        {"ts": ts(2026, 11, 4, 20, 45), "k": "wed-late"},  # Wed 20:45Z = Thu 00:15 Tehran
    ]
    frozen = json.dumps(rows)
    wk, label = sb.day_filter(rows, _Args(weekdays_only=True))
    assert [r["k"] for r in wk] == ["sat"] and "Sat–Wed" in label and "Asia/Tehran" in label
    we, _ = sb.day_filter(rows, _Args(weekend_only=True))
    assert [r["k"] for r in we] == ["thu", "fri", "wed-late"]
    custom, label = sb.day_filter(rows, _Args(days="6,7"))      # global weekend: Sat, Sun
    assert [r["k"] for r in custom] == ["sat"] and "days 6,7" in label
    utc_cut, _ = sb.day_filter(rows, _Args(weekdays_only=True, tz="UTC"))
    assert [r["k"] for r in utc_cut] == ["sat", "wed-late"], "in UTC the late-Wednesday row is still a weekday"
    none, label = sb.day_filter(rows, _Args())
    assert none is rows and label == "all days"
    assert json.dumps(rows) == frozen
    with pytest.raises(SystemExit):
        sb.day_filter(rows, _Args(days="0,8"))


def test_load_net_fee_when_present_and_legacy_when_absent(tmp_path):
    path = _db(tmp_path)
    old = sb.load(path, "15m")
    assert next(r for r in old if r["id"] == 3)["outcomes"]["H2"]["r_net"] is None
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE signal_outcomes ADD COLUMN r_net REAL")
        conn.execute("UPDATE signal_outcomes SET r_net=-1.15 WHERE signal_id=3 AND horizon_key='H2'")
    current = sb.load(path, "15m")
    assert next(r for r in current if r["id"] == 3)["outcomes"]["H2"]["r_net"] == -1.15


def test_shadow_cli_filters_unknown_irt_reports_counts_and_preserves_db(tmp_path, monkeypatch, capsys):
    path = _db(tmp_path)
    before = path.read_bytes()
    monkeypatch.setattr(sys, "argv", ["shadow_backfill.py", str(path), "--json"])
    assert sb.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["rows"] == 3
    assert report["price_contract_quality"] == {
        "selected_rows_before_price_filter": 4, "excluded_irt_rows": 1,
        "contracts_before_filter": [{"contract": "irt-toman-v2", "count": 3}, {"contract": None, "count": 1}],
    }
    assert report["arms"]["live"]["long"] == 1
    assert report["k3_bound"]["stopped_at_k2_H2"] is None
    assert path.read_bytes() == before


def test_zero_eligible_rows_is_reported_without_division_error(tmp_path, monkeypatch, capsys):
    path = _db(tmp_path)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE signal_log SET price_contract=NULL")
    monkeypatch.setattr(sys, "argv", ["shadow_backfill.py", str(path)])
    assert sb.main() == 0
    out = capsys.readouterr().out
    assert "excluded 4 IRT rows of 4" in out
    assert "| live | 0 | — |" in out


def test_price_filter_preserves_non_irt_null_separate_from_explicit_legacy():
    rows = [
        {"symbol": "BTCUSDT", "contract": None},
        {"symbol": "BTCUSDT", "contract": "legacy"},
        {"symbol": "XIRT", "contract": "legacy"},
        {"symbol": "XIRT", "contract": "irt-toman-v2"},
    ]
    eligible, stats = sb.price_evidence_filter(rows)
    assert eligible == [rows[0], rows[1], rows[3]]
    assert stats["excluded_irt_rows"] == 1
    assert eligible[0]["contract"] is None and eligible[1]["contract"] == "legacy"


def test_price_filter_when_column_absent_never_qualifies_legacy_irt(tmp_path):
    path = _db(tmp_path)
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE signal_log DROP COLUMN price_contract")
    rows = sb.load(path, "15m")
    eligible, quality = sb.price_evidence_filter(rows)
    assert not eligible
    assert quality["excluded_irt_rows"] == 4


def test_non_irt_null_and_literal_legacy_never_join_series():
    rows: list[dict] = [
        {"symbol": "BTCUSDT", "contract": None, "ts": 1800000000, "entry": 100},
        {"symbol": "BTCUSDT", "contract": "legacy", "ts": 1800003600, "entry": 101},
    ]
    sb.attach_forward_returns(rows)
    assert rows[0]["fwd"]["1h"] is None


def test_membership_precedes_contract_filter_and_unknown_is_visible():
    rows = [{"cycle": 1, "symbol": f"S{i}IRT", "contract": None if i < 5 else "irt-toman-v2",
             "direction": "LONG", "composite": 80, "score": 90, "fa_score": 50,
             "liquidity_score": 50, "veto_severe": False, "diagnostics": {},
             "fwd": {"1h": None, "4h": None, "24h": 1.0}} for i in range(40)]
    # An incomplete second cycle includes one unclassified symbol.
    rows.append({**rows[5], "cycle": 2, "symbol": "NEWUSDT", "contract": None})
    eligible, quality = sb.price_evidence_filter(rows)
    rep = sb.evaluate(eligible, membership_rows=rows)
    assert quality["excluded_irt_rows"] == 5
    assert rep["membership_quality"]["full_cycles_37_plus"] == 1
    assert rep["membership_quality"]["unclassified_signal_rows"] == 1
    assert rep["membership_quality"]["unclassified_symbols"] == 1
    assert rep["arms"]["live"]["by_group"]["core"]["24h"]["n"] == 35
    assert rep["arms"]["live"]["by_group"]["?"]["24h"]["n"] == 1
    assert "unknown |" in sb.to_markdown(rep, "fixture")
    assert "1.0 (n=1)" in sb.to_markdown(rep, "fixture")


def test_no_full_cycle_reports_unknown_even_without_returns():
    row = {"cycle": None, "symbol": "BTCUSDT", "direction": "LONG", "composite": 80,
           "score": 90, "fa_score": 50, "liquidity_score": 50, "veto_severe": False,
           "diagnostics": {}, "fwd": {"1h": None, "4h": None, "24h": None}}
    rep = sb.evaluate([row])
    assert rep["membership_quality"]["full_cycles_37_plus"] == 0
    assert rep["membership_quality"]["unclassified_signal_rows"] == 1
    assert rep["arms"]["live"]["by_group"]["?"]["24h"]["n"] == 0
    assert "unknown |" in sb.to_markdown(rep, "fixture")


def test_membership_markdown_insufficient_when_no_full_cycle():
    rep = sb.evaluate([])
    assert "INSUFFICIENT: no cycle" in sb.to_markdown(rep, "fixture")
    assert rep["membership_quality"]["unclassified_reference_symbols"] == 0
