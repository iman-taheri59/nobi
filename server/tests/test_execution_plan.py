# mypy: check_untyped_defs = False
"""Execution-price guards: reject an obsolete plan, never silently re-anchor it."""
from __future__ import annotations

import asyncio
import copy
import math

import pytest

import paper_trading
from paper_trading import PaperBroker
from risk_engine import MIN_RR, RiskConfig, RiskEngine


@pytest.fixture()
def broker(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_trading, "STATE_FILE", tmp_path / "paper.json")
    monkeypatch.setattr(paper_trading, "market_closed_hook", None)
    monkeypatch.setattr(paper_trading, "hot_mid_hook", None)

    class Feed:
        """A locked book at 100, so a limit at 100 is genuinely marketable.

        The old fixture quoted 99.99/100.01 and then filled a limit at 100
        anyway, which is the bug the sibling test file pins: at 100 the order
        rests in the book and nothing fills. The book here has to contain the
        price the test orders at, or the test asserts a fill the market never
        offered.
        """

        async def get_orderbook(self, symbol):
            return {"bids": [["100.0", "1000"]], "asks": [["100.0", "1000"]]}

        async def place_order(self, *args, **kwargs):
            pytest.fail("Paper must not call the exchange order endpoint")

    return PaperBroker(100_000, Feed(), RiskEngine(RiskConfig(equity=100_000)))


def account_snapshot(broker):
    return copy.deepcopy((broker.cash, broker.equity, broker.risk.open_heat,
                          broker.positions, broker.equity_curve))


@pytest.mark.parametrize("side,stop,tp1,tp2,code", [
    ("buy", 95, 99.9, 110, paper_trading.FILL_PAST_TP1),   # TP1 behind actual fill
    ("buy", 95, 100, 110, paper_trading.FILL_PAST_TP1),    # TP1 exactly at entry
    ("buy", 100, 106, 110, paper_trading.STOP_BEHIND_FILL),
    ("buy", 101, 106, 110, paper_trading.STOP_BEHIND_FILL),
    ("buy", 95, 111, 110, paper_trading.TARGETS_INVERTED),
    ("sell", 105, 100.1, 90, paper_trading.FILL_PAST_TP1),
    ("sell", 105, 100, 90, paper_trading.FILL_PAST_TP1),
    ("sell", 100, 94, 90, paper_trading.STOP_BEHIND_FILL),
    ("sell", 99, 94, 90, paper_trading.STOP_BEHIND_FILL),
    ("sell", 105, 89, 90, paper_trading.TARGETS_INVERTED),
])
def test_wrong_side_or_reversed_levels_leave_account_untouched(broker, side, stop, tp1, tp2, code):
    """3.3.5 — one cause, one code. Four faults used to share one sentence."""
    before = account_snapshot(broker)
    pos = asyncio.run(broker.place_limit("TESTUSDT", side, 1, 100, stop, tp1, tp2, "QUEUE"))
    assert pos is None
    assert broker.last_error.startswith(code + ":")
    assert account_snapshot(broker) == before
    assert [e.kind for e in broker.orders] == ["reject"]
    assert broker.orders[-1].extra["source"] == "QUEUE"
    assert broker.orders[-1].extra["tp1"] == tp1
    restored = PaperBroker(100_000, broker.client, RiskEngine(RiskConfig(equity=100_000)))
    assert not restored.positions and restored.cash == before[0]
    assert restored.orders[-1].kind == "reject"


@pytest.mark.parametrize("field", ["stop", "tp1", "tp2"])
@pytest.mark.parametrize("value", [0, -1, math.nan, math.inf, -math.inf])
def test_nonfinite_or_nonpositive_levels_are_rejected(broker, field, value):
    levels = {"stop": 95, "tp1": 106, "tp2": 110, field: value}
    before = account_snapshot(broker)
    assert asyncio.run(broker.place_limit("TESTUSDT", "buy", 1, 100, **levels)) is None
    assert broker.last_error.startswith("execution-plan-invalid:")
    assert account_snapshot(broker) == before


@pytest.mark.parametrize("side,stop,tp1,tp2", [
    ("buy", 95, 106, 107),  # 1.4, though both targets are above entry
    ("sell", 105, 94, 93),
])
def test_low_rr_uses_tp2_and_actual_fill_not_absolute_distance(broker, side, stop, tp1, tp2):
    before = account_snapshot(broker)
    assert asyncio.run(broker.place_limit("TESTUSDT", side, 1, 100, stop, tp1, tp2)) is None
    assert broker.last_error.startswith("execution-rr-too-low:")
    assert account_snapshot(broker) == before
    assert broker.orders[-1].extra["rr"] == pytest.approx(1.4)
    assert broker.orders[-1].extra["min_rr"] == MIN_RR


@pytest.mark.parametrize("side,stop,tp1,tp2", [
    ("buy", 95, 106, 110),  # TP1 R=1.2 is valid; policy uses TP2
    ("sell", 105, 94, 90),
    ("buy", 96, 104, 106),  # exactly MIN_RR
    ("sell", 104, 96, 94),
    ("buy", 95, 110, 110),  # equal targets allowed by the contract
])
def test_valid_levels_are_preserved_without_reanchoring(broker, side, stop, tp1, tp2):
    pos = asyncio.run(broker.place_limit("TESTUSDT", side, 1, 100, stop, tp1, tp2))
    assert pos is not None, broker.last_error
    assert (pos.stop, pos.tp1, pos.tp2) == (stop, tp1, tp2)
    entry_fee = pos.size_usd * paper_trading.FEE_PCT
    expected_cash = (
        100_000 - pos.size_usd - entry_fee if side == "buy"
        else 100_000 + pos.size_usd - entry_fee
    )
    assert broker.cash == pytest.approx(expected_cash)
    assert broker.equity == pytest.approx(100_000 - entry_fee)


def test_short_mark_and_full_close_conserve_cash_and_equity(broker, monkeypatch):
    pos = asyncio.run(broker.place_limit("TESTUSDT", "sell", 1, 100, 104, 96, 94))
    assert pos is not None, broker.last_error
    entry_notional = pos.size_usd
    entry_fee = entry_notional * paper_trading.FEE_PCT
    entry_equity = 100_000 - entry_fee
    assert broker.cash == pytest.approx(100_000 + entry_notional - entry_fee)
    assert broker.equity == pytest.approx(entry_equity)

    pos.last_price = 110.0
    broker._mark_equity_minute()
    assert broker.equity == pytest.approx(entry_equity - 10.0)

    async def executable(_symbol, _side, qty):
        return 110.0, qty

    monkeypatch.setattr(broker, "_execution_price", executable)
    asyncio.run(broker._close(pos.id, "test-exit"))
    exit_fee = 110.0 * paper_trading.FEE_PCT
    expected_cash = 100_000 + 100.0 - 110.0 - entry_fee - exit_fee
    assert pos.state == "CLOSED"
    assert broker.cash == pytest.approx(expected_cash)
    assert broker.equity == pytest.approx(expected_cash)
    assert pos.realized_pnl == pytest.approx(-10.0 - exit_fee)


def test_short_tp1_and_tp2_use_buyback_cash_flow(broker, monkeypatch):
    pos = asyncio.run(broker.place_limit("TESTUSDT", "sell", 1, 100, 104, 96, 94))
    assert pos is not None, broker.last_error
    entry_notional = pos.size_usd
    entry_fee = entry_notional * paper_trading.FEE_PCT
    price = [95.0]

    async def mid(_symbol):
        return price[0]

    async def executable(_symbol, _side, qty):
        return price[0], qty

    monkeypatch.setattr(broker, "_mid_price", mid)
    monkeypatch.setattr(broker, "_execution_price", executable)
    asyncio.run(broker.evaluate_positions())

    first_fee = 95.0 * 0.5 * paper_trading.FEE_PCT
    cash_after_tp1 = 100_000 + entry_notional - entry_fee - 95.0 * 0.5 - first_fee
    assert pos.state == "PARTIAL" and pos.filled_qty == pytest.approx(0.5)
    assert broker.cash == pytest.approx(cash_after_tp1)
    assert broker.equity == pytest.approx(cash_after_tp1 - 95.0 * 0.5)

    price[0] = 94.0
    asyncio.run(broker.evaluate_positions())
    second_fee = 94.0 * 0.5 * paper_trading.FEE_PCT
    expected_cash = cash_after_tp1 - 94.0 * 0.5 - second_fee
    assert pos.state == "CLOSED" and pos.close_reason == "tp2-hit"
    assert broker.cash == pytest.approx(expected_cash)
    assert broker.equity == pytest.approx(expected_cash)
    assert pos.realized_pnl == pytest.approx(5.5 - first_fee - second_fee)


def test_historical_default_levels_still_work_at_min_rr(broker):
    pos = asyncio.run(broker.place_limit("TESTUSDT", "buy", 1, 100))
    assert pos is not None, broker.last_error
    assert (pos.stop, pos.tp1, pos.tp2) == (96, 104, 106)


def test_market_slippage_can_invalidate_previously_valid_tp1(broker, monkeypatch):
    async def execution(*args, **kwargs):
        return 106, 1

    monkeypatch.setattr(broker, "_execution_price", execution)
    before = account_snapshot(broker)
    assert asyncio.run(broker.place_limit("TESTUSDT", "buy", 1, None, 95, 106, 120, "QUEUE")) is None
    # The plan was valid at 100; the fill walked past TP1. That is drift, not a
    # malformed plan, and 3.3.5 gives it its own name.
    assert broker.last_error.startswith("execution-fill-past-tp1:")
    assert broker.orders[-1].price > 106  # book walk plus modelled slip
    assert account_snapshot(broker) == before


def test_price_precision_is_applied_before_rr_guard(broker):
    # BTCUSDT rounds this quote to 100: reject/accept on 100, not 100.004.
    pos = asyncio.run(broker.place_limit("BTCUSDT", "buy", 1, 100.004, 96, 104, 106))
    assert pos is not None, broker.last_error
    assert pos.entry_price == 100


def test_existing_legacy_position_is_not_rewritten_on_load(broker):
    pos = asyncio.run(broker.place_limit("TESTUSDT", "buy", 1, 100, 95, 106, 110))
    assert pos is not None
    # Simulate a persisted position created before execution-plan validation.
    pos.tp1 = 99
    broker.save()
    cash = broker.cash
    restored = PaperBroker(100_000, broker.client, RiskEngine(RiskConfig(equity=100_000)))
    assert restored.positions[pos.id].tp1 == 99
    assert restored.positions[pos.id].entry_price == 100
    assert restored.cash == cash


def test_rejected_order_does_not_disturb_an_existing_position(broker):
    pos = asyncio.run(broker.place_limit("TESTUSDT", "buy", 1, 100, 95, 106, 110))
    assert pos is not None
    before = account_snapshot(broker)
    assert asyncio.run(broker.place_limit("OTHERUSDT", "buy", 1, 100, 95, 99, 110)) is None
    assert account_snapshot(broker) == before
    restored = PaperBroker(100_000, broker.client, RiskEngine(RiskConfig(equity=100_000)))
    assert account_snapshot(restored) == before
    assert [e.kind for e in restored.orders] == ["submit", "fill", "reject"]


@pytest.mark.parametrize("side,stop,tp1,tp2", [("buy", 95, 106, 107.499999),
                                             ("sell", 105, 94, 92.500001)])
def test_materially_below_rr_boundary_is_not_rounded_up(broker, side, stop, tp1, tp2):
    assert asyncio.run(broker.place_limit("TESTUSDT", side, 1, 100, stop, tp1, tp2)) is None
    assert broker.last_error.startswith("execution-rr-too-low:")


def test_python_javascript_execution_guard_parity():
    import json
    import random
    import shutil
    import subprocess
    from pathlib import Path

    from paper_trading import _execution_plan_error

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    rng = random.Random(20261029)
    cases = [[side, entry, entry * stop, entry * tp1, entry * tp2]
             for side in ("buy", "sell") for entry in (0.08, 100, 56611, 498500000)
             for stop, tp1, tp2 in [(0.95, 1.06, 1.1), (1.05, .94, .9),
                                     (.95, 1.06, 1.07), (.96, 1.04, 1.06),
                                     (1.04, .96, .94), (.95, .999, 1.1),
                                     (.95, 1.1, 1.06), (1, 1.06, 1.1)]]
    for _ in range(1000):
        cases.append([rng.choice(["buy", "sell"]), 100,
                      rng.uniform(80, 120), rng.uniform(80, 120), rng.uniform(80, 120)])
    script = """
      global.window=global;
      global.localStorage={getItem:()=>null,setItem:()=>{}};
      require('./nbx-core.js');
      const cases=JSON.parse(require('fs').readFileSync(0,'utf8'));
      console.log(JSON.stringify({min_rr:NBX.Risk.MIN_RR,
        results:cases.map(c=>NBX.Risk.executionPlanError(...c))}));
    """
    # 30s was measured on the Linux runner at ~1.2s for these 1,064 cases, and the
    # same test on windows-latest exceeded it — a ~26x outlier that is node.EXE
    # startup on a cold, freshly-provisioned runner, not the arithmetic. A parity
    # check has nothing to say about how fast the box is, so the ceiling is set
    # where a genuinely wedged node is still reported promptly.
    result = subprocess.run([node, "-e", script], input=json.dumps(cases), text=True, encoding="utf-8",
                            capture_output=True, cwd=Path(__file__).resolve().parents[2],
                            timeout=180, check=True)
    data = json.loads(result.stdout)
    assert data["min_rr"] == MIN_RR
    for case, js in zip(cases, data["results"], strict=True):
        error, rr = _execution_plan_error(*case)
        assert js["error"] == error, case
        assert js["rr"] == (pytest.approx(rr) if rr is not None else None), case


@pytest.mark.parametrize("side,stop,tp1,tp2,mid_price", [
    ("buy", 95, 106, 110, 111),
    ("sell", 104, 96, 92, 91),
])
def test_tp2_closes_the_remainder_on_the_same_tick_as_tp1(
        broker, monkeypatch, side, stop, tp1, tp2, mid_price):
    pos = asyncio.run(broker.place_limit("TESTUSDT", side, 1, 100, stop, tp1, tp2))
    assert pos is not None

    async def mid(_symbol):
        return mid_price

    async def executable(_symbol, _side, qty):
        return mid_price, qty

    monkeypatch.setattr(broker, "_mid_price", mid)
    monkeypatch.setattr(broker, "_execution_price", executable)
    asyncio.run(broker.evaluate_positions())
    assert pos.tp1_filled is True
    assert pos.state == "CLOSED" and pos.close_reason == "tp2-hit"
    assert pos.filled_qty == 0
    assert pos.realized_pnl > 0
    assert [e.kind for e in broker.orders] == ["submit", "fill", "tp1", "close"]
    assert broker.orders[-1].extra["reason"] == "tp2-hit"


def test_accepted_plan_still_supports_persisted_partial_and_natural_stop(broker, monkeypatch):
    pos = asyncio.run(broker.place_limit("TESTUSDT", "buy", 1, 100, 95, 106, 110))
    assert pos is not None
    price = [107]

    async def mid(symbol):
        return price[0]

    monkeypatch.setattr(broker, "_mid_price", mid)
    asyncio.run(broker.evaluate_positions())
    assert pos.tp1_filled and pos.state == "PARTIAL" and pos.filled_qty == 0.5
    price[0] = 100  # crosses the engine's existing post-TP1 trailing stop
    asyncio.run(broker.evaluate_positions())
    assert pos.state == "CLOSED" and pos.close_reason == "trail"
    restored = PaperBroker(100_000, broker.client, RiskEngine(RiskConfig(equity=100_000)))
    assert restored.positions[pos.id].state == "CLOSED"
    assert restored.risk.open_heat == 0
    assert [e.kind for e in restored.orders] == ["submit", "fill", "tp1", "close"]
