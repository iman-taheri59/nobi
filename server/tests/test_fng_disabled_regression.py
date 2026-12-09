# mypy: check_untyped_defs = False
"""F&G is informational only until the filter has been redesigned."""
from __future__ import annotations

import asyncio

import pytest
from test_fa_fallback_unweighted import _scan_with

import fa_engine
import main


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(fa_engine, "FA_CACHE", {})
    monkeypatch.setattr(fa_engine, "VETO_CACHE", {})
    monkeypatch.setattr(fa_engine, "_FNG_CACHE", {"ts": 0.0, "data": None, "degraded": False,
                                                   "retry_after": 0.0, "refreshing": False})
    monkeypatch.setattr(fa_engine, "_LLAMA_CACHE", {"ts": 0.0, "data": None, "degraded": False})


def compute(value, *, thin=False, premium=None):
    fa_engine.FA_CACHE.clear()
    eng = fa_engine.FAEngine()

    async def cg(_):
        return {"market_data": {"market_cap": {"usd": 1e9}, "fully_diluted_valuation": {"usd": 2e9}}}

    async def llama():
        return [{"name": "ethereum", "tvl": 5e6 if thin else 5e9}]

    async def fng():
        return None if value is None else {"fg_value": value}

    eng._cg_overview, eng._llama_protocols, eng._listen_prices = cg, llama, fng
    return asyncio.run(eng.score("ETHUSDT", usdt_premium_dev=premium))


@pytest.mark.parametrize("value", [0, 8, 15, 16, 50, 85, 100, None])
def test_fng_does_not_change_verdict_inputs(value):
    reference = compute(None)
    actual = compute(value)
    assert actual.score == reference.score
    assert actual.vetoes == reference.vetoes
    assert "extreme-fear" not in actual.vetoes
    assert "sentiment" not in actual.evidence["score_basis"]["available_components"]
    assert actual.evidence["fear_greed"] == value
    raw, _ = main.composite_score(75, 65, actual.score)
    ref, _ = main.composite_score(75, 65, reference.score)
    assert main.apply_vetoes(raw, "LONG", actual.vetoes) == main.apply_vetoes(ref, "LONG", reference.vetoes)


def test_independent_severe_and_premium_vetoes_remain():
    result = compute(8, thin=True, premium=0.05)
    assert "thin-tvl" in result.vetoes
    assert "premium-stretched" in result.vetoes
    assert "extreme-fear" not in result.vetoes
    score, direction, meta = main.apply_vetoes(80, "LONG", result.vetoes)
    assert direction == "EXIT" and score == 45
    assert meta["veto_severe"] == ["thin-tvl"]


def test_scan_with_actual_fa_results_keeps_fng_informational(monkeypatch):
    fear = compute(8)
    no_data = compute(None)
    first = _scan_with(monkeypatch, "live", fa_result=fear)
    second = _scan_with(monkeypatch, "live", fa_result=no_data)
    for key in ("score", "direction_raw", "direction", "composite", "veto_severe", "composite_basis"):
        assert first.get(key) == second.get(key)
    assert first["fa"]["evidence"]["fear_greed"] == 8
    assert "extreme-fear" not in first["fa"]["vetoes"]


def test_scan_other_severe_veto_remains_enforced(monkeypatch):
    result = _scan_with(monkeypatch, "live", fa_result=compute(8, thin=True))
    assert result["direction"] == "EXIT"
    assert result["veto_severe"] == ["thin-tvl"]
    assert result["composite"] <= 45


def test_fa_cache_hit_preserves_non_fng_vetoes_and_never_adds_fear():
    eng = fa_engine.FAEngine()
    calls = []

    async def cg(_):
        return {"market_data": {"market_cap": {"usd": 1e9}}}

    async def llama():
        return [{"name": "ethereum", "tvl": 5e6}]

    async def fng():
        calls.append(True)
        return {"fg_value": 8}

    eng._cg_overview, eng._llama_protocols, eng._listen_prices = cg, llama, fng
    first = asyncio.run(eng.score("ETHUSDT", usdt_premium_dev=0.05))
    cached = asyncio.run(eng.score("ETHUSDT", usdt_premium_dev=0.05))
    assert cached.cached and len(calls) == 1
    assert first.vetoes == cached.vetoes
    assert set(cached.vetoes) == {"thin-tvl", "premium-stretched"}
    assert cached.evidence["fear_greed_decision_use"] == "informational-only"
    assert cached.score == first.score


def test_low_high_unknown_fng_no_effect_on_scan_and_shadow_arms(monkeypatch):
    import shadow_arms

    results = []
    for value in (8, 100, None):
        scan = _scan_with(monkeypatch, "live", fa_result=compute(value))
        arms = shadow_arms.score(scan, None)
        results.append((scan["direction"], scan["composite"], scan["fa_score"], arms))
    assert results[0] == results[1] == results[2]


def test_existing_historical_severe_veto_semantics_unchanged():
    score, direction, metadata = main.apply_vetoes(80, "LONG", ["extreme-fear", "thin-tvl"])
    assert score == 45 and direction == "EXIT"
    assert metadata["veto_severe"] == ["extreme-fear", "thin-tvl"]


def test_settings_provider_note_describes_fng_as_informational():
    from settings_view import providers

    result = providers()
    assert result["fear_greed"]["note"] == (
        "alternative.me; informational only: excluded from scoring and vetoes"
    )
