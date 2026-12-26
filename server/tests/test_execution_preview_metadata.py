# mypy: check_untyped_defs = False
"""Execution preview depth and partial-fill metadata contract."""
from __future__ import annotations

import asyncio

import pytest

import paper_trading
from paper_trading import PaperBroker
from risk_engine import RiskConfig, RiskEngine


def run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def broker(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_trading, "STATE_FILE", tmp_path / "paper.json")
    monkeypatch.setattr(paper_trading, "market_closed_hook", None)
    monkeypatch.setattr(paper_trading, "hot_mid_hook", None)

    class Feed:
        async def get_orderbook(self, _symbol):
            raise AssertionError("the preview quote is monkeypatched")

    return PaperBroker(100_000, Feed(), RiskEngine(RiskConfig(equity=100_000)))


def _quote(monkeypatch, broker, filled_qty):
    async def execution(_symbol, _side, _qty, limit=None):
        return (100.0, filled_qty) if filled_qty else (0.0, 0.0)

    async def mid(_symbol):
        return 100.0

    monkeypatch.setattr(broker, "_execution_price", execution)
    monkeypatch.setattr(broker, "_safe_mid", mid)


def test_partial_limit_is_executable_but_not_depth_sufficient(broker, monkeypatch):
    _quote(monkeypatch, broker, 40)
    result = run(broker.execution_preview(
        "TESTUSDT", "buy", 100, stop=95, tp1=106, tp2=110, price=100))

    assert result["executable"] is True
    assert result["depth_ok"] is True
    assert result["depth_sufficient"] is False
    assert result["partial_fill"] is True
    assert result["requested_qty"] == pytest.approx(100)
    assert result["filled_qty"] == pytest.approx(40)
    assert result["unfilled_qty"] == pytest.approx(60)


def test_non_crossing_limit_has_no_depth_or_sufficient_fill(broker, monkeypatch):
    _quote(monkeypatch, broker, 0)
    result = run(broker.execution_preview(
        "TESTUSDT", "buy", 100, stop=95, tp1=106, tp2=110, price=90))

    assert result["executable"] is False
    assert result["blocked_by"] == "no-cross"
    assert result["depth_ok"] is False
    assert result["depth_sufficient"] is False
    assert result["partial_fill"] is False
    assert result["filled_qty"] is None
    assert result["unfilled_qty"] == pytest.approx(100)


def test_full_depth_is_sufficient_and_has_no_unfilled_quantity(broker, monkeypatch):
    _quote(monkeypatch, broker, 100)
    result = run(broker.execution_preview(
        "TESTUSDT", "buy", 100, stop=95, tp1=106, tp2=110, price=100))

    assert result["executable"] is True
    assert result["depth_ok"] is True
    assert result["depth_sufficient"] is True
    assert result["partial_fill"] is False
    assert result["filled_qty"] == pytest.approx(100)
    assert result["unfilled_qty"] == 0
