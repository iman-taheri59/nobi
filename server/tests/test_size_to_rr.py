# mypy: check_untyped_defs = False
"""3.3.5 — size to the R the book can still deliver, and say why when it cannot.

Production, 2026-12-29, the whole 19-minute armed window (95 candidate
evaluations, 8 refusals, 0 orders): every plan was 2.0R *at its plan entry*,
but the walk for the risk-sized quantity filled 0.56–1.88R above it. The
refusal was always at the TP2 floor — after paying for the walk. These tests
pin the mechanism that turns that refusal into either a smaller order or an
actionable `execution-depth-too-thin`.
"""
from __future__ import annotations

import asyncio

import pytest

import paper_trading
from paper_trading import PaperBroker
from risk_engine import MIN_RR, RiskConfig, RiskEngine

EQUITY = 100_000.0


class Feed:
    """A book the test chooses level by level, so price is never invented."""

    def __init__(self, asks):
        self.asks = asks

    async def get_orderbook(self, symbol):
        return {"bids": [[p, q] for p, q in self.asks],
                "asks": [[p, q] for p, q in self.asks]}

    async def place_order(self, *args, **kwargs):
        pytest.fail("Paper must not call the exchange order endpoint")


def broker_with(asks, tmp_path, monkeypatch):
    monkeypatch.setattr(paper_trading, "STATE_FILE", tmp_path / "paper.json")
    monkeypatch.setattr(paper_trading, "market_closed_hook", None)
    monkeypatch.setattr(paper_trading, "hot_mid_hook", None)
    return PaperBroker(EQUITY, Feed(asks), RiskEngine(RiskConfig(equity=EQUITY)))


#: 1 unit at the touch, then 5 more just above it, then a wall far away.
#: Full size averages 101.905 and misses the floor; a small order clears it.
THIN_TOUCH = [[100.0, 1.0], [100.5, 5.0], [102.0, 1000.0]]


def test_flag_off_keeps_todays_behaviour(broker_factory, monkeypatch):
    """The knob must be inert unless an operator turns it on."""
    monkeypatch.setattr(paper_trading, "EXEC_SIZE_TO_RR", False)
    broker = broker_factory(THIN_TOUCH)
    assert asyncio.run(broker.place_limit("TESTUSDT", "buy", 100, None, 95, 106, 110)) is None
    assert broker.last_error.startswith("execution-rr-too-low:")
    assert not broker.positions
    assert broker.orders[-1].extra["source"] == "SEMI"


def test_flag_on_reduces_the_order_to_the_book(broker_factory, monkeypatch):
    monkeypatch.setattr(paper_trading, "EXEC_SIZE_TO_RR", True)
    broker = broker_factory(THIN_TOUCH)
    pos = asyncio.run(broker.place_limit("TESTUSDT", "buy", 100, None, 95, 106, 110))
    assert pos is not None, broker.last_error
    # The order is real, and it is much smaller than the account asked for.
    assert pos.filled_qty < 100
    assert pos.filled_qty == pytest.approx(8.9, abs=0.5)
    assert pos.requested_qty == pytest.approx(100)
    # And it carries its own R:R: that is the whole point of shrinking.
    rr = (pos.tp2 - pos.entry_price) / (pos.entry_price - pos.stop)
    assert rr >= MIN_RR
    fill = [e for e in broker.orders if e.kind == "fill"][-1]
    assert fill.extra["size_reduced"]["requested_qty"] == pytest.approx(100)
    assert fill.extra["size_reduced"]["qty"] == pytest.approx(pos.filled_qty)
    assert fill.extra["size_reduced"]["notional"] < fill.extra["size_reduced"]["requested_notional"]


def test_flag_on_reports_depth_too_thin_with_numbers(broker_factory, monkeypatch):
    """Even the touch is past the floor: refuse, and name the book, not the plan."""
    monkeypatch.setattr(paper_trading, "EXEC_SIZE_TO_RR", True)
    broker = broker_factory([[102.0, 1000.0]])
    assert asyncio.run(broker.place_limit("TESTUSDT", "buy", 100, None, 95, 106, 110)) is None
    assert broker.last_error.startswith("execution-depth-too-thin:")
    extra = broker.orders[-1].extra
    assert extra["reason"] == "execution-depth-too-thin"
    assert extra["max_qty"] is None
    assert extra["min_notional"] == paper_trading.EXEC_MIN_NOTIONAL_USD
    assert not broker.positions


def test_flag_on_refuses_when_the_reduced_order_is_below_the_floor(broker_factory, monkeypatch):
    """0.001 units of a healthy touch is not worth the fee: say so with numbers."""
    monkeypatch.setattr(paper_trading, "EXEC_SIZE_TO_RR", True)
    broker = broker_factory([[100.0, 0.001], [103.0, 1000.0]])
    assert asyncio.run(broker.place_limit("TESTUSDT", "buy", 100, None, 95, 106, 110)) is None
    assert broker.last_error.startswith("execution-depth-too-thin:")
    extra = broker.orders[-1].extra
    assert extra["max_qty"] == pytest.approx(0.001, rel=0.5)
    assert extra["max_notional"] == pytest.approx(0.1, abs=0.05)
    assert extra["max_notional"] < extra["min_notional"]


def test_limit_orders_are_not_resized(broker_factory, monkeypatch):
    """A limit already caps the price; shrinking it would answer a question
    nobody asked."""
    monkeypatch.setattr(paper_trading, "EXEC_SIZE_TO_RR", True)
    broker = broker_factory(THIN_TOUCH)
    pos = asyncio.run(broker.place_limit("TESTUSDT", "buy", 3, 100.5, 95, 106, 110))
    assert pos is not None, broker.last_error
    assert pos.requested_qty == pytest.approx(3)
    assert pos.filled_qty == pytest.approx(3)
    assert "size_reduced" not in [e.extra for e in broker.orders if e.kind == "fill"][-1]


def test_preview_reports_the_same_reduction(broker_factory, monkeypatch):
    """Preview and submit share one quote, so the queue cannot promise a size
    the broker would shrink away."""
    monkeypatch.setattr(paper_trading, "EXEC_SIZE_TO_RR", True)
    broker = broker_factory(THIN_TOUCH)
    out = asyncio.run(broker.execution_preview("TESTUSDT", "buy", 100, stop=95, tp1=106, tp2=110))
    assert out["executable"] is True
    assert out["size_reduced"]["qty"] < 100
    assert out["execution_rr"] >= MIN_RR


@pytest.fixture()
def broker_factory(tmp_path, monkeypatch):
    def make(asks):
        return broker_with(asks, tmp_path, monkeypatch)
    return make
