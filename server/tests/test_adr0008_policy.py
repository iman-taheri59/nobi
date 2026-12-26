# mypy: check_untyped_defs = False
"""ADR-0008 §2.4 policy regressions for the paper execution path."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime

import pytest
from fastapi.responses import JSONResponse

import main
import paper_trading
from paper_trading import OrderEvent, PaperBroker, Position
from risk_engine import RiskConfig, RiskEngine


def run(coro):
    return asyncio.run(coro)


class _NoNetwork:
    async def get_orderbook(self, _symbol):
        raise AssertionError("a risk-gated order reached the exchange")


def _broker(tmp_path, monkeypatch, cfg=None):
    monkeypatch.setattr(paper_trading, "STATE_FILE", tmp_path / "paper.json")
    monkeypatch.setattr(paper_trading, "market_closed_hook", None)
    monkeypatch.setattr(paper_trading, "hot_mid_hook", None)
    return PaperBroker(100_000, _NoNetwork(), RiskEngine(cfg or RiskConfig(equity=100_000)))


def _position(pid: str, ts: float, *, state: str = "CLOSED", reason: str = "sl-hit",
              price: float = 100.0, qty: float = 1.0, last: float | None = None) -> Position:
    closed = state == "CLOSED"
    return Position(
        id=pid, symbol="BTCUSDT", side="buy", entry_price=price, qty=qty,
        size_quote=price * qty, stop=price * 0.95, tp1=price * 1.10,
        tp2=price * 1.20, stop_pct=5.0, opened_at=ts - 100,
        state=state, closed_at=ts if closed else None,
        close_reason=reason if closed else None, filled_qty=qty,
        requested_qty=qty, last_price=price if last is None else last,
        size_usd=price * qty, quote_usd=1.0, risk_usd=1.0, risk_pct=0.001,
    )


def test_unrealized_loss_is_included_in_daily_and_weekly_gate(tmp_path, monkeypatch):
    now = datetime(2026, 11, 4, 12, tzinfo=UTC).timestamp()
    broker = _broker(tmp_path, monkeypatch)
    broker.positions = {
        "open": _position("open", now - 100, state="OPEN", price=100, qty=1000, last=80)
    }
    # The trigger percentage deliberately uses current equity, as the existing
    # risk engine does.  The open leg itself has -20,000 USD unrealized PnL.
    broker.equity = 80_000

    state = broker.refresh_risk_triggers(now)

    assert state["unrealized_pnl_usd"] == pytest.approx(-20_000)
    assert state["daily_pnl_pct"] == pytest.approx(-25.0)
    assert state["weekly_pnl_pct"] == pytest.approx(-25.0)
    assert "daily-loss-halt" in state["reasons"]
    assert "weekly-loss-halt" in state["reasons"]
    assert broker.risk.halted is True


def test_daily_halt_expires_after_24h_without_creating_weekly_halt(tmp_path, monkeypatch):
    now = datetime(2026, 11, 4, 12, tzinfo=UTC).timestamp()
    broker = _broker(tmp_path, monkeypatch, RiskConfig(equity=100_000, weekly_loss_pct=100))
    broker.orders = [OrderEvent(now, "close", "BTCUSDT", "buy", 1, 95, {"pnl": -4000})]

    armed = broker.refresh_risk_triggers(now)
    assert armed["daily_pnl_pct"] == pytest.approx(-4.0)
    assert armed["daily_halt_until"] == pytest.approx(now + 24 * 3600)
    assert broker.risk.halted is True

    later = broker.refresh_risk_triggers(now + 25 * 3600)
    assert later["daily_pnl_pct"] == 0.0
    assert later["reasons"] == []
    assert later["latched_reasons"] == []
    assert broker.risk.halted is False


def test_weekly_resume_requires_review_note_and_records_it():
    engine = RiskEngine(RiskConfig(equity=100_000))
    now = datetime(2026, 11, 4, 12, tzinfo=UTC).timestamp()
    assert engine.triggers(0, -6, 0, now_ts=now) == ["weekly-loss-halt"]
    assert engine.halted is True

    with pytest.raises(ValueError, match="review-note-required"):
        engine.resume(now_ts=now + 1)
    assert engine.halted is True and engine.weekly_halt is True

    result = engine.resume("reviewed drawdown and approved restart", now_ts=now + 2)
    assert result["review_note_recorded"] is True
    assert engine.halted is False and engine.weekly_halt is False
    assert engine.review_note == "reviewed drawdown and approved restart"


def test_consecutive_cooldown_drops_one_tier_and_does_not_relatch(tmp_path, monkeypatch):
    now = time.time()
    broker = _broker(tmp_path, monkeypatch)
    broker.positions = {f"p{i}": _position(f"p{i}", now - 300 + i) for i in range(3)}

    armed = broker.refresh_risk_triggers(now)
    assert armed["consecutive_sl"] == 3
    assert armed["consecutive_cooldown_until"] == pytest.approx(now + 48 * 3600)
    assert broker.risk.risk_tier == 1
    assert broker.risk.effective_risk_pct == pytest.approx(0.5625)
    assert broker.risk.halted is True

    # refresh_risk_triggers persists the tier/cooldown itself; a restart must
    # not need a separate operator save to retain the reduced budget.
    restored = _broker(tmp_path, monkeypatch)
    assert restored.risk.risk_tier == 1
    assert restored.risk.effective_risk_pct == pytest.approx(0.5625)
    later = restored.refresh_risk_triggers(now + 49 * 3600)
    assert later["consecutive_sl"] == 0
    assert later["reasons"] == []
    assert later["latched_reasons"] == []
    assert restored.risk.halted is False
    assert restored.risk.risk_tier == 1


def test_repeated_observations_do_not_rearm_expired_timers():
    engine = RiskEngine(RiskConfig(equity=100_000))
    now = time.time()
    engine.triggers(-3.0, 0.0, 0, now_ts=now)
    assert engine.halted is True
    engine.triggers(-3.0, 0.0, 0, now_ts=now + 25 * 3600)
    assert engine.halted is False
    assert engine.trigger_reasons == []
    # The same stored daily observation is not a new event 49 hours later.
    engine.triggers(-3.0, 0.0, 0, now_ts=now + 49 * 3600)
    assert engine.halted is False

    engine = RiskEngine(RiskConfig(equity=100_000))
    engine.triggers(0.0, 0.0, 3, now_ts=now)
    assert engine.risk_tier == 1
    engine.triggers(0.0, 0.0, 3, now_ts=now + 49 * 3600)
    assert engine.halted is False
    assert engine.risk_tier == 1, "the same streak must not drop tiers repeatedly"


def test_independent_inputs_do_not_rearm_each_others_timers():
    engine = RiskEngine(RiskConfig(equity=100_000))
    now = time.time()
    engine.triggers(-3.0, 0.0, 0, now_ts=now)
    # A weekly-only movement is not a new daily observation.
    engine.triggers(-3.0, -1.0, 0, now_ts=now + 25 * 3600)
    assert engine.halted is False
    assert engine.daily_halt_until <= now + 25 * 3600

    engine = RiskEngine(RiskConfig(equity=100_000))
    engine.triggers(0.0, 0.0, 3, now_ts=now)
    assert engine.risk_tier == 1
    # PnL movement without a new stop streak cannot drop another tier.
    engine.triggers(-1.0, 0.0, 3, now_ts=now + 49 * 3600)
    assert engine.halted is False
    assert engine.risk_tier == 1


def test_unknown_legacy_reason_stays_fail_closed_until_resume():
    engine = RiskEngine(RiskConfig(equity=100_000))
    engine.halted = True
    engine.trigger_reasons = ["legacy-unknown-halt"]
    engine.triggers(0.0, 0.0, 0, now_ts=time.time())
    assert engine.halted is True
    assert "legacy-unknown-halt" in engine.trigger_reasons
    engine.resume("operator reviewed legacy state", now_ts=time.time() + 1)
    assert engine.halted is False
    assert engine.trigger_reasons == []


def test_review_metadata_is_retained_by_a_later_resume():
    engine = RiskEngine(RiskConfig(equity=100_000))
    now = time.time()
    engine.resume("initial owner review", now_ts=now)
    reviewed_at = engine.reviewed_at
    engine.manual_halt = True
    engine.halted = True
    engine.trigger_reasons = ["manual-halt"]
    engine.resume(now_ts=now + 10)
    assert engine.review_note == "initial owner review"
    assert engine.reviewed_at == pytest.approx(reviewed_at)


def test_risk_state_exposes_tier_timestamps_and_review_metadata(monkeypatch):
    import main

    engine = RiskEngine(RiskConfig(equity=100_000))
    now = time.time()
    engine.risk_tier = 2
    engine.last_risk_tier_drop_at = now - 10
    engine.weekly_halt_at = now - 20
    engine.consecutive_floor = now - 30
    engine.resumed_at = now - 40
    engine.review_note = "reviewed"
    engine.reviewed_at = now - 50

    class Broker:
        def refresh_risk_triggers(self):
            return {"basis": "test"}

    async def no_fx(_symbol):
        return None

    monkeypatch.setattr(main, "risk", engine)
    monkeypatch.setattr(main, "_live_equity", lambda: (100_000.0, 100_000.0))
    monkeypatch.setattr(main, "_fx", no_fx)
    monkeypatch.setattr(main, "get_broker", lambda *args, **kwargs: Broker())
    state = run(main.risk_state())
    assert state["riskTier"] == 2
    assert state["caps"]["riskTier"] == 2
    assert state["effectiveRiskPct"] == pytest.approx(0.375)
    assert state["lastRiskTierDropAt"] == pytest.approx(now - 10)
    assert state["weeklyHaltAt"] == pytest.approx(now - 20)
    assert state["consecutiveFloor"] == pytest.approx(now - 30)
    assert state["resumedAt"] == pytest.approx(now - 40)
    assert state["reviewNoteRecorded"] is True
    assert state["reviewedAt"] == pytest.approx(now - 50)


def test_risk_tier_ladder_has_a_safe_floor():
    engine = RiskEngine(RiskConfig(equity=100_000))
    values = [engine.effective_risk_pct]
    for i in range(5):
        engine.drop_risk_tier(i + 1)
        values.append(engine.effective_risk_pct)
    assert values == pytest.approx([0.75, 0.5625, 0.375, 0.25, 0.25, 0.25])
    assert engine.risk_tier == 3


def test_resume_handler_enforces_weekly_note(tmp_path, monkeypatch):
    class Request:
        def __init__(self, payload):
            self.payload = payload

        async def json(self):
            return self.payload

    async def no_notify(*_args, **_kwargs):
        return {"sent": False}

    broker = _broker(tmp_path, monkeypatch)
    now = datetime(2026, 11, 4, 12, tzinfo=UTC).timestamp()
    broker.risk.triggers(0, -6, 0, now_ts=now)
    monkeypatch.setattr(main, "risk", broker.risk)
    monkeypatch.setattr(main, "get_broker", lambda *args, **kwargs: broker)
    monkeypatch.setattr(main, "audit", lambda *args, **kwargs: 1)
    monkeypatch.setattr(main.notify, "send", no_notify, raising=False)

    refused = run(main.paper_resume(Request({})))
    assert isinstance(refused, JSONResponse)
    assert refused.status_code == 400
    assert broker.risk.weekly_halt is True

    accepted = run(main.paper_resume(Request({"review_note": "owner reviewed"})))
    assert accepted["review_note_recorded"] is True
    assert broker.risk.weekly_halt is False
    assert broker.risk.review_note == "owner reviewed"


def test_reviewed_resume_baseline_survives_restart_and_only_new_mark_moves_count(tmp_path, monkeypatch):
    now = time.time()
    broker = _broker(tmp_path, monkeypatch)
    broker.positions = {
        "open": _position("open", now - 100, state="OPEN", price=100, qty=1000, last=80)
    }
    broker.cash = 0.0
    broker.equity = 80_000
    armed = broker.refresh_risk_triggers(now)
    assert armed["daily_pnl_pct"] == pytest.approx(-25.0)
    assert broker.risk.halted is True

    resumed_at = now + 1
    broker.risk.resume("owner reviewed open leg", now_ts=resumed_at)
    broker.capture_resume_baseline(now_ts=resumed_at)
    broker.save()

    resumed = broker.refresh_risk_triggers(resumed_at + 1)
    assert resumed["unrealized_pnl_usd"] == pytest.approx(-20_000)
    assert resumed["risk_unrealized_pnl_usd"] == pytest.approx(0.0)
    assert resumed["daily_pnl_pct"] == pytest.approx(0.0)
    assert resumed["latched_reasons"] == []
    assert broker.risk.halted is False

    restored = _broker(tmp_path, monkeypatch)
    assert restored.risk_resume_baselines["open"]["pnl_usd"] == pytest.approx(-20_000)
    assert restored.refresh_risk_triggers(resumed_at + 2)["latched_reasons"] == []

    # A new adverse mark is a new observation, not immunity for the old leg.
    restored.positions["open"].last_price = 70
    restored.equity = 70_000
    later = restored.refresh_risk_triggers(resumed_at + 3)
    assert later["risk_unrealized_pnl_usd"] == pytest.approx(-10_000)
    assert "daily-loss-halt" in later["latched_reasons"]
    assert "weekly-loss-halt" in later["latched_reasons"]


def test_partial_and_final_exits_after_resume_do_not_double_count_baseline(tmp_path, monkeypatch):
    monkeypatch.setattr(paper_trading, "FEE_PCT", 0.0)
    now = time.time()
    broker = _broker(tmp_path, monkeypatch, RiskConfig(
        equity=100_000, daily_loss_pct=100, weekly_loss_pct=100))
    broker.positions = {
        "open": _position("open", now - 100, state="OPEN", price=100, qty=1000, last=80)
    }
    broker.cash = 0.0
    broker.equity = 80_000
    broker.risk.resume("owner reviewed partial exits", now_ts=now)
    broker.capture_resume_baseline(now_ts=now)

    pos = broker.positions["open"]
    pos.last_price = 70

    async def half_book(_symbol, _side, _qty):
        return 70.0, 500.0

    monkeypatch.setattr(broker, "_execution_price", half_book)
    run(broker._close("open", "manual-flat"))
    partial = next(e for e in broker.orders if e.kind == "partial")
    assert partial.extra["pnl"] == pytest.approx(-15_000)
    assert partial.extra["risk_resume_baseline_pnl"] == pytest.approx(-10_000)
    assert partial.extra["risk_pnl"] == pytest.approx(-5_000)
    state = broker.refresh_risk_triggers(now + 1)
    assert state["risk_realized_daily_pnl_usd"] == pytest.approx(-5_000)
    assert state["risk_unrealized_pnl_usd"] == pytest.approx(-5_000)

    pos.last_price = 60

    async def remaining_book(_symbol, _side, _qty):
        return 60.0, 500.0

    monkeypatch.setattr(broker, "_execution_price", remaining_book)
    run(broker._close("open", "manual-flat"))
    close = next(e for e in broker.orders if e.kind == "close")
    assert close.extra["risk_pnl"] == pytest.approx(-10_000)
    final = broker.refresh_risk_triggers(now + 2)
    # Raw PnL moved from -20,000 at resume to -35,000 at the final exit;
    # exactly the -15,000 post-resume delta is counted, not -35,000 again.
    assert final["realized_daily_pnl_usd"] == pytest.approx(-35_000)
    assert final["risk_realized_daily_pnl_usd"] == pytest.approx(-15_000)
    assert final["risk_unrealized_pnl_usd"] == pytest.approx(0.0)


def test_automatic_halt_persists_and_reviewed_resume_survives_restart(tmp_path, monkeypatch):
    """The disk, not just the live engine, owns the automatic safety latch."""
    now = time.time()
    broker = _broker(tmp_path, monkeypatch)
    broker.positions = {f"p{i}": _position(f"p{i}", now - 100 + i) for i in range(3)}

    armed = broker.refresh_risk_triggers(now)
    assert armed["consecutive_sl"] == 3
    assert broker.risk.halted is True
    assert broker.halted is False  # automatic, not an operator manual latch
    disk = json.loads(paper_trading.STATE_FILE.read_text(encoding="utf-8"))
    assert disk["halted"] is True
    assert disk["halt_reasons"] == ["consecutive-stop-halt"]
    assert disk["manual_halt"] is False
    assert disk["consecutive_cooldown_until"] > now

    restored = _broker(tmp_path, monkeypatch)
    assert restored.halted is False
    assert restored.risk.halted is True
    assert restored.risk.trigger_reasons == ["consecutive-stop-halt"]
    assert restored.risk.consecutive_cooldown_until > now
    assert restored.risk.risk_tier == 1

    # A reviewed resume is a transaction with the broker baseline, and the
    # release must still be in force after another process/restart reads disk.
    resumed_at = now + 1
    restored.risk.resume("reviewed automatic halt", now_ts=resumed_at)
    restored.capture_resume_baseline(now_ts=resumed_at)
    restored.save()
    resumed_disk = json.loads(paper_trading.STATE_FILE.read_text(encoding="utf-8"))
    assert resumed_disk["halted"] is False
    assert resumed_disk["resumed_at"] == pytest.approx(resumed_at)

    again = _broker(tmp_path, monkeypatch)
    later = again.refresh_risk_triggers(now + 60)
    assert later["consecutive_sl"] == 0
    assert later["latched_reasons"] == []
    assert again.halted is False
    assert again.risk.halted is False
