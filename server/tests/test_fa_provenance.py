# mypy: check_untyped_defs = False
"""FA cache keys and component provenance must track the evidence actually used."""
from __future__ import annotations

import asyncio

import pytest

import fa_engine


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def isolated_fa(monkeypatch):
    monkeypatch.setattr(fa_engine, "FA_CACHE", {})
    monkeypatch.setattr(fa_engine, "VETO_CACHE", {})
    monkeypatch.setattr(fa_engine, "_LLAMA_CACHE", {"ts": 0.0, "data": None, "degraded": False})
    monkeypatch.setattr(fa_engine, "_FNG_CACHE", {"ts": 0.0, "data": None, "degraded": False,
                                                   "retry_after": 0.0, "refreshing": False})
    eng = fa_engine.FAEngine()
    calls = {"cg": 0, "llama": 0, "fng": 0}

    async def overview(_cg_id):
        calls["cg"] += 1
        return {"market_data": {
            "market_cap": {"usd": 1e12}, "fully_diluted_valuation": {"usd": 1e12},
            "total_volume": {"usd": 1e10}, "total_supply": 1, "max_supply": 1,
        }, "genesis_date": "2009-01-03"}

    async def llama():
        calls["llama"] += 1
        return [{"name": "bitcoin", "symbol": "BTC", "tvl": 5e9}]

    async def fng():
        calls["fng"] += 1
        return {"fg_value": 55}

    eng._cg_overview = overview
    eng._llama_protocols = llama
    eng._listen_prices = fng
    return eng, calls


def test_depth_is_part_of_the_cache_key_and_cached_evidence_has_an_age(isolated_fa):
    eng, calls = isolated_fa
    deep = run(eng.score("BTC", nobil_depth_score=80))
    shallow = run(eng.score("BTC", nobil_depth_score=20))
    again = run(eng.score("BTC", nobil_depth_score=20))
    assert shallow.score < deep.score
    assert calls["cg"] == 2  # not one answer reused for every order-book depth
    assert again.score == shallow.score and again.cached is True
    assert again.evidence["cache"]["cached"] is True
    assert again.evidence["cache"]["age_s"] >= 0
    assert calls["cg"] == 2


def test_missing_fear_greed_is_excluded_not_imputed_as_fifty(isolated_fa):
    eng, _ = isolated_fa

    async def unavailable():
        return None

    eng._listen_prices = unavailable
    result = run(eng.score("BTC"))
    assert result.evidence["fear_greed"] is None
    assert result.evidence["providers"]["fear_greed"]["status"] == "unavailable"
    assert "sentiment" not in result.evidence["score_basis"]["available_components"]
    assert result.evidence["score_basis"]["weight_total"] == pytest.approx(0.8)


def test_missing_premium_is_not_a_zero_premium_or_a_cache_alias(isolated_fa):
    eng, calls = isolated_fa
    missing = run(eng.score("BTC", usdt_premium_dev=None))
    zero = run(eng.score("BTC", usdt_premium_dev=0.0))
    assert missing.evidence["premium_dev"] is None
    assert "macro" not in missing.evidence["score_basis"]["available_components"]
    assert zero.evidence["premium_dev"] == 0.0
    assert "macro" in zero.evidence["score_basis"]["available_components"]
    assert calls["cg"] == 2


def test_symbol_only_protocol_match_cannot_supply_another_assets_tvl(isolated_fa):
    eng, _ = isolated_fa

    async def wrong_protocol():
        return [{"name": "unrelated protocol", "symbol": "BTC", "tvl": 5e6}]

    eng._llama_protocols = wrong_protocol
    result = run(eng.score("BTC"))
    assert result.evidence["tvl"] is None
    assert "tvl_protocol" not in result.evidence
    assert "thin-tvl" not in result.vetoes


def test_mapped_provider_failure_without_a_static_profile_is_unavailable(isolated_fa, monkeypatch):
    eng, _ = isolated_fa
    monkeypatch.setitem(fa_engine.KNOWN_CG_IDS, "ZZZ", "zzz-provider-id")

    async def failed(_cg_id):
        raise RuntimeError("provider down")

    eng._cg_overview = failed
    result = run(eng.score("ZZZIRT"))
    assert result.evidence["profile"] == "unavailable"
    assert result.fresh is False
    assert result.evidence["providers"]["coingecko"]["status"] == "failed"


def test_parse_fng_severe_max_accepts_ints_and_rejects_garbage():
    assert fa_engine.parse_fng_severe_max(None) == 15
    assert fa_engine.parse_fng_severe_max("") == 15
    assert fa_engine.parse_fng_severe_max("   ") == 15
    assert fa_engine.parse_fng_severe_max(" 0 ") == 0
    assert fa_engine.parse_fng_severe_max("20") == 20
    assert fa_engine.parse_fng_severe_max("100") == 100
    for bad in ("abc", "15.5", "-1", "101", "nan"):
        with pytest.raises(ValueError):
            fa_engine.parse_fng_severe_max(bad)


def test_fng_threshold_is_diagnostic_and_never_creates_veto(isolated_fa, monkeypatch):
    eng, _ = isolated_fa

    async def fng12():
        return {"fg_value": 12}

    eng._listen_prices = fng12
    monkeypatch.setattr(fa_engine, "FNG_SEVERE_MAX", 15)
    first = run(eng.score("BTC"))
    monkeypatch.setattr(fa_engine, "FNG_SEVERE_MAX", 10)
    second = run(eng.score("BTC"))

    assert "extreme-fear" not in first.vetoes + second.vetoes
    assert first.score == second.score
    assert first.evidence["providers"]["fear_greed"]["severe_max"] == 15
    assert second.evidence["providers"]["fear_greed"]["severe_max"] == 10
    assert first.evidence["fear_greed_decision_use"] == "informational-only"
    assert second.evidence["fear_greed_decision_use"] == "informational-only"
    assert "sentiment" not in first.evidence["score_basis"]["available_components"]
    assert "sentiment" not in second.evidence["score_basis"]["available_components"]


def test_unavailable_fear_greed_reports_the_severe_max(isolated_fa):
    eng, _ = isolated_fa

    async def unavailable():
        return None

    eng._listen_prices = unavailable
    result = run(eng.score("BTC"))
    assert result.evidence["providers"]["fear_greed"]["status"] == "unavailable"
    assert result.evidence["providers"]["fear_greed"]["severe_max"] == fa_engine.FNG_SEVERE_MAX
    assert result.evidence["fear_greed_decision_use"] == "informational-only"
    assert "extreme-fear" not in result.vetoes


def test_depth_adjustment_is_penalty_only_and_says_so(isolated_fa):
    """Audit 2026-11-02 F4: depth above 50 must not be able to raise the
    score, and the evidence must name the policy instead of hiding it in a
    `min()` that reads like a symmetric adjustment."""
    eng, _ = isolated_fa
    baseline = run(eng.score("BTC", nobil_depth_score=50))
    deep = run(eng.score("BTC", nobil_depth_score=80))
    thin = run(eng.score("BTC", nobil_depth_score=30))
    assert deep.score == baseline.score          # no reward for depth
    assert thin.score < baseline.score           # penalty below 50
    for result in (baseline, deep, thin):
        assert result.evidence["score_basis"]["depth_adjustment"] == "penalty-only"
