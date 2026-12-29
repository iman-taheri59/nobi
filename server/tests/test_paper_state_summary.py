"""`paper_state_summary.py` must report the account's drawdown, not the window's.

Fix 5 of the 2026-12-29 review. The script recomputed the high-water mark by
scanning `equity_curve`, which `save()` truncates — so on the real file it
printed `drawdown -0.06%` for an account that was down 20.7 %, because every
surviving point was already at the trough. The stored `peak_equity` and
`max_drawdown_pct` are the durable numbers; the curve is only a fallback for
files written before they existed.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "paper_state_summary.py"


def _run(path: Path) -> str:
    out = subprocess.run([sys.executable, str(SCRIPT), str(path)],
                         capture_output=True, text=True, encoding="utf-8", check=True)
    return out.stdout


def _state(tmp_path: Path, **overrides) -> Path:
    now = 1_798_500_000.0
    state = {
        "ts": "2026-12-29T05:45:56Z",
        "start_equity": 100_000.0,
        "equity": 79_315.69,
        "cash": 76_661.10,
        # Every surviving point is near the trough: scanning this window says
        # "flat", which is exactly the report that was wrong for weeks.
        "equity_curve": [[now - 120, 79_300.0], [now - 60, 79_310.0], [now, 79_315.69]],
        "positions": {},
        "orders": [],
        "halted": False,
    }
    state.update(overrides)
    path = tmp_path / "paper_state.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


def test_the_stored_drawdown_wins_over_the_truncated_curve(tmp_path):
    path = _state(tmp_path, peak_equity=100_000.0, max_drawdown_pct=20.704)

    out = _run(path)

    assert "peak 100,000.00 (stored peak_equity)" in out
    assert "drawdown -20.70%" in out
    assert "-0.02%" not in out          # what the curve window alone would say


def test_a_file_without_the_stored_peak_still_reports_something_honest(tmp_path):
    """Older files, and the labelled source, so the number is never ambiguous."""
    path = _state(tmp_path, equity=90_000.0,
                  equity_curve=[[1_798_500_000.0 - 60, 100_000.0], [1_798_500_000.0, 90_000.0]])

    out = _run(path)

    assert "(curve window)" in out
    assert "drawdown -10.00%" in out


def test_the_events_and_positions_still_print(tmp_path):
    """The fix touches one line of output; the rest of the report must survive."""
    path = _state(tmp_path, peak_equity=100_000.0, max_drawdown_pct=20.704,
                  orders=[{"ts": 1_798_500_000.0, "kind": "close", "symbol": "ETHIRT",
                           "side": "sell", "qty": 1.0, "price": 2.0,
                           "extra": {"pnl": -72.45, "reason": "sl-hit", "size_usd": 350.0}}])

    out = _run(path)

    assert "events kept 1" in out
    assert "close" in out
