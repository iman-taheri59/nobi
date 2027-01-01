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


@pytest.fixture()
def refresh_wired(wired, monkeypatch):
    """A real queue context with a stale scan but a still-valid closed bar."""
    main = wired.main
    step = main.queue_policy.TF_SECONDS["15m"]
    base = 1_700_000_000 - (1_700_000_000 % step)
    clock = [base + 1000]
    pool = main._cached["signals_by_tf"]["15m"]
    cache = {
        "signals_by_tf": {"15m": pool},
        "signals_ts": {"15m": clock[0] - 400},
        "signals_bars": {"15m": dict.fromkeys(pool, base)},
    }
    monkeypatch.setattr(main, "_cached", cache)
    monkeypatch.setattr(main.time, "time", lambda: clock[0])
    monkeypatch.setattr(main, "_AUTO_APPROVE_REFRESH_INFLIGHT", {})
    monkeypatch.setattr(main, "_AUTO_APPROVE_REFRESH_ATTEMPTED", {})
    monkeypatch.setattr(main, "AUTO_APPROVE_REFRESH_RETRY_S", 60.0)
    for name, value in (("halted", False), ("trigger_reasons", []), ("manual_halt", False)):
        monkeypatch.setattr(main.risk, name, value, raising=False)

    def queue_context(symbol, tf, side="buy"):
        snap = (cache["signals_by_tf"].get(tf) or {}).get(symbol)
        bar = (cache["signals_bars"].get(tf) or {}).get(symbol)
        scanned_at = cache["signals_ts"].get(tf)
        return main.queue_policy.describe(
            symbol, tf, snap, bar, scanned_at=scanned_at,
            max_scan_age=main.QUEUE_SCAN_MAX_AGE_S, now=clock[0],
        )

    monkeypatch.setattr(main, "_queue_context", queue_context)
    refresh_calls = []

    async def fake_rescan(tf):
        refresh_calls.append(tf)
        cache["signals_ts"][tf] = clock[0]

    monkeypatch.setattr(main, "rescan", fake_rescan)
    wired.store.set_default("paper", now=clock[0])
    return types.SimpleNamespace(
        main=main, store=wired.store, calls=wired.calls, audits=wired.audits,
        clock=clock, bar=base, cache=cache, refresh_calls=refresh_calls,
        monkeypatch=monkeypatch,
    )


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


def test_the_auto_approve_order_is_a_limit_at_the_plan_entry(wired):
    """The auto-approve loop places a limit at the plan entry, not a market
    walk: the measured round-trip cost is dominated by book impact, and a
    limit pays the spread only when the book crosses it."""
    wired.store.set_default("paper", now=1000.0)
    asyncio.run(wired.main.auto_approve_tick("15m"))
    for body in wired.calls:
        assert body["limit_price"] == 70_000.0   # the plan entry from the fake plan
        assert "price" not in body                # caller price stays refused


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


def test_a_signal_below_the_atr_floor_is_never_a_candidate(wired, monkeypatch):
    """Admission floor (queue_policy.MIN_ATR_PCT): a quiet market cannot
    carry its round-trip cost, whatever its composite."""
    import importlib

    import queue_policy as qp
    monkeypatch.setenv("NBX_MIN_ATR_PCT", "2.0")
    importlib.reload(qp)
    try:
        wired.store.set_default("paper", now=1000.0)
        # _snap has atr=900 on lastClose=70000 -> 1.2857% < 2.0%.
        out = asyncio.run(wired.main.auto_approve_tick("15m"))
        assert wired.calls == []
        assert out["considered"] == 0, out
    finally:
        monkeypatch.delenv("NBX_MIN_ATR_PCT", raising=False)
        importlib.reload(qp)


def test_a_signal_above_the_atr_floor_is_still_a_candidate(wired, monkeypatch):
    """The ATR floor filters, it does not block: a volatile signal still passes."""
    import importlib

    import queue_policy as qp
    monkeypatch.setenv("NBX_MIN_ATR_PCT", "1.0")
    importlib.reload(qp)
    try:
        wired.store.set_default("paper", now=1000.0)
        # _snap has atr=900 on lastClose=70000 -> 1.2857% >= 1.0%.
        out = asyncio.run(wired.main.auto_approve_tick("15m"))
        assert out["placed"] == 2, out
        assert {c["symbol"] for c in wired.calls} == {"BTCIRT", "ETHIRT"}
    finally:
        monkeypatch.delenv("NBX_MIN_ATR_PCT", raising=False)
        importlib.reload(qp)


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


def test_stale_valid_scan_is_refreshed_before_auto_approval(refresh_wired):
    w = refresh_wired
    out = asyncio.run(w.main.auto_approve_tick("15m"))
    assert out["scan_refresh"] == "refreshed"
    assert w.refresh_calls == ["15m"]
    assert out["placed"] == 2, out
    assert len(w.calls) == 2


def test_expired_bar_is_not_refreshed_or_approved(refresh_wired):
    w = refresh_wired
    w.clock[0] = w.bar + w.main.queue_policy.TF_SECONDS["15m"] * 2
    out = asyncio.run(w.main.auto_approve_tick("15m"))
    assert out["scan_refresh"] == "not-needed"
    assert w.refresh_calls == []
    assert out["placed"] == 0
    assert {r["reason"] for r in out["refused"]} == {"queue-signal-expired"}
    assert w.calls == []


def test_refresh_cannot_extend_an_expired_bar(refresh_wired):
    w = refresh_wired

    async def advancing_rescan(tf):
        w.refresh_calls.append(tf)
        w.clock[0] = w.bar + w.main.queue_policy.TF_SECONDS["15m"] * 2
        w.cache["signals_ts"]["15m"] = w.clock[0]

    w.monkeypatch.setattr(w.main, "rescan", advancing_rescan)
    out = asyncio.run(w.main.auto_approve_tick("15m"))
    assert w.refresh_calls == ["15m"]
    assert out["placed"] == 0
    assert {r["reason"] for r in out["refused"]} == {"queue-signal-expired"}
    assert w.calls == []


def test_risk_halt_skips_refresh_and_fx_io(refresh_wired):
    w = refresh_wired
    # Keep the scan fresh so the risk gate, rather than scan freshness, is the
    # refusal under test.  A halted account must not even fetch an FX rate.
    w.cache["signals_ts"]["15m"] = w.clock[0] - 30
    w.main.risk.halted = True
    w.main.risk.trigger_reasons = ["consecutive-stop-halt"]

    async def forbidden_fx(_symbol):
        raise AssertionError("FX I/O reached after the kill switch armed")

    w.monkeypatch.setattr(w.main, "_fx", forbidden_fx)
    out = asyncio.run(w.main.auto_approve_tick("15m"))
    assert out["scan_refresh"] == "risk-halted"
    assert w.refresh_calls == []
    assert out["placed"] == 0
    assert {r["reason"] for r in out["refused"]} == {
        "kill-switch-armed,consecutive-stop-halt"
    }
    assert w.calls == []


def test_failed_refresh_is_fail_closed_and_throttled(refresh_wired):
    w = refresh_wired
    attempts = []

    async def failed_rescan(tf):
        attempts.append(tf)
        raise RuntimeError("offline upstream failure")

    w.monkeypatch.setattr(w.main, "rescan", failed_rescan)
    first = asyncio.run(w.main.auto_approve_tick("15m"))
    second = asyncio.run(w.main.auto_approve_tick("15m"))
    assert first["scan_refresh"] == "failed"
    assert second["scan_refresh"] == "throttled"
    assert attempts == ["15m"]
    assert first["placed"] == second["placed"] == 0
    assert {r["reason"] for r in first["refused"]} == {"scan-too-old"}
    assert {r["reason"] for r in second["refused"]} == {"scan-too-old"}
    assert w.calls == []


def test_concurrent_refresh_callers_share_one_scan(refresh_wired):
    w = refresh_wired

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_rescan(tf):
            w.refresh_calls.append(tf)
            started.set()
            await release.wait()
            w.cache["signals_ts"]["15m"] = w.clock[0]

        w.monkeypatch.setattr(w.main, "rescan", slow_rescan)
        candidates = [w.cache["signals_by_tf"]["15m"]["BTCIRT"]]
        first = asyncio.create_task(
            w.main._refresh_auto_approve_signals("15m", candidates, w.clock[0])
        )
        await started.wait()
        second = asyncio.create_task(
            w.main._refresh_auto_approve_signals("15m", candidates, w.clock[0])
        )
        await asyncio.sleep(0)
        release.set()
        statuses = await asyncio.gather(first, second)
        assert sorted(statuses) == ["coalesced", "refreshed"]

    asyncio.run(scenario())
    assert w.refresh_calls == ["15m"]


# ------------- 3.3.1: the ceiling follows the cadence it must cover ------------- #
def test_the_scan_age_ceiling_covers_the_bar_aligned_scan_period(monkeypatch):
    """300 s against a bar-aligned 15m loop = the last two thirds of every
    cycle refused. The ceiling must therefore be derived from the cadence:
    production evidence was 3 996 `scan-too-old` out of 6 344 refusals."""
    import main

    monkeypatch.setenv("NBX_SCAN_LOOP_S", "300")
    monkeypatch.setenv("NBX_SCAN_LOOP_TF", "15m")
    monkeypatch.delenv("NBX_QUEUE_SCAN_MAX_AGE_S", raising=False)
    ceiling = main.scan_age_ceiling()
    assert ceiling >= 900, ceiling                      # one full 15m period
    assert ceiling > main.SIGNALS_TTL_S
    # ... and it is one number, not a second opinion: the queue reads this.
    assert main.QUEUE_SCAN_MAX_AGE_S >= main.SIGNALS_TTL_S


def test_a_scan_loop_that_is_off_keeps_the_documented_five_minutes(monkeypatch):
    """With `NBX_SCAN_LOOP_S=0` the only refresher is `/api/signals` itself, so
    the old 300 s calibration is still the right floor — not weakened, not
    widened."""
    import main

    monkeypatch.setenv("NBX_SCAN_LOOP_S", "0")
    monkeypatch.delenv("NBX_QUEUE_SCAN_MAX_AGE_S", raising=False)
    assert main.scan_age_ceiling() == 300.0


def test_an_explicit_ceiling_can_only_raise_the_derived_one(monkeypatch):
    import main

    monkeypatch.setenv("NBX_SCAN_LOOP_S", "300")
    monkeypatch.setenv("NBX_SCAN_LOOP_TF", "15m")
    monkeypatch.setenv("NBX_QUEUE_SCAN_MAX_AGE_S", "7200")
    assert main.scan_age_ceiling() == 7200.0
    monkeypatch.setenv("NBX_QUEUE_SCAN_MAX_AGE_S", "10")   # below the cadence
    assert main.scan_age_ceiling() >= 900


def test_a_plan_older_than_five_minutes_is_still_approvable_when_the_cadence_is_15m(
    wired, monkeypatch,
):
    """The refusal that produced 63 % of production noise: age 700 s on a 15m
    loop is *inside* one scan period, so it must not be `scan-too-old`."""
    monkeypatch.setattr(wired.main, "QUEUE_SCAN_MAX_AGE_S", 1040.0)
    wired.store.set_default("paper", now=1000.0)
    wired.main._queue_context = lambda sym, tf, side="buy": {
        "ok": True, "symbol": sym, "tf": tf, "signal_key": "key-" + sym,
        "scan_age_s": 700.0, "max_scan_age_s": 1040.0, "stale": False,
    }
    out = asyncio.run(wired.main.auto_approve_tick("15m"))
    assert out["placed"] == 2, out
    assert out["refused"] == []


def test_one_expired_candidate_does_not_starve_the_wholesale_refresh(refresh_wired):
    """A refresh used to be all-or-nothing: one expired bar cancelled it for
    every candidate, so the merely-stale rows were refused as well."""
    w = refresh_wired
    step = w.main.queue_policy.TF_SECONDS["15m"]
    pool = w.cache["signals_by_tf"]["15m"]
    pool["SOLIRT"] = {**_snap("SOLIRT")}
    w.cache["signals_bars"]["15m"]["SOLIRT"] = w.bar - 2 * step   # expired
    out = asyncio.run(w.main.auto_approve_tick("15m"))
    assert out["scan_refresh"] == "refreshed", out
    assert w.refresh_calls == ["15m"]
    assert out["placed"] == 2, out
    assert {r["symbol"] for r in out["refused"]} == {"SOLIRT"}
    assert {r["reason"] for r in out["refused"]} == {"queue-signal-expired"}


def test_an_armed_kill_switch_writes_one_row_not_one_per_candidate(refresh_wired):
    """2 173 identical `kill-switch-armed` rows in 24 h on capoy.ir came from
    one global condition being journaled once per symbol, per minute."""
    w = refresh_wired
    w.cache["signals_ts"]["15m"] = w.clock[0] - 30
    w.monkeypatch.setattr(w.main, "_AUTO_APPROVE_HALT_AUDIT_AT", {})
    w.main.risk.halted = True
    w.main.risk.trigger_reasons = ["consecutive-stop-halt"]
    first = asyncio.run(w.main.auto_approve_tick("15m"))
    rows = [a for a in w.audits if a[0] == "paper.order.auto-approve"]
    assert len(rows) == 1, rows
    detail = rows[0][1]["detail"]
    assert detail["global"] is True
    assert detail["candidates"] == ["BTCIRT", "ETHIRT"]
    assert first["placed"] == 0
    assert [r["reason"] for r in first["refused"]] == ["kill-switch-armed,consecutive-stop-halt"]
    # A second tick inside the throttle window adds nothing to the journal.
    asyncio.run(w.main.auto_approve_tick("15m"))
    assert len([a for a in w.audits if a[0] == "paper.order.auto-approve"]) == 1


def test_a_stale_scan_is_journaled_once_per_tick_not_once_per_symbol(wired):
    wired.store.set_default("paper", now=1000.0)
    wired.main._queue_context = lambda sym, tf, side="buy": {
        "ok": True, "symbol": sym, "tf": tf, "signal_key": "k",
        "scan_age_s": 5000.0, "max_scan_age_s": 1040.0, "stale": True,
        "stale_reason": "scan-too-old",
    }
    out = asyncio.run(wired.main.auto_approve_tick("15m"))
    assert out["placed"] == 0
    assert {r["reason"] for r in out["refused"]} == {"scan-too-old"}
    assert len(out["refused"]) == 2                 # the payload keeps both rows
    rows = [a for a in wired.audits if a[0] == "paper.order.auto-approve"]
    assert len(rows) == 1, rows                      # the journal keeps one
    detail = rows[0][1]["detail"]
    assert detail["count"] == 2
    assert detail["symbols"] == ["BTCIRT", "ETHIRT"]
    assert detail["ceiling_s"] == wired.main.QUEUE_SCAN_MAX_AGE_S


# ---------------------------------------------------------------------------
# 3.3.1 — the refusal histogram. `last_error` keeps only the final refusal of
# the final tick, which is how a 63 %-of-attempts code stayed invisible.
# ---------------------------------------------------------------------------

def test_every_refused_attempt_is_counted_under_its_code(wired):
    wired.store.set_default("paper", now=1000.0)
    wired.main._queue_context = lambda sym, tf, side="buy": {
        "ok": True, "symbol": sym, "tf": tf, "signal_key": "k",
        "scan_age_s": 5000.0, "max_scan_age_s": 1040.0, "stale": True,
        "stale_reason": "scan-too-old",
    }
    asyncio.run(wired.main.auto_approve_tick("15m"))
    stats = wired.main._AUTO_APPROVE_STATE
    # Two candidates, both refused for the same code: the histogram counts
    # attempts, the journal counts one row (asserted elsewhere).
    assert stats["refused_by_reason"] == {"scan-too-old": 2}, stats
    assert stats["refused"] == 2
    assert isinstance(stats["counters_since"], (int, float))
    assert stats["counters_since"] > 0


def test_a_dominant_reason_is_not_overwritten_by_a_later_one(wired):
    """The production shape: many `scan-too-old`, then one late code. The old
    `last_error` field reports only the late one, which is why the dominant
    condition could not be read from the dashboard."""
    wired.store.set_default("paper", now=1000.0)
    wired.main._queue_context = lambda sym, tf, side="buy": {
        "ok": True, "symbol": sym, "tf": tf, "signal_key": "k",
        "scan_age_s": 5000.0, "max_scan_age_s": 1040.0, "stale": True,
        "stale_reason": "scan-too-old",
    }
    asyncio.run(wired.main.auto_approve_tick("15m"))
    wired.main._queue_context = lambda sym, tf, side="buy": {
        "ok": True, "symbol": sym, "tf": tf, "signal_key": "k",
        "scan_age_s": 200.0, "max_scan_age_s": 1040.0, "stale": False,
    }
    wired.calls.clear()
    wired.main._AUTO_LAST.clear()          # let the same candle be attempted again
    asyncio.run(wired.main.auto_approve_tick("15m"))
    stats = wired.main._AUTO_APPROVE_STATE
    by_reason = stats["refused_by_reason"]
    assert by_reason.get("scan-too-old") == 2, by_reason
    # The counted history is a superset of the single "last" sentence.
    assert stats["last_error"] in by_reason or stats["last_error"] is None, stats


def test_the_histogram_is_bounded_and_keeps_the_heaviest_codes(wired):
    wired.store.set_default("off", now=1000.0)
    seeded = {f"code-{i:02d}": i + 1 for i in range(30)}
    wired.main._AUTO_APPROVE_STATE["refused_by_reason"] = dict(seeded)
    wired.main._queue_context = lambda sym, tf, side="buy": {
        "ok": True, "symbol": sym, "tf": tf, "signal_key": "k",
        "scan_age_s": 5000.0, "max_scan_age_s": 1040.0, "stale": True,
        "stale_reason": "code-00",
    }
    wired.store.set_default("paper", now=1000.0)
    asyncio.run(wired.main.auto_approve_tick("15m"))
    by_reason = wired.main._AUTO_APPROVE_STATE["refused_by_reason"]
    assert len(by_reason) <= 24, len(by_reason)
    assert "code-29" in by_reason            # the heaviest survive
    assert "code-01" not in by_reason        # the lightest are dropped first


def test_the_payload_carries_the_histogram_and_the_start_stamp(wired):
    wired.main._AUTO_APPROVE_STATE.update({
        "refused_by_reason": {"scan-too-old": 7}, "counters_since": 1234.0,
    })
    payload = wired.main._auto_approve_payload()
    assert payload["stats"]["refused_by_reason"] == {"scan-too-old": 7}
    assert payload["stats"]["counters_since"] == 1234.0
    # The counters are process-local; the payload still publishes the switch and
    # the ceiling it acts on, so a reader never has to guess either.
    assert payload["max_scan_age_s"] == wired.main.QUEUE_SCAN_MAX_AGE_S
