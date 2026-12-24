"""Auto-approval of the Manual Trading Desk approval queue.

The feature's whole promise fits in one sentence: *with the switch OFF,
nothing is placed without a human; with the switch ON (paper), a qualifying
queue row goes through exactly the path the Approve button takes.* The tests
pin both halves — the default and the disappearing shortcuts.
"""

from __future__ import annotations

import asyncio
import types

import pytest

import auto_approve
from auto_approve import AutoApproveStore


# ------------------------------- the store ------------------------------- #
def test_the_switch_defaults_off():
    store = AutoApproveStore()
    assert store.default == "off"
    assert store.armed() is False
    assert store.mode_for("BTCIRT") == "off"


def test_normalise_rejects_unknown_modes():
    with pytest.raises(ValueError):
        auto_approve.normalise("live")
    with pytest.raises(ValueError):
        auto_approve.normalise("always")
    assert auto_approve.normalise("PAPER ") == "paper"


def test_round_trip_preserves_the_switch_and_the_overrides():
    store = AutoApproveStore()
    store.set_default("paper", now=1000.0)
    store.set_symbol("btcIRT", "off", now=1001.0)
    store.set_symbol("ETHIRT", "paper", now=1002.0)
    again = AutoApproveStore()
    again.load(store.to_json())
    assert again.default == "paper"
    assert again.symbols == {"BTCIRT": "off", "ETHIRT": "paper"}
    assert again.mode_for("BTCIRT") == "off"     # per-symbol override wins
    assert again.mode_for("TONIRT") == "paper"   # falls back to the default
    # enabling a per-symbol override refreshes the "last enabled at" stamp
    assert again.enabled_at == 1002.0


def test_clearing_an_override_restores_the_default():
    store = AutoApproveStore()
    store.set_default("paper", now=1000.0)
    store.set_symbol("BTCIRT", "off", now=1001.0)
    assert store.set_symbol("BTCIRT", None, now=1002.0) is None
    assert store.mode_for("BTCIRT") == "paper"


def test_a_corrupt_snapshot_fails_closed():
    store = AutoApproveStore()
    store.load({"default": "live", "symbols": {"OKIRT": "sideways"}, "enabled_at": "x"})
    assert store.default == "off"
    assert store.symbols == {}


# ------------------------------- the tick -------------------------------- #
def _snap(symbol):
    return {
        "symbol": symbol,
        "direction": "LONG",
        "composite": 72.0,
        "lastClose": 70_000.0,
        "risk": {"atr": 900.0},
    }


class _FakeBroker:
    def __init__(self):
        self.positions = {}

    def refresh_risk_triggers(self, *_a, **_kw):
        return {}


@pytest.fixture()
def wired(monkeypatch):
    import main

    store = AutoApproveStore()  # fresh; OFF by default
    monkeypatch.setattr(main, "AUTO_APPROVE", store)
    monkeypatch.setattr("main._AUTO_APPROVE_LOADED", [True])
    monkeypatch.setattr("main._AUTO_APPROVE_STATE", {
        "last_tick_at": None, "considered": 0, "placed": 0,
        "refused": 0, "last_error": None, "last_symbol": None, "last_action": "off",
    })
    monkeypatch.setattr("main._AUTO_APPROVE_LAST", {})
    broker = _FakeBroker()
    monkeypatch.setattr(main, "get_broker", lambda *a, **k: broker)
    # Two LONGs and one SHORT; the SHORT must never be a candidate.
    monkeypatch.setattr(main, "_cached", {"signals_by_tf": {"15m": {
        "BTCIRT": _snap("BTCIRT"),
        "ETHIRT": _snap("ETHIRT"),
        "XMRIRT": {**_snap("XMRIRT"), "direction": "SHORT"},
    }}})
    monkeypatch.setattr(main, "_queue_context", lambda sym, tf, side="buy": {
        "ok": True, "symbol": sym, "tf": tf, "signal_key": "key-" + sym,
        "scan_age_s": 30.0, "max_scan_age_s": 300.0, "stale": False,
    })
    monkeypatch.setattr(main, "EXEC_MODE", types.SimpleNamespace(mode_for=lambda sym: "semi"))
    monkeypatch.setattr(main, "_live_equity", lambda: (100_000.0, 100_000.0))

    class _Usd:
        def __init__(self, v): self.v = v
        def to_irt(self, rate): return types.SimpleNamespace(amount=self.v * rate)

    monkeypatch.setattr(main, "usd", lambda v: _Usd(float(v)))

    async def fake_fx(sym):
        return 800_000.0

    monkeypatch.setattr(main, "_fx", fake_fx)
    plan = types.SimpleNamespace(
        blocked=False, size_quote=4_000_000_000.0, entry=70_000.0,
        stop=66_000.0, tp1=74_000.0, tp2=78_000.0, warnings=[],
    )
    monkeypatch.setattr(
        main.risk, "evaluate",
        lambda *a, **k: plan,
    )
    calls = []

    async def fake_impl(body):
        calls.append(body)
        return {"ok": True, "position": {"symbol": body["symbol"]}}

    monkeypatch.setattr(main, "_paper_order_impl", fake_impl)
    audits = []
    monkeypatch.setattr(main, "audit", lambda action, **kw: audits.append((action, kw)))
    return types.SimpleNamespace(main=main, store=store, calls=calls, audits=audits)


def test_with_the_switch_off_nothing_is_placed(wired):
    out = asyncio.run(wired.main.auto_approve_tick("15m"))
    assert out["armed"] is False
    assert wired.calls == []


def test_with_the_switch_on_the_button_is_pressed_through_the_same_route(wired):
    wired.store.set_default("paper", now=1000.0)
    out = asyncio.run(wired.main.auto_approve_tick("15m"))
    assert out["placed"] == 2, out
    assert {c["symbol"] for c in wired.calls} == {"BTCIRT", "ETHIRT"}
    for body in wired.calls:
        assert body["source"] == "QUEUE"
        assert body["approval"] == {"tf": "15m", "signal_key": "key-" + body["symbol"]}
        assert body["side"] == "buy"
    assert any(a[0] == "paper.order.auto-approve" and a[1]["result"] == "ok"
               for a in wired.audits)


def test_a_symbol_flip_to_manual_excludes_it_from_auto_approval(wired):
    wired.store.set_default("paper", now=1000.0)
    wired.main.EXEC_MODE = types.SimpleNamespace(
        mode_for=lambda sym: "manual" if sym == "ETHIRT" else "semi")
    asyncio.run(wired.main.auto_approve_tick("15m"))
    assert [c["symbol"] for c in wired.calls] == ["BTCIRT"]


def test_a_per_symbol_off_overrides_an_armed_default(wired):
    wired.store.set_default("paper", now=1000.0)
    wired.store.set_symbol("BTCIRT", "off", now=1001.0)
    asyncio.run(wired.main.auto_approve_tick("15m"))
    assert [c["symbol"] for c in wired.calls] == ["ETHIRT"]


def test_a_signal_below_the_composite_floor_is_never_a_candidate(wired):
    """Admission floor (queue_policy.MIN_COMPOSITE): amber/red composites are
    not candidates no other filter would catch."""
    wired.store.set_default("paper", now=1000.0)
    wired.main._cached["signals_by_tf"]["15m"]["ETHIRT"]["composite"] = 40.0
    out = asyncio.run(wired.main.auto_approve_tick("15m"))
    assert [c["symbol"] for c in wired.calls] == ["BTCIRT"]
    assert out["considered"] == 1, out


def test_a_stale_plan_refuses_before_the_order_path(wired):
    wired.store.set_default("paper", now=1000.0)
    wired.main._queue_context = lambda sym, tf, side="buy": {
        "ok": False, "blocked": True, "error": "queue-signal-stale",
    }
    out = asyncio.run(wired.main.auto_approve_tick("15m"))
    assert out["placed"] == 0
    assert wired.calls == []
    assert all(r["reason"] == "queue-signal-stale" for r in out["refused"])


def test_a_scan_older_than_the_hard_ceiling_refuses(wired):
    wired.store.set_default("paper", now=1000.0)
    wired.main._queue_context = lambda sym, tf, side="buy": {
        "ok": True, "symbol": sym, "tf": tf, "signal_key": "k",
        "scan_age_s": 301.0, "max_scan_age_s": 600.0, "stale": False,
    }
    out = asyncio.run(wired.main.auto_approve_tick("15m"))
    assert wired.calls == []
    assert {r["reason"] for r in out["refused"]} == {"scan-too-old"}


def test_an_ambiguous_submission_is_never_auto_retried(wired):
    wired.store.set_default("paper", now=1000.0)

    async def unknown(body):
        return {"ok": False, "outcome_unknown": True}

    wired.main._paper_order_impl = unknown
    out = asyncio.run(wired.main.auto_approve_tick("15m"))
    assert out["placed"] == 0
    assert {r["reason"] for r in out["refused"]} == {"submission-outcome-unknown"}


def test_the_cooldown_stops_hammering_the_same_candle(wired):
    wired.store.set_default("paper", now=1000.0)
    asyncio.run(wired.main.auto_approve_tick("15m"))
    asyncio.run(wired.main.auto_approve_tick("15m"))
    assert len(wired.calls) == 2  # not 4


def test_an_operator_refusal_from_the_order_path_is_reported(wired):
    wired.store.set_default("paper", now=1000.0)

    async def declined(body):
        return {"ok": False, "error": "exec-concurrency-cap"}

    wired.main._paper_order_impl = declined
    out = asyncio.run(wired.main.auto_approve_tick("15m"))
    assert {r["reason"] for r in out["refused"]} == {"exec-concurrency-cap"}
