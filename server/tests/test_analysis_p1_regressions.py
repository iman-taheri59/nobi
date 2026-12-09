# mypy: check_untyped_defs = False
"""Priority-one, offline regression tests for the analysis review."""
from __future__ import annotations

import asyncio
import math

import pandas as pd
import pytest
from test_fa_fallback_unweighted import _scan_with

import fa_engine
import main
import ta_engine


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def clean_fa(monkeypatch):
    monkeypatch.setattr(fa_engine, "FA_CACHE", {})
    monkeypatch.setattr(fa_engine, "VETO_CACHE", {})
    monkeypatch.setattr(fa_engine, "_LLAMA_CACHE", {"ts": 0.0, "data": None, "degraded": False})
    monkeypatch.setattr(fa_engine, "_FNG_CACHE", {"ts": 0.0, "data": None, "degraded": False})


class FakeResponse:
    def raise_for_status(self):
        pass

    def json(self):
        return {"data": [{"value": "8"}]}


class FakeFngClient:
    def __init__(self):
        self.urls = []

    async def get(self, url, **kwargs):
        assert url == "https://api.alternative.me/fng/", "no real network permitted"
        self.urls.append(url)
        return FakeResponse()


@pytest.mark.parametrize("failed_provider", ["coingecko", "defillama"])
def test_unrelated_provider_failure_does_not_disable_fng(failed_provider):
    eng = fa_engine.FAEngine()
    client = FakeFngClient()
    eng._client = client

    async def good_cg(_):
        return {"market_data": {"market_cap": {"usd": 1e9}}}

    async def bad_cg(_):
        raise RuntimeError("simulated CoinGecko failure")

    async def bad_llama():
        raise RuntimeError("simulated DefiLlama failure")

    eng._cg_overview = bad_cg if failed_provider == "coingecko" else good_cg
    eng._llama_protocols = bad_llama

    async def exercise():
        first = await eng.score("ETHUSDT", usdt_premium_dev=None)
        await eng._refresh_fng_once()
        refreshed = await eng.score("ETHUSDT", usdt_premium_dev=None)
        return first, refreshed

    first, refreshed = run(exercise())
    assert len(client.urls) == 1
    assert first.evidence["fear_greed"] is None
    assert refreshed.evidence["fear_greed"] == 8
    assert refreshed.cached is True
    assert "extreme-fear" not in refreshed.vetoes
    assert "sentiment" not in refreshed.evidence["score_basis"]["available_components"]
    assert first.score == refreshed.score
    assert first.vetoes == refreshed.vetoes


def test_fng_failure_does_not_stop_coingecko_for_next_symbol():
    eng = fa_engine.FAEngine()
    calls = []
    fng_calls = []

    class OfflineFailure:
        async def get(self, url, **kwargs):
            assert url == "https://api.alternative.me/fng/"
            fng_calls.append(url)
            raise RuntimeError("simulated FNG outage")

    async def good_cg(name):
        calls.append(name)
        return {"market_data": {"market_cap": {"usd": 1e9}}}

    async def llama():
        return []

    eng._client = OfflineFailure()
    eng._cg_overview = good_cg
    eng._llama_protocols = llama

    async def exercise():
        await eng._refresh_fng_once()
        first = await eng.score("ETHUSDT", usdt_premium_dev=None)
        second = await eng.score("SOLUSDT", usdt_premium_dev=None)
        return first, second

    first, second = run(exercise())
    assert first.evidence["fear_greed"] is None
    assert "extreme-fear" not in first.vetoes
    assert len(calls) == 2
    assert len(fng_calls) == 1
    assert not eng._is_circuit_open("coingecko")
    assert second.evidence["providers"]["coingecko"]["status"] == "live"


def test_fng_cache_reader_returns_bounded_stale_data_without_network(monkeypatch):
    eng = fa_engine.FAEngine()
    monkeypatch.setattr(fa_engine, "_FNG_CACHE", {
        "ts": 900.0, "data": {"fg_value": 8}, "degraded": False,
        "retry_after": 0.0, "refreshing": False,
    })
    monkeypatch.setattr(fa_engine.time, "time", lambda: 1000.0)
    value = run(eng._listen_prices())
    assert value == {"fg_value": 8}
    assert fa_engine._FNG_CACHE["degraded"] is True


@pytest.mark.parametrize("tvl", [None, 0, float("nan"), float("inf")])
def test_absent_or_invalid_tvl_never_counts_as_measured_onchain(tvl):
    eng = fa_engine.FAEngine()

    async def cg(_):
        return {"market_data": {"market_cap": {"usd": 1e9}, "fully_diluted_valuation": {"usd": 2e9}}}

    async def llama():
        return [{"name": "ethereum", "tvl": tvl}]

    async def fng():
        return {"fg_value": 50}

    eng._cg_overview, eng._llama_protocols, eng._listen_prices = cg, llama, fng
    result = run(eng.score("ETHUSDT", usdt_premium_dev=None, nobil_depth_score=50))
    assert result.evidence["tvl"] is None
    assert "onchain" not in result.evidence["score_basis"]["available_components"]
    assert "thin-tvl" not in result.vetoes


def test_real_low_positive_tvl_remains_a_severe_veto():
    eng = fa_engine.FAEngine()

    async def cg(_):
        return {"market_data": {"market_cap": {"usd": 1e9}}}

    async def llama():
        return [{"name": "ethereum", "tvl": 5e6}]

    async def fng():
        return {"fg_value": 50}

    eng._cg_overview, eng._llama_protocols, eng._listen_prices = cg, llama, fng
    result = run(eng.score("ETHUSDT", usdt_premium_dev=None))
    assert result.evidence["tvl"] == 5e6
    assert "onchain" in result.evidence["score_basis"]["available_components"]
    assert "thin-tvl" in result.vetoes


@pytest.mark.parametrize("profile", ["none", "unavailable"])
def test_no_symbol_specific_fa_is_not_weighted_in_live_scan(monkeypatch, profile):
    result = _scan_with(monkeypatch, profile)
    assert result["fa_weighted"] is False
    assert result["composite_basis"] == "ta+liq"
    expect, _ = main.composite_score(result["score"], result["liquidity_score"], None)
    assert result["composite"] == expect
    assert result["fa_score"] == 90.0  # displayed as evidence, not weighted


@pytest.mark.parametrize("profile", ["none", "unavailable", "fallback"])
def test_unweighted_fa_still_applies_severe_veto_in_live_scan(monkeypatch, profile):
    result = _scan_with(monkeypatch, profile, vetoes=["extreme-fear"])
    assert result["fa_weighted"] is False
    assert result["composite_basis"] == "ta+liq"
    assert result["direction"] == "EXIT"
    assert result["composite"] <= 45.0
    assert result["veto_severe"] == ["extreme-fear"]


@pytest.mark.parametrize("k", [1.0, 2.0, 3.0, 5.0])
def test_scalar_and_series_stop_distance_follow_configured_k(monkeypatch, k):
    monkeypatch.setattr(ta_engine, "RISK_K", k)
    close = pd.Series([100 + i + 0.01 * (i % 7) for i in range(80)])
    df = pd.DataFrame({"t": pd.date_range("2024-01-01", periods=80, freq="15min", tz="UTC"),
                       "o": close, "h": close + 1, "l": close - 1, "c": close, "v": 10.0})
    for sig in (ta_engine.ta_score(df), ta_engine.ta_score_series(df)[-1]):
        assert math.isfinite(sig["risk"]["atr"])
        assert sig["risk"]["stopDistance"] == pytest.approx(k * sig["risk"]["atr"])
        assert sig["risk"]["stopPct"] == round(k * sig["risk"]["atr"] / close.iloc[-1] * 100, 2)


@pytest.mark.parametrize("age, expected_status, has_veto", [
    (10, "live", True),
    (100, "stale-cache", True),
    (601, "unavailable", False),
])
def test_defillama_open_circuit_distinguishes_cached_data(monkeypatch, age, expected_status, has_veto):
    monkeypatch.setattr(fa_engine.time, "time", lambda: 1000.0)
    monkeypatch.setattr(fa_engine, "_LLAMA_CACHE", {
        "ts": 1000.0 - age, "data": [{"name": "ethereum", "tvl": 5e6}], "degraded": False,
    })
    eng = fa_engine.FAEngine()
    eng._trip_circuit("defillama")

    async def cg(_):
        return {"market_data": {"market_cap": {"usd": 1e9}}}

    async def fng():
        return {"fg_value": 50}

    class NeverNetwork:
        async def get(self, *args, **kwargs):
            raise AssertionError("open circuit must not call the network")

    eng._client = NeverNetwork()
    eng._cg_overview, eng._listen_prices = cg, fng
    result = run(eng.score("ETHUSDT", usdt_premium_dev=None))
    assert result.evidence["providers"]["defillama"]["status"] == expected_status
    assert ("thin-tvl" in result.vetoes) is has_veto
    assert ("onchain" in result.evidence["score_basis"]["available_components"]) is has_veto


def test_defillama_transport_failure_uses_bounded_stale_cache(monkeypatch):
    monkeypatch.setattr(fa_engine.time, "time", lambda: 1000.0)
    monkeypatch.setattr(fa_engine, "_LLAMA_CACHE", {
        "ts": 900.0, "data": [{"name": "ethereum", "tvl": 5e6}], "degraded": False,
    })
    eng = fa_engine.FAEngine()

    class FailedNetwork:
        async def get(self, *args, **kwargs):
            raise RuntimeError("simulated transport failure")

    eng._client = FailedNetwork()
    async def cg(_):
        return {"market_data": {"market_cap": {"usd": 1e9}}}
    async def fng():
        return {"fg_value": 50}
    eng._cg_overview, eng._listen_prices = cg, fng
    result = run(eng.score("ETHUSDT", usdt_premium_dev=None))
    assert result.evidence["providers"]["defillama"]["status"] == "stale-cache"
    assert "thin-tvl" in result.vetoes


def test_defillama_open_circuit_is_not_extended_on_each_unavailable_score(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(fa_engine.time, "monotonic", lambda: clock[0])
    eng = fa_engine.FAEngine()
    eng._trip_circuit("defillama")
    original_deadline = eng._circuit_open_until["defillama"]

    async def cg(_):
        return {"market_data": {"market_cap": {"usd": 1e9}}}

    async def fng():
        return {"fg_value": 50}

    eng._cg_overview, eng._listen_prices = cg, fng
    clock[0] += 30
    result = run(eng.score("ETHUSDT", usdt_premium_dev=None))
    assert result.evidence["providers"]["defillama"]["status"] == "unavailable"
    assert eng._circuit_open_until["defillama"] == original_deadline
