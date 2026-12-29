# mypy: check_untyped_defs = False
"""Realized exits are the ledger: kept forever, and separate from the noise.

The original retention rule was "the last 400 events, plus every realized exit
inside the weekly kill-switch window". It had one failure mode it could not see:
`record_refusal` saves on *every* refusal, so on 2026-12-23→12-27 (4 652–6 515
refusals a day) one busy day filled the 400-event tail on its own, and the next
`save()` dropped every closed trade older than eight days. The surviving file
explained −3 817 USD of a −20 684 USD equity move.

Three budgets now: `REALIZED_KINDS` with no age limit, the last 500
submit/fill events (the cash-moving ones), and the last 300 rejects. The
kill-switch windows still do their own date filtering — retention is not
counting — and that distinction is what the last test here pins.
"""
from __future__ import annotations

import time
from datetime import UTC, datetime

import pytest

import paper_trading
from paper_trading import REJECT_TAIL, OrderEvent, PaperBroker
from risk_engine import RiskConfig, RiskEngine


class Feed:
    async def get_orderbook(self, symbol):
        return {"bids": [[100.0, 1000.0]], "asks": [[100.0, 1000.0]]}


def _broker(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_trading, "STATE_FILE", tmp_path / "paper.json")
    monkeypatch.setattr(paper_trading, "hot_mid_hook", None)
    monkeypatch.setattr(paper_trading, "market_closed_hook", None)
    monkeypatch.setattr(paper_trading, "PAPER_BROKER", None)
    return PaperBroker(100_000, Feed(), RiskEngine(RiskConfig(equity=100_000)))


def _inside_today(now: float) -> float:
    """A stamp that is inside today's UTC window no matter when tests run."""
    d = datetime.fromtimestamp(now, UTC)
    day_start = datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()
    return max(now - 60, day_start + 1)


def test_realized_exits_survive_a_refusal_flood(tmp_path, monkeypatch):
    b = _broker(tmp_path, monkeypatch)
    now = time.time()
    old_tp1 = OrderEvent(_inside_today(now), "tp1", "XUSDT", "buy", 1.0, 100.0,
                         {"pnl": -1_000.0, "fee": 2.0})
    b.orders.append(old_tp1)
    for i in range(450):                       # one busy day of refusals
        b.orders.append(OrderEvent(now - 500 + i, "reject", "XUSDT", "buy",
                                   1.0, 100.0, {"reason": "no-cash"}))
    b.save()

    restored = _broker(tmp_path, monkeypatch)
    assert any(e.kind == "tp1" and e.ts == old_tp1.ts for e in restored.orders)
    # The rejects are the only thing capped, and by their own budget.
    assert len(restored.orders) == 1 + REJECT_TAIL

    triggers = restored.refresh_risk_triggers()
    # -1000 USD on 100k equity = -1%; without retention this reads 0.
    assert triggers["daily_pnl_pct"] == pytest.approx(-1.0)
    assert triggers["weekly_pnl_pct"] == pytest.approx(-1.0)
    assert triggers["reasons"] == []          # -1% must not latch the halt
    assert restored.risk.halted is False


def test_a_realized_exit_outside_the_window_is_kept_but_not_counted(tmp_path, monkeypatch):
    """The distinction that was missing: the file remembers everything, the
    kill switch only looks at its windows.

    The old code deleted a 30-day-old close. That made the account unexplainable
    and gained nothing: `refresh_risk_triggers` already ignores anything older
    than a week, so the row was cheap to keep and expensive to lose.
    """
    b = _broker(tmp_path, monkeypatch)
    now = time.time()
    ancient = OrderEvent(now - 30 * 86400, "close", "XUSDT", "buy",
                         1.0, 100.0, {"pnl": -50_000.0})
    b.orders.append(ancient)
    for i in range(400):
        b.orders.append(OrderEvent(now - 500 + i, "reject", "XUSDT", "buy",
                                   1.0, 100.0, {"reason": "no-cash"}))
    b.save()

    restored = _broker(tmp_path, monkeypatch)
    assert [e.ts for e in restored.orders if e.kind == "close"] == [ancient.ts]
    assert len(restored.orders) == 1 + REJECT_TAIL

    # ...and the -50% month still does not latch a halt: a month-old loss is
    # history, not a trigger. A file that keeps it must not change behaviour.
    triggers = restored.refresh_risk_triggers()
    assert triggers["daily_pnl_pct"] == 0.0
    assert triggers["weekly_pnl_pct"] == 0.0
    assert restored.risk.halted is False
