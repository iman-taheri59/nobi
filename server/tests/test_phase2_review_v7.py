"""Regression coverage for the independent v6 review (synthetic journals)."""
from __future__ import annotations

import datetime
import json
import sys
from pathlib import Path

import pytest

import journal

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import journal_diagnostic as jd  # noqa: E402
import pump_chase_backfill as pump  # noqa: E402
import shadow_backfill as sb  # noqa: E402


def database(path):
    conn = journal.connect(path)
    conn.execute("CREATE TABLE gate_shadow(symbol TEXT, ts INT, depth_usd REAL, timeframe TEXT)")
    return conn


def add(conn, symbol, ts, price=100., contract=None, features=None, origin="live", voided=None, direction="LONG"):
    cur = conn.execute(
        "INSERT INTO signal_log(ts,symbol,timeframe,direction,entry,features,origin,created_at,price_contract,voided_at) "
        "VALUES(?,?,'15m',?,?,?,?,?,?,?)",
        (ts, symbol, direction, price, json.dumps(features or {}), origin, ts, contract, voided),
    )
    return cur.lastrowid


def run(monkeypatch, capsys, fn, path, *args):
    monkeypatch.setattr(sys, "argv", ["report", str(path), *args])
    code = fn()
    result = capsys.readouterr()
    return code, result.out, result.err


def test_all_eligible_live_rows_and_per_arm_missing_verdicts(tmp_path, monkeypatch, capsys):
    path = tmp_path / "j.db"
    conn = database(path)
    ids = [add(conn, "AUSDT", 1800000000, features={"shadow_arms": {"B": {"direction": "LONG"}}}),
           add(conn, "BUSDT", 1800000000),
           add(conn, "CUSDT", 1800000000, features={"shadow_arms": {"B": {"direction": "WHAT"}}}),
           add(conn, "DUSDT", 1800000000, direction="NEUTRAL", features={"shadow_arms": {"B": {"direction": "LONG"}}})]
    for sid in ids[:2]:
        conn.execute("INSERT INTO signal_outcomes(signal_id,horizon_key,r_multiple) VALUES(?,'H1',1)", (sid,))
    conn.commit()
    conn.close()
    code, out, err = run(monkeypatch, capsys, jd.main, path)
    assert code == 0, err
    s = out.split("5) Shadow arms", 1)[1]
    assert "eligible rows=4" in s and "with shadow_arms=3" in s and "without shadow_arms=1" in s
    assert "A_live: selected LONG=3" in s
    assert "B: verdict valid=2 missing=1 invalid=1" in s
    assert "B: selected LONG=2 (live-LONG=1, shadow-only=1)" in s
    live = next(line for line in s.splitlines() if line.strip().startswith("A_live") and "live-k-unknown" in line)
    assert "records=2 missing=1" in live


def test_no_shadow_arms_still_reports_live(tmp_path, monkeypatch, capsys):
    path = tmp_path / "j.db"
    conn = database(path)
    add(conn, "AUSDT", 1800000000)
    conn.commit()
    conn.close()
    code, out, err = run(monkeypatch, capsys, jd.main, path)
    assert code == 0, err
    s = out.split("5) Shadow arms", 1)[1]
    assert "without shadow_arms=1" in s and "A_live: selected LONG=1" in s


def test_cutoff_clock_once_and_both_contract_reports(tmp_path, monkeypatch, capsys):
    path = tmp_path / "j.db"
    conn = database(path)
    add(conn, "AUSDT", 1799996401, contract=None)
    add(conn, "BUSDT", 1799996401, contract="usdt-v1")
    conn.commit()
    conn.close()
    class Clock(datetime.datetime):
        calls = 0
        @classmethod
        def now(cls, tz=None):
            value = datetime.datetime.fromtimestamp(1800000000 + cls.calls, tz=datetime.UTC)
            cls.calls += 1
            return value
    monkeypatch.setattr(jd, "datetime", Clock)
    code, out, err = run(monkeypatch, capsys, jd.main, path, "--last-hours", "1")
    assert code == 0 and not err
    assert Clock.calls == 1
    assert "Contract-specific report: null" in out
    assert 'Contract-specific report: "usdt-v1"' in out


def test_endpoint_requires_live_nonvoid_but_seams_still_observe_rejected(tmp_path, monkeypatch, capsys):
    path = tmp_path / "j.db"
    conn = database(path)
    add(conn, "AUSDT", 1800000000, contract="v1")
    add(conn, "AUSDT", 1800003600, 110, "v1", origin="backfill", voided=123)
    add(conn, "BUSDT", 1800000000, contract="v1")
    add(conn, "BUSDT", 1800003600, 102, "v1")
    add(conn, "CUSDT", 1800000000, contract="v1")
    add(conn, "CUSDT", 1800001800, 0, "other", origin="backfill", voided=123)
    add(conn, "CUSDT", 1800003600, 120, "v1")
    conn.commit()
    conn.close()
    code, out, err = run(monkeypatch, capsys, jd.main, path)
    assert code == 0, err
    horizon = next(line for line in out.splitlines() if line.startswith("1h "))
    assert "+2.000% (n=1)" in horizon and "+10.000%" not in out and "+20.000%" not in out
    assert "observed seam exclusions=1" in out
    assert "endpoint" in out and "live" in out and "non-void" in out


def test_null_contract_quality_is_lossless(tmp_path, monkeypatch, capsys):
    path = tmp_path / "j.db"
    conn = database(path)
    add(conn, "AUSDT", 1800000000, contract=None)
    add(conn, "BUSDT", 1800000000, contract="<NULL>")
    conn.commit()
    conn.close()
    code, out, err = run(monkeypatch, capsys, sb.main, path, "--json")
    assert code == 0, err
    rep = json.loads(out)
    assert rep["price_contract_quality"]["contracts_before_filter"] == [
        {"contract": "<NULL>", "count": 1}, {"contract": None, "count": 1}]
    code, out, err = run(monkeypatch, capsys, jd.main, path)
    assert code == 0, err
    assert 'null=1' in out and '"<NULL>"=1' in out


def test_return_and_ic_denominators_in_all_markdown_contract_sections(tmp_path, monkeypatch, capsys):
    path = tmp_path / "j.db"
    conn = database(path)
    add(conn, "AUSDT", 1800000000, contract="v1", features={"diagnostics": {"pctB": .5}})
    add(conn, "AUSDT", 1800003600, 102, "v1", features={"diagnostics": {"pctB": .5}})
    add(conn, "BUSDT", 1800000000, contract="v1", features={"diagnostics": {"pctB": .5}})
    add(conn, "CUSDT", 1800000000, contract=None)
    conn.commit()
    conn.close()
    code, out, err = run(monkeypatch, capsys, sb.main, path)
    assert code == 0, err
    assert "None%" not in out
    live = [line for line in out.splitlines() if line.startswith("| live |") and line.count("|") == 12]
    assert len(live) == 3
    assert any("2.0 (n=1)" in line for line in live)
    assert all("(n=" in line and "— (n=0)" in line for line in live)
    code, out, err = run(monkeypatch, capsys, pump.main, path)
    assert code == 0, err
    base = [line for line in out.splitlines() if line.startswith("| all |")]
    assert len(base) == 3
    assert any("2.0 (n=1)" in line for line in base)
    assert all("— (n=0)" in line for line in base)
    code, out, err = run(monkeypatch, capsys, sb.main, path, "--json")
    assert code == 0, err
    assert "ic_n" in json.loads(out)["arms"]["live"]


def test_single_sqlite_snapshot_including_seam_labels(tmp_path, monkeypatch, capsys):
    import price_contract_observations as pc
    path = tmp_path / "snapshot.db"
    conn = database(path)
    conn.execute("PRAGMA journal_mode=WAL")
    add(conn, "AUSDT", 1800000000, contract="v1")
    add(conn, "AUSDT", 1800003600, 102, "v1")
    add(conn, "BUSDT", 1800000000, contract=None)
    conn.commit()
    conn.close()
    original = pc.from_connection
    calls = 0
    def add_after_selection(read_conn, tf):
        nonlocal calls
        calls += 1
        if calls == 1:
            writer = journal.connect(path)
            add(writer, "AUSDT", 1800001800, 105, "v2", origin="backfill")
            add(writer, "BUSDT", 1800003600, 103, None)
            writer.commit()
            writer.close()
        return original(read_conn, tf)
    monkeypatch.setattr(pc, "from_connection", add_after_selection)
    code, out, err = run(monkeypatch, capsys, jd.main, path)
    assert code == 0, err
    assert "signals: 3 " in out
    v1 = out.split('Contract-specific report: "v1"', 1)[1].split("Contract-specific report:", 1)[0]
    assert "+2.000% (n=1)" in v1
    assert "observed seam exclusions=0" in v1
    assert "+3.000%" not in out


def test_failed_contract_subreport_propagates_exit_status(tmp_path, monkeypatch, capsys):
    path = tmp_path / "j.db"
    conn = database(path)
    add(conn, "AUSDT", 1800000000, contract=None)
    add(conn, "BUSDT", 1800000000, contract="v1")
    conn.commit()
    conn.close()
    original = jd._report
    def fail_slice(args, conn, since, *, contract_slice=False, contract=None):
        if contract_slice:
            return 7
        return original(args, conn, since, contract_slice=contract_slice, contract=contract)
    monkeypatch.setattr(jd, "_report", fail_slice)
    code, _out, err = run(monkeypatch, capsys, jd.main, path)
    assert code == 7
    assert "contract-specific report failed:" in err


@pytest.mark.parametrize(
    ("gate_directions", "verdict"),
    [(("LONG", "LONG"), "BROKEN"), (("LONG", "NEUTRAL"), "LEAKING")],
)
@pytest.mark.parametrize(
    ("failing_contract", "rendered"),
    [(None, "null"), ("<NULL>", '"<NULL>"')],
)
def test_gate_verdict_and_contract_failure_preserve_status_and_label(
    tmp_path, monkeypatch, capsys, gate_directions, verdict, failing_contract, rendered,
):
    path = tmp_path / "j.db"
    conn = database(path)
    for index, (contract, direction) in enumerate(
        zip(("v1", failing_contract), gate_directions, strict=True)
    ):
        features = {"market_regime": "risk-off", "shadow_arms": {
            "C_gate": {"direction": direction},
        }}
        add(conn, f"TEST{index}USDT", 1800000000, contract=contract, features=features)
    conn.commit()
    conn.close()
    original = jd._report
    calls = []

    def fail_target(args, conn, since, *, contract_slice=False, contract=None):
        if contract_slice:
            calls.append(contract)
            if contract == failing_contract:
                return 7
        return original(args, conn, since, contract_slice=contract_slice, contract=contract)

    monkeypatch.setattr(jd, "_report", fail_target)
    code, out, err = run(monkeypatch, capsys, jd.main, path)
    assert f"verdict: {verdict}" in out
    assert code == 7
    assert err.strip() == f"contract-specific report failed: {rendered} (status 7)"
    assert calls[-1] == failing_contract
    assert len(calls) == len(set(calls))


def test_endpoint_each_exclusion_and_null_void_semantics(tmp_path, monkeypatch, capsys):
    path = tmp_path / "j.db"
    conn = database(path)
    for sym in ("AUSDT", "BUSDT", "CUSDT"):
        add(conn, sym, 1800000000, contract="v1")
    add(conn, "AUSDT", 1800003600, 110, "v1", origin="backfill")
    add(conn, "BUSDT", 1800003600, 110, "v1", voided=0)
    add(conn, "CUSDT", 1800003600, 105, "v1")
    conn.commit()
    conn.close()
    code, out, err = run(monkeypatch, capsys, jd.main, path)
    assert code == 0, err
    horizon = next(line for line in out.splitlines() if line.startswith("1h "))
    assert "+5.000% (n=1)" in horizon
    assert "+10.000%" not in horizon
