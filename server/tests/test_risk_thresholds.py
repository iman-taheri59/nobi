# mypy: check_untyped_defs = False
"""Kill-switch thresholds are config, not literals scattered in RiskEngine."""
from __future__ import annotations

import pytest

from risk_engine import RiskConfig, RiskEngine


def test_defaults_match_the_documented_policy():
    cfg = RiskConfig(equity=100_000)
    assert cfg.daily_loss_pct == 3.0
    assert cfg.weekly_loss_pct == 6.0
    assert cfg.consecutive_sl == 3


def test_triggers_read_the_configured_thresholds():
    engine = RiskEngine(RiskConfig(equity=100_000, daily_loss_pct=1.0,
                                   weekly_loss_pct=2.0, consecutive_sl=2))
    assert engine.triggers(-1.0, 0.0, 0) == ["daily-loss-halt"]
    engine = RiskEngine(RiskConfig(equity=100_000, daily_loss_pct=1.0,
                                   weekly_loss_pct=2.0, consecutive_sl=2))
    assert engine.triggers(0.0, -2.0, 0) == ["weekly-loss-halt"]
    engine = RiskEngine(RiskConfig(equity=100_000, daily_loss_pct=1.0,
                                   weekly_loss_pct=2.0, consecutive_sl=2))
    assert engine.triggers(0.0, 0.0, 2) == ["consecutive-stop-halt"]


def test_default_boundaries_are_unchanged():
    """The config fields must not move the documented -3 / -6 / 3 behaviour."""
    engine = RiskEngine(RiskConfig(equity=100_000))
    assert engine.triggers(-2.99, 0.0, 2) == []
    assert engine.triggers(-3.0, 0.0, 3) == [
        "daily-loss-halt", "consecutive-stop-halt"
    ]
    assert engine.triggers(0.0, -6.0, 0) == ["weekly-loss-halt"]


def test_the_direct_evaluate_latch_uses_the_configured_daily_threshold():
    engine = RiskEngine(RiskConfig(equity=100_000, daily_loss_pct=1.0))
    engine.daily_pnl = -1.0
    plan = engine.evaluate("BTCUSDT", "buy", 100.0, 2.0, "15m", equity_quote=100_000.0,
                           preview=True)
    assert plan.blocked and "daily-loss-halt" in plan.warnings


def test_env_overrides_the_thresholds(monkeypatch):
    import main

    monkeypatch.setenv("NBX_DAILY_LOSS_PCT", "1.5")
    monkeypatch.setenv("NBX_WEEKLY_LOSS_PCT", "4")
    monkeypatch.setenv("NBX_CONSECUTIVE_SL", "2")
    cfg = main.risk_config_from_env()
    assert cfg.daily_loss_pct == pytest.approx(1.5)
    assert cfg.weekly_loss_pct == pytest.approx(4.0)
    assert cfg.consecutive_sl == 2


def test_bad_env_keeps_the_default_and_says_so(monkeypatch, caplog):
    import logging

    import main

    monkeypatch.setenv("NBX_DAILY_LOSS_PCT", "not-a-number")
    with caplog.at_level(logging.WARNING):
        cfg = main.risk_config_from_env()
    assert cfg.daily_loss_pct == 3.0
    assert any("NBX_DAILY_LOSS_PCT" in r.getMessage() for r in caplog.records)
