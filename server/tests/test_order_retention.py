# mypy: check_untyped_defs = False
"""Realized exits must survive the 400-event persistence tail.

`refresh_risk_triggers` sums tp1/partial/close events over the day/week
kill-switch windows from the persisted order list. Keeping only the last 400
events dropped older realized exits after a restart, so the windows silently
under-counted a loss that had already happened.
"""
from __future__ import annotations

import time
from datetime import UTC, datetime

import pytest

import paper_trading
from paper_trading import OrderEvent, PaperBroker
from risk_engine import RiskConfig, RiskEngine


class Feed:
    async def get_orderbook(self, symbol):
        return {"bids": [[100.0, 1000.0]], "asks": [[100.0, 1000.0]]}


def _broker(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_trading, "STATE_FILE", tmp_path / "paper.json")
    monkeypatch.setattr(paper_trading, "hot_mid_hook", None)
    monkeypatch.setattr(paper_trading, "market_closed_hook", None)
    return PaperBroker(100_000, Feed(), RiskEngine(RiskConfig(equity=100_000)))


def _inside_today(now: float) -> float:
    """A stamp that is inside today's UTC window no matter when tests run."""
    d = datetime.fromtimestamp(now, UTC)
    day_start = datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()
    return max(now - 60, day_start + 1)


def test_realized_exits_inside_the_window_survive_the_400_event_tail(tmp_path, monkeypatch):
    b = _broker(tmp_path, monkeypatch)
    now = time.time()
    # A realized TP1 at position 0 (far outside the 400-event tail), still
    # inside today's kill-switch window.
    old_tp1 = OrderEvent(_inside_today(now), "tp1", "XUSDT", "buy", 1.0, 100.0,
                         {"pnl": -1_000.0, "fee": 2.0})
    b.orders.append(old_tp1)
    for i in range(450):
        b.orders.append(OrderEvent(now - 500 + i, "reject", "XUSDT", "buy",
                                   1.0, 100.0, {"reason": "no-cash"}))
    b.save()

    restored = _broker(tmp_path, monkeypatch)
    # The old realized exit is retained (it is inside the window); the reject
    # flood is still capped: 1 realized + the last 400 events.
    assert any(e.kind == "tp1" and e.ts == old_tp1.ts for e in restored.orders)
    assert len(restored.orders) == 401

    triggers = restored.refresh_risk_triggers()
    # -1000 USD on 100k equity = -1%; without retention this reads 0.
    assert triggers["daily_pnl_pct"] == pytest.approx(-1.0)
    assert triggers["weekly_pnl_pct"] == pytest.approx(-1.0)
    assert triggers["reasons"] == []          # -1% must not latch the halt
    assert restored.risk.halted is False


def test_realized_exits_older_than_the_window_are_not_retained(tmp_path, monkeypatch):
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
    # Outside the tail AND outside the window: dropped. Had it been kept, the
    # -50% week would latch the halt and fail this test loudly.
    assert not any(e.kind == "close" for e in restored.orders)
    assert len(restored.orders) == 400
    triggers = restored.refresh_risk_triggers()
    assert triggers["daily_pnl_pct"] == 0.0
    assert triggers["weekly_pnl_pct"] == 0.0
    assert restored.risk.halted is False
