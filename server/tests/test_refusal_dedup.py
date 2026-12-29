# mypy: check_untyped_defs = False
"""3.3.5 — one refusal row per candle per code, not one per tick.

Production, 2026-12-29: a single stale candidate wrote 82 `queue-signal-expired`
rows across 82 minutes, and a 19-minute armed window turned 8 real decisions
into 119 journal rows. The orders page showed the row count, so "many signals
rejected" was really "one signal looked at many times".
"""
from __future__ import annotations

import pytest

import main


@pytest.fixture(autouse=True)
def clean_seen(monkeypatch):
    monkeypatch.setattr(main, "_REFUSAL_AUDIT_SEEN", {})
    main._cached.setdefault("signals_bars", {})["15m"] = {"TESTUSDT": 1_700_000_100}
    yield


@pytest.fixture()
def rows(monkeypatch):
    written: list[dict] = []

    def fake_audit(action, *, actor="api", result="ok", detail=None, request=None):
        written.append({"action": action, "actor": actor, "result": result, "detail": detail or {}})
        return len(written)

    monkeypatch.setattr(main, "audit", fake_audit)
    return written


def test_repeat_inside_one_candle_is_suppressed(rows):
    assert main._audit_refusal_once("paper.order.auto-approve", "auto-approve",
                                    "TESTUSDT", "15m", "queue-signal-expired") is True
    for _ in range(19):
        assert main._audit_refusal_once("paper.order.auto-approve", "auto-approve",
                                        "TESTUSDT", "15m", "queue-signal-expired") is False
    assert len(rows) == 1
    assert rows[0]["result"] == "blocked"
    assert rows[0]["detail"]["reason"] == "queue-signal-expired"
    assert "suppressed_repeats" not in rows[0]["detail"]


def test_the_live_prices_in_a_reason_do_not_make_it_a_new_row(rows):
    """The reason carries the fill price, so bucketing must ignore it."""
    a = "execution-fill-past-tp1: buy entry=312.0, stop=296.1, tp1=308.9, tp2=313.6"
    b = "execution-fill-past-tp1: buy entry=313.4, stop=296.1, tp1=308.9, tp2=313.6"
    assert main._audit_refusal_once("paper.order.auto-approve", "a", "TESTUSDT", "15m", a)
    assert not main._audit_refusal_once("paper.order.auto-approve", "a", "TESTUSDT", "15m", b)
    assert len(rows) == 1


def test_a_new_candle_gets_its_own_row(rows, monkeypatch):
    assert main._audit_refusal_once("paper.order.auto-approve", "a", "TESTUSDT", "15m", "queue-signal-expired")
    monkeypatch.setitem(main._cached["signals_bars"]["15m"], "TESTUSDT", 1_700_001_000)
    assert main._audit_refusal_once("paper.order.auto-approve", "a", "TESTUSDT", "15m", "queue-signal-expired")
    assert len(rows) == 2


def test_a_different_code_gets_its_own_row(rows):
    assert main._audit_refusal_once("paper.order.auto-approve", "a", "TESTUSDT", "15m", "queue-signal-expired")
    assert main._audit_refusal_once("paper.order.auto-approve", "a", "TESTUSDT", "15m", "queue-price-moved")
    assert len(rows) == 2


def test_a_different_symbol_gets_its_own_row(rows):
    assert main._audit_refusal_once("paper.order.auto-approve", "a", "TESTUSDT", "15m", "queue-signal-expired")
    assert main._audit_refusal_once("paper.order.auto-approve", "a", "OTHERUSDT", "15m", "queue-signal-expired")
    assert len(rows) == 2


def test_suppression_is_counted_not_lost(rows, monkeypatch):
    """The row that survives says how many ticks agreed with it."""
    main._REFUSAL_AUDIT_SEEN[("TESTUSDT", "15m", "queue-signal-expired", 1_700_000_100)] = [0.0, 7.0]
    monkeypatch.setattr(main, "time", type("T", (), {"time": staticmethod(lambda: 1e9)}))
    assert main._audit_refusal_once("paper.order.auto-approve", "a", "TESTUSDT", "15m", "queue-signal-expired")
    assert rows[0]["detail"]["suppressed_repeats"] == 7


def test_state_stays_bounded(rows, monkeypatch):
    """A long session must not grow a dictionary without end."""
    for i in range(600):
        main._REFUSAL_AUDIT_SEEN[(f"SYM{i}", "15m", "code", 1)] = [0.0, 0.0]
    monkeypatch.setattr(main, "time", type("T", (), {"time": staticmethod(lambda: 1e9)}))
    main._audit_refusal_once("paper.order.auto-approve", "a", "TESTUSDT", "15m", "queue-signal-expired")
    assert len(main._REFUSAL_AUDIT_SEEN) < 600
