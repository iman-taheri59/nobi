"""FAEngine-level F&G suspension checks; no FastAPI/main integration."""
from __future__ import annotations

import asyncio

import pytest

import fa_engine


def run(coro):
    return asyncio.run(coro)


def score(value, monkeypatch: pytest.MonkeyPatch, *, thin=False, premium=None):
    fa_engine.FA_CACHE.clear()
    fa_engine.VETO_CACHE.clear()
    fa_engine._LLAMA_CACHE.update(ts=0.0, data=None, degraded=False)
    fa_engine._FNG_CACHE.update(ts=0.0, data=None, degraded=False,
                                retry_after=0.0, refreshing=False)
    eng = fa_engine.FAEngine()

    async def cg(_):
        return {"market_data": {
            "market_cap": {"usd": 1e9},
            "fully_diluted_valuation": {"usd": 2e9},
            "total_volume": {"usd": 1e8},
        }}

    async def llama():
        return [{"name": "ethereum", "tvl": 5e6 if thin else 5e9}]

    async def fng():
        return None if value is None else {"fg_value": value}

    monkeypatch.setattr(eng, "_cg_overview", cg)
    monkeypatch.setattr(eng, "_llama_protocols", llama)
    monkeypatch.setattr(eng, "_listen_prices", fng)
    return run(eng.score("ETHUSDT", usdt_premium_dev=premium))


@pytest.mark.parametrize("value", [0, 8, 15, 16, 50, 85, 100, None])
def test_fng_value_is_observable_but_score_and_vetoes_match_absence(value, monkeypatch):
    reference = score(None, monkeypatch)
    actual = score(value, monkeypatch)
    assert actual.score == reference.score
    assert actual.vetoes == reference.vetoes
    assert "extreme-fear" not in actual.vetoes
    assert "sentiment" not in actual.evidence["score_basis"]["available_components"]
    assert actual.evidence["fear_greed"] == value
    assert actual.evidence["fear_greed_decision_use"] == "informational-only"


def test_non_fng_risk_vetoes_remain_active(monkeypatch):
    result = score(8, monkeypatch, thin=True, premium=0.05)
    assert "thin-tvl" in result.vetoes
    assert "premium-stretched" in result.vetoes
    assert "extreme-fear" not in result.vetoes


def test_threshold_setting_is_diagnostic_not_decision_input(monkeypatch):
    monkeypatch.setattr(fa_engine, "FNG_SEVERE_MAX", 15)
    first = score(8, monkeypatch)
    monkeypatch.setattr(fa_engine, "FNG_SEVERE_MAX", 10)
    second = score(8, monkeypatch)
    assert first.score == second.score
    assert first.vetoes == second.vetoes
    assert first.evidence["providers"]["fear_greed"]["severe_max"] == 15
    assert second.evidence["providers"]["fear_greed"]["severe_max"] == 10


def _fake_provider_client(*, fail_fng=False, block_fng=False):
    class Response:
        status_code = 200
        is_success = True

        def __init__(self, data):
            self.data = data

        def raise_for_status(self):
            pass

        def json(self):
            return self.data

    class Client:
        def __init__(self):
            self.fng_calls = 0
            self.fng_started = asyncio.Event()
            self.fng_finished = asyncio.Event()
            self.release_fng = asyncio.Event()
            if not block_fng:
                self.release_fng.set()

        async def get(self, url, params=None):
            if "alternative.me" in url:
                self.fng_calls += 1
                self.fng_started.set()
                try:
                    await self.release_fng.wait()
                    if fail_fng:
                        raise RuntimeError("simulated F&G outage")
                    return Response({"data": [{"value": "42"}]})
                finally:
                    self.fng_finished.set()
            if url.endswith("/protocols"):
                return Response([
                    {"name": "alpha", "tvl": 5e9},
                    {"name": "beta", "tvl": 5e9},
                ])
            if "/coins/" in url:
                return Response({"market_data": {
                    "market_cap": {"usd": 1e9},
                    "fully_diluted_valuation": {"usd": 2e9},
                    "total_volume": {"usd": 1e8},
                }})
            raise AssertionError(f"unexpected provider URL: {url}")

        async def aclose(self):
            pass

    return Client()


def _isolate_live_provider_test(monkeypatch, client):
    fa_engine.FA_CACHE.clear()
    fa_engine.VETO_CACHE.clear()
    monkeypatch.setattr(fa_engine, "KNOWN_CG_IDS", {"ALPHA": "alpha", "BETA": "beta"})
    monkeypatch.setattr(fa_engine, "_LLAMA_CACHE", {"ts": 0.0, "data": None, "degraded": False})
    monkeypatch.setattr(fa_engine, "_FNG_CACHE", {
        "ts": 0.0, "data": None, "degraded": False,
        "retry_after": 0.0, "refreshing": False,
    })
    eng = fa_engine.FAEngine()
    monkeypatch.setattr(eng, "_factory", lambda: client)
    return eng


def test_fng_refresh_is_background_and_does_not_delay_score(monkeypatch):
    async def exercise():
        client = _fake_provider_client(block_fng=True)
        eng = _isolate_live_provider_test(monkeypatch, client)
        loop = asyncio.create_task(eng.fng_refresh_loop())
        try:
            result = await asyncio.wait_for(
                eng.score("ALPHAUSDT", usdt_premium_dev=None), timeout=1.0
            )
            assert result.evidence["fear_greed"] is None
            await asyncio.wait_for(client.fng_started.wait(), timeout=1.0)
            assert client.fng_calls == 1
            assert not loop.done()

            client.release_fng.set()
            await asyncio.wait_for(client.fng_finished.wait(), timeout=1.0)
            assert fa_engine._FNG_CACHE["data"]["fg_value"] == 42
            assert fa_engine._FNG_CACHE["refreshing"] is False
            assert not eng._is_circuit_open("coingecko")
            assert not eng._is_circuit_open("defillama")

            next_call = await eng.score("ALPHAUSDT", usdt_premium_dev=None)
            assert next_call.cached is True
            assert next_call.evidence["fear_greed"] == 42
            return result, next_call
        finally:
            client.release_fng.set()
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
            await eng.close()

    first, second = run(exercise())
    assert first.score == second.score
    assert first.vetoes == second.vetoes


def test_concurrent_fng_refreshes_are_single_flight(monkeypatch):
    async def exercise():
        client = _fake_provider_client(block_fng=True)
        eng = _isolate_live_provider_test(monkeypatch, client)
        first = asyncio.create_task(eng._refresh_fng_once())
        try:
            await asyncio.wait_for(client.fng_started.wait(), timeout=1.0)
            await asyncio.wait_for(eng._refresh_fng_once(), timeout=1.0)
            assert client.fng_calls == 1
            assert fa_engine._FNG_CACHE["refreshing"] is True
            client.release_fng.set()
            await asyncio.wait_for(first, timeout=1.0)
            assert fa_engine._FNG_CACHE["data"]["fg_value"] == 42
            assert fa_engine._FNG_CACHE["refreshing"] is False
        finally:
            client.release_fng.set()
            if not first.done():
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
            await eng.close()

    run(exercise())


def test_fng_provider_outage_cooldown_is_local_to_fng(monkeypatch):
    async def exercise():
        client = _fake_provider_client(fail_fng=True)
        eng = _isolate_live_provider_test(monkeypatch, client)
        first = await eng.score("ALPHAUSDT", usdt_premium_dev=None)
        refresh = asyncio.create_task(eng._refresh_fng_once())
        await asyncio.wait_for(client.fng_started.wait(), timeout=1.0)
        await refresh
        assert not eng._is_circuit_open("coingecko")
        assert not eng._is_circuit_open("defillama")

        second = await eng.score("BETAUSDT", usdt_premium_dev=None)
        await eng._refresh_fng_once()
        assert second.score == first.score
        assert second.vetoes == first.vetoes
        assert client.fng_calls == 1
        assert fa_engine._FNG_CACHE["retry_after"] > fa_engine.time.monotonic()
        await eng.close()
        return first, second

    first, second = run(exercise())
    assert first.score == second.score
