# mypy: check_untyped_defs = False
"""Offline diagnostics-only tests for F&G source timestamps.

Provider observation time is reported separately from local fetch age; neither
F&G values nor timestamp metadata affects score inputs or vetoes.
"""
from __future__ import annotations

import asyncio

import pytest

import fa_engine

NOW = 1_700_000_000


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(fa_engine.time, "time", lambda: NOW)
    monkeypatch.setattr(fa_engine, "FA_CACHE", {})
    monkeypatch.setattr(fa_engine, "VETO_CACHE", {})
    monkeypatch.setattr(fa_engine, "_FNG_CACHE", {
        "ts": 0.0, "data": None, "degraded": False,
        "retry_after": 0.0, "refreshing": False,
    })
    monkeypatch.setattr(fa_engine, "_LLAMA_CACHE", {"ts": 0.0, "data": None, "degraded": False})


def sample(timestamp):
    row = {"value": "8"}
    if timestamp is not None:
        row["timestamp"] = timestamp
    return row


class Response:
    def __init__(self, row):
        self.row = row

    def raise_for_status(self):
        pass

    def json(self):
        return {"data": [self.row]}


class OfflineClient:
    def __init__(self, row):
        self.row = row

    async def get(self, url, **kwargs):
        assert url == "https://api.alternative.me/fng/"
        return Response(self.row)


def score_with(row):
    eng = fa_engine.FAEngine()
    if row is not None:
        eng._client = OfflineClient(row)

    async def cg(_):
        return {"market_data": {"market_cap": {"usd": 1e9}, "fully_diluted_valuation": {"usd": 2e9}}}

    async def llama():
        return []

    eng._cg_overview, eng._llama_protocols = cg, llama

    async def exercise():
        if row is not None:
            await eng._refresh_fng_once()
        return await eng.score("ETHUSDT", usdt_premium_dev=None)

    return asyncio.run(exercise())


def reset_caches(monkeypatch):
    monkeypatch.setattr(fa_engine, "FA_CACHE", {})
    monkeypatch.setattr(fa_engine, "VETO_CACHE", {})
    monkeypatch.setattr(fa_engine, "_FNG_CACHE", {
        "ts": 0.0, "data": None, "degraded": False,
        "retry_after": 0.0, "refreshing": False,
    })
    monkeypatch.setattr(fa_engine, "_LLAMA_CACHE", {"ts": 0.0, "data": None, "degraded": False})


def test_old_source_time_is_visible_but_fng_is_not_a_score_or_veto_input(monkeypatch):
    result = score_with(sample("946684800"))  # 2000-01-01 UTC
    provider = result.evidence["providers"]["fear_greed"]
    assert provider["status"] == "live"
    assert provider["age_s"] == 0.0
    assert result.evidence["fear_greed"] == 8
    assert provider["source_timestamp"] == 946684800
    assert provider["source_age_s"] == NOW - 946684800
    assert "extreme-fear" not in result.vetoes
    assert "sentiment" not in result.evidence["score_basis"]["available_components"]

    reset_caches(monkeypatch)
    no_fng = score_with(None)
    assert result.score == no_fng.score
    assert result.vetoes == no_fng.vetoes


@pytest.mark.parametrize(
    "timestamp, expected",
    [(None, "missing"), ("nonsense", "invalid"), (str(NOW + 86400), "future")],
)
def test_missing_invalid_or_future_source_time_is_diagnostic_only(timestamp, expected):
    result = score_with(sample(timestamp))
    provider = result.evidence["providers"]["fear_greed"]
    assert provider["status"] == "live"
    assert provider["source_time_status"] == expected
    assert provider["source_age_s"] is None
    assert "extreme-fear" not in result.vetoes
    assert "sentiment" not in result.evidence["score_basis"]["available_components"]


@pytest.mark.parametrize("timestamp", [True, 1.5, {}, [], "NaN", "0", "-1", "9" * 100])
def test_invalid_source_timestamp_never_changes_score_or_veto(timestamp, monkeypatch):
    snapshots = []
    for row in (None, sample(timestamp)):
        reset_caches(monkeypatch)
        result = score_with(row)
        snapshots.append((result.score, result.vetoes, result.evidence["score_basis"]))
    assert snapshots[1] == snapshots[0]
    assert "extreme-fear" not in snapshots[1][1]
    if timestamp is not None:
        result = score_with(sample(timestamp))
        provider = result.evidence["providers"]["fear_greed"]
        assert provider["source_time_status"] == "invalid"
        assert provider["source_age_s"] is None


def test_source_age_advances_while_fa_result_is_cached(monkeypatch):
    first = score_with(sample(str(NOW - 86400)))
    monkeypatch.setattr(fa_engine.time, "time", lambda: NOW + 30)
    cached = score_with(sample(str(NOW - 86400)))
    first_provider = first.evidence["providers"]["fear_greed"]
    cached_provider = cached.evidence["providers"]["fear_greed"]
    assert cached.cached is True
    assert first_provider["source_age_s"] == 86400
    assert cached_provider["source_age_s"] == 86430
    assert cached_provider["age_s"] == 30
    assert first_provider["source_age_s"] == 86400  # cached evidence was not mutated
    assert first.score == cached.score
    assert first.vetoes == cached.vetoes
    assert "extreme-fear" not in cached.vetoes


def test_timestamp_metadata_never_changes_score_inputs(monkeypatch):
    snapshots = []
    for timestamp in (str(NOW - 10), "946684800", None, "nonsense", str(NOW + 86400)):
        reset_caches(monkeypatch)
        row = sample(timestamp)
        result = score_with(row)
        snapshots.append((result.score, result.vetoes, result.evidence["score_basis"]))
    assert all(snapshot == snapshots[0] for snapshot in snapshots)
    assert "extreme-fear" not in snapshots[0][1]
    assert "sentiment" not in snapshots[0][2]["available_components"]


def test_future_source_becomes_valid_when_local_clock_passes_it(monkeypatch):
    first = score_with(sample(str(NOW + 10)))
    monkeypatch.setattr(fa_engine.time, "time", lambda: NOW + 30)
    cached = score_with(sample(str(NOW + 10)))
    assert first.evidence["providers"]["fear_greed"]["source_time_status"] == "future"
    assert cached.evidence["providers"]["fear_greed"]["source_time_status"] == "valid"
    assert cached.evidence["providers"]["fear_greed"]["source_age_s"] == 20
    assert first.vetoes == cached.vetoes
    assert "extreme-fear" not in cached.vetoes
