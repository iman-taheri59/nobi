# mypy: check_untyped_defs = False
# Test doubles stand in for objects on purpose; their bodies answer to pytest.
"""The state file has to be able to explain the account — after a restart too.

Four defects, one theme: the file that is supposed to be the account's memory
was losing things it needed and growing things it did not.

1. `_retained_orders` kept "the last 400 events + 8 days of realized exits", and
   `record_refusal` saves on *every* refusal — 4 652–6 515 a day at the peak.
   One busy day filled the whole 400-event tail with rejects, so the next `save()`
   dropped every closed trade older than eight days. On 2026-12-29 the surviving
   file explained −3 817 USD of a −20 684 USD equity move: roughly four fifths of
   the trading history had been deleted by the code meant to preserve it.
2. The events that moved cash did not record the dollars they moved, so `cash`
   could not be reconciled against the ledger without the FX rate of a past
   moment — which nothing stored.
3. `_mark_equity_minute` appended a point on every call (every 8 s position
   tick), so `save()`'s 500-point window was ~67 minutes of history and any
   drawdown read off the curve was meaningless.
4. `paper_state_summary.py` reported the peak by scanning that window, so it
   printed "drawdown −0.06 %" for an account that was 20.7 % down.

Each test below pins one of them. None of them read live data.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

import paper_trading
from paper_trading import (
    EQUITY_CURVE_POINTS,
    EQUITY_MARK_MIN_S,
    EXECUTION_TAIL,
    REALIZED_KINDS,
    REJECT_TAIL,
    OrderEvent,
    PaperBroker,
)
from risk_engine import RiskConfig, RiskEngine


class _Feed:
    """A one-price book: enough to fill, mark and stop out. Nothing else."""

    def __init__(self, price: float = 73_040.0, usdt_irt: float = 100_805.0):
        self.price = price
        self.usdt_irt = usdt_irt

    async def get_orderbook(self, symbol):
        return {"bids": [[str(self.price), "100"]], "asks": [[str(self.price), "100"]],
                "lastTradePrice": str(self.price)}

    async def get_market_stats(self):
        return {"stats": {"USDTIRT": {"latest": str(self.usdt_irt)}}}


def _broker(tmp_path, monkeypatch, feed: _Feed | None = None,
            equity: float = 100_000.0) -> PaperBroker:
    monkeypatch.setattr(paper_trading, "STATE_FILE", tmp_path / "paper.json")
    monkeypatch.setattr(paper_trading, "PAPER_BROKER", None)
    monkeypatch.setattr(paper_trading, "market_closed_hook", None)
    monkeypatch.setattr(paper_trading, "hot_mid_hook", None)
    return PaperBroker(equity, feed or _Feed(),               # type: ignore[arg-type]
                       RiskEngine(RiskConfig(equity=equity)))


def _event(kind: str, ts: float, **extra) -> OrderEvent:
    return OrderEvent(ts, kind, "BTCUSDT", "buy", 1.0, 100.0, dict(extra))


def _read_state(tmp_path) -> dict:
    return json.loads((tmp_path / "paper.json").read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# 1. Nothing that explains money may be evicted by noise
# --------------------------------------------------------------------------- #
def test_a_flood_of_refusals_cannot_evict_the_closed_trades(tmp_path, monkeypatch):
    """The measured failure: days of rejects pushing every realized exit out."""
    broker = _broker(tmp_path, monkeypatch)
    now = time.time()
    old_close = now - 30 * 86400            # far outside the old 8-day window
    broker.orders = [
        _event("close", old_close + i, pnl=-100.0 - i, reason="sl-hit") for i in range(14)
    ] + [_event("reject", now - 5_000 + i, reason="rr-too-low") for i in range(5_000)]

    broker.save()

    kept = _read_state(tmp_path)["orders"]
    closes = [e for e in kept if e["kind"] == "close"]
    assert len(closes) == 14, "every realized exit survives, however old"
    assert sum(e["extra"]["pnl"] for e in closes) == pytest.approx(sum(-100.0 - i for i in range(14)))
    # ...and the noise is what gets bounded, not the ledger.
    assert len([e for e in kept if e["kind"] == "reject"]) == REJECT_TAIL
    assert len(kept) < 5_000


def test_the_retained_window_survives_a_reload(tmp_path, monkeypatch):
    """Retention is only real if `load()` still reads it back."""
    broker = _broker(tmp_path, monkeypatch)
    old = time.time() - 40 * 86400
    broker.orders = [_event("close", old, pnl=-42.0)] + [
        _event("reject", time.time() - 100 + i) for i in range(1_200)
    ]
    broker.save()

    reloaded = _broker(tmp_path, monkeypatch)
    assert any(e.kind == "close" and abs(float(e.extra.get("pnl", 0)) + 42.0) < 1e-9
               for e in reloaded.orders)


def test_executions_are_bounded_separately_from_refusals(tmp_path, monkeypatch):
    """Cash-moving events get their own budget: 500 fills, not "whatever is left"."""
    broker = _broker(tmp_path, monkeypatch)
    now = time.time()
    broker.orders = (
        [_event("fill", now - 3_000 + i, size_usd=10.0) for i in range(900)]
        + [_event("reject", now - 1_000 + i) for i in range(2_000)]
    )

    broker.save()

    kept = _read_state(tmp_path)["orders"]
    fills = [e for e in kept if e["kind"] == "fill"]
    assert len(fills) == EXECUTION_TAIL
    # The newest ones, not an arbitrary slice: the first 400 fills are gone.
    assert min(float(e["ts"]) for e in fills) == pytest.approx(now - 3_000 + 400)
    assert len([e for e in kept if e["kind"] == "reject"]) == REJECT_TAIL


def test_retained_events_stay_in_time_order(tmp_path, monkeypatch):
    """Three slices concatenated would interleave; the file must read as a chronology."""
    broker = _broker(tmp_path, monkeypatch)
    now = time.time()
    broker.orders = (
        [_event("close", now - 900)]
        + [_event("reject", now - 800 + i) for i in range(50)]
        + [_event("fill", now - 400)]
        + [_event("partial", now - 300)]
    )
    kept = broker._retained_orders()
    assert [e.ts for e in kept] == sorted(e.ts for e in kept)
    assert {e.kind for e in kept} == {"close", "reject", "fill", "partial"}
    assert len(kept) == len({id(e) for e in kept}), "no event is kept twice"


def test_realized_kinds_are_the_three_money_events():
    """The retention rule is only as good as this set."""
    assert {"tp1", "partial", "close"} == REALIZED_KINDS


# --------------------------------------------------------------------------- #
# 2. The events record the dollars they moved
# --------------------------------------------------------------------------- #
def test_a_fill_records_the_usd_notional_rate_and_fee(tmp_path, monkeypatch):
    broker = _broker(tmp_path, monkeypatch)
    cash_before = broker.cash

    pos = asyncio.run(broker.place_limit("BTCUSDT", "buy", 0.01, price=73_040.0,
                                         stop=72_000.0, tp2=76_000.0))
    assert pos is not None, broker.last_error

    fill = [e for e in broker.orders if e.kind == "fill"][-1]
    extra = fill.extra
    # USDT pairs quote in dollars, so the rate is 1 and `size_usd` is the notional.
    assert extra["quote_rate"] == pytest.approx(1.0)
    assert extra["size_usd"] == pytest.approx(0.01 * 73_040.0, rel=1e-3)
    assert extra["fee_usd"] > 0
    # The whole point: `cash` moved by exactly what the event says it moved.
    assert cash_before - broker.cash == pytest.approx(extra["size_usd"] + extra["fee_usd"], rel=1e-6)


def test_a_close_records_the_usd_notional_rate_and_fee(tmp_path, monkeypatch):
    feed = _Feed()
    broker = _broker(tmp_path, monkeypatch, feed)
    pos = asyncio.run(broker.place_limit("BTCUSDT", "buy", 0.01, price=73_040.0,
                                         stop=72_000.0, tp2=76_000.0))
    assert pos is not None, broker.last_error
    cash_before = broker.cash

    feed.price = 71_000.0                       # through the stop
    asyncio.run(broker.evaluate_positions())

    close = [e for e in broker.orders if e.kind == "close"][-1]
    extra = close.extra
    assert extra["reason"]
    assert extra["quote_rate"] == pytest.approx(1.0)
    assert extra["size_usd"] > 0 and extra["fee_usd"] > 0
    assert cash_before + extra["size_usd"] - extra["fee_usd"] == pytest.approx(broker.cash, rel=1e-6)


def test_an_irt_fill_records_the_rate_it_was_converted_at(tmp_path, monkeypatch):
    """`size_quote` is Rial; the account is dollars. Without the rate, no audit."""
    feed = _Feed(price=4_500_000_000.0)
    broker = _broker(tmp_path, monkeypatch, feed)

    pos = asyncio.run(broker.place_limit("BTCIRT", "buy", 0.01, price=4_500_000_000.0,
                                         stop=4_400_000_000.0, tp2=4_800_000_000.0))
    assert pos is not None, broker.last_error

    extra = [e for e in broker.orders if e.kind == "fill"][-1].extra
    assert extra["quote_rate"] == pytest.approx(100_805.0)
    assert extra["size_usd"] == pytest.approx(0.01 * 4_500_000_000.0 / 100_805.0, rel=1e-2)
    assert extra["size_usd"] == pytest.approx(pos.size_usd, abs=0.01)   # events round to cents


# --------------------------------------------------------------------------- #
# 3. One curve point per minute; the mark itself on every tick
# --------------------------------------------------------------------------- #
def _clear_curve(broker: PaperBroker) -> None:
    """`__init__` marks once at construction; a test wants a known starting point."""
    broker.equity_curve = []


def test_the_mark_moves_every_tick_but_the_curve_grows_once_a_minute(tmp_path, monkeypatch):
    broker = _broker(tmp_path, monkeypatch)
    _clear_curve(broker)
    clock = [1_000_000.0]
    monkeypatch.setattr(paper_trading.time, "time", lambda: clock[0])

    broker._mark_equity_minute()
    assert len(broker.equity_curve) == 1
    start_len = len(broker.equity_curve)

    for _ in range(7):                          # seven 8-second ticks = 56 s
        clock[0] += 8.0
        broker.cash -= 10.0                     # the account really moves
        broker._mark_equity_minute()
        assert broker.equity == pytest.approx(broker.cash)   # marked every tick
    assert len(broker.equity_curve) == start_len            # appended no more

    clock[0] += EQUITY_MARK_MIN_S              # the minute is up
    broker._mark_equity_minute()
    assert len(broker.equity_curve) == start_len + 1


def test_the_saved_curve_keeps_a_day_rather_than_an_hour(tmp_path, monkeypatch):
    """2000 points at one a minute is ~33 h; 500 at 8 s was 67 minutes."""
    broker = _broker(tmp_path, monkeypatch)
    now = time.time()
    broker.equity_curve = [(now - (5_000 - i) * 60, 100_000.0 + i) for i in range(5_000)]

    broker.save()

    curve = _read_state(tmp_path)["equity_curve"]
    assert len(curve) == EQUITY_CURVE_POINTS
    assert (curve[-1][0] - curve[0][0]) / 3600 >= 24.0
    assert pytest.approx(60.0) == EQUITY_MARK_MIN_S


def test_the_curve_point_is_the_marked_equity_not_a_stale_one(tmp_path, monkeypatch):
    broker = _broker(tmp_path, monkeypatch)
    _clear_curve(broker)
    clock = [2_000_000.0]
    monkeypatch.setattr(paper_trading.time, "time", lambda: clock[0])
    broker._mark_equity_minute()
    clock[0] += 61.0
    broker.cash += 5_000.0
    broker._mark_equity_minute()
    assert broker.equity_curve[-1][1] == pytest.approx(broker.cash)
    assert broker.equity_curve[-1][0] == pytest.approx(clock[0])
