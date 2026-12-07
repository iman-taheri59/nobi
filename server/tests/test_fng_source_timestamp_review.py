# mypy: check_untyped_defs = False
"""Offline F&G source-time characterization and proposed visibility contract.

These tests cover diagnostics only, NOT an agreed strategy or expiry policy.
No assertion changes scoring, thresholds or vetoes.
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
    monkeypatch.setattr(fa_engine, "_FNG_CACHE", {"ts": 0.0, "data": None, "degraded": False})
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
    eng._client = OfflineClient(row)

    async def cg(_):
        return {"market_data": {"market_cap": {"usd": 1e9}}}

    async def llama():
        return []

    eng._cg_overview, eng._llama_protocols = cg, llama
    return asyncio.run(eng.score("ETHUSDT", usdt_premium_dev=None))


def test_old_source_data_currently_appears_live_and_can_veto():
    result = score_with(sample("946684800"))  # 2000-01-01 UTC
    provider = result.evidence["providers"]["fear_greed"]
    assert provider["status"] == "live"
    assert provider["age_s"] == 0.0  # fetch/cache age, not observation age
    assert result.evidence["fear_greed"] == 8
    assert "extreme-fear" in result.vetoes
    assert provider["source_timestamp"] == 946684800
    assert provider["source_age_s"] == NOW - 946684800


@pytest.mark.parametrize("timestamp", [None, "nonsense", str(NOW + 86400)])
def test_missing_invalid_or_future_source_time_currently_still_used(timestamp):
    result = score_with(sample(timestamp))
    assert result.evidence["providers"]["fear_greed"]["status"] == "live"
    assert "extreme-fear" in result.vetoes


def test_proposal_reports_provider_time_separately_from_fetch_age():
    result = score_with(sample(str(NOW - 86400)))
    provider = result.evidence["providers"]["fear_greed"]
    assert provider["source_timestamp"] == NOW - 86400
    assert provider["source_age_s"] == 86400
    assert provider["age_s"] == 0.0
    assert "extreme-fear" in result.vetoes  # no policy change


@pytest.mark.parametrize("timestamp, expected", [(None, "missing"), ("nonsense", "invalid"), (str(NOW + 86400), "future")])
def test_proposal_discloses_unusable_source_time_without_removing_veto(timestamp, expected):
    result = score_with(sample(timestamp))
    provider = result.evidence["providers"]["fear_greed"]
    assert provider["source_time_status"] == expected
    assert provider["source_age_s"] is None
    assert "extreme-fear" in result.vetoes


def test_cached_fa_currently_freezes_fng_fetch_age(monkeypatch):
    first = score_with(sample(str(NOW - 86400)))
    monkeypatch.setattr(fa_engine.time, "time", lambda: NOW + 30)
    cached = score_with(sample(str(NOW - 86400)))
    assert cached.cached is True
    assert first.evidence["providers"]["fear_greed"]["age_s"] == 0
    assert cached.evidence["providers"]["fear_greed"]["age_s"] == 0
    assert cached.evidence["cache"]["age_s"] == 30


def test_proposal_source_age_advances_while_fa_result_is_cached(monkeypatch):
    score_with(sample(str(NOW - 86400)))
    monkeypatch.setattr(fa_engine.time, "time", lambda: NOW + 30)
    cached = score_with(sample(str(NOW - 86400)))
    assert cached.evidence["providers"]["fear_greed"]["source_age_s"] == 86430
    assert "extreme-fear" in cached.vetoes


def test_shared_fng_cache_source_age_advances_across_distinct_symbols(monkeypatch):
    first = score_with(sample(str(NOW - 1000)))
    monkeypatch.setattr(fa_engine.time, "time", lambda: NOW + 30)
    fa_engine.FA_CACHE.clear()  # simulate next uncached symbol using shared F&G
    second = score_with(sample(str(NOW - 1000)))
    assert first.evidence["providers"]["fear_greed"]["source_age_s"] == 1000
    assert second.evidence["providers"]["fear_greed"]["source_age_s"] == 1030
    assert "extreme-fear" in second.vetoes


@pytest.mark.parametrize("timestamp", [True, 1.5, {}, [], "NaN", "0", "-1", "9" * 100])
def test_invalid_timestamps_never_change_score_or_veto(timestamp):
    result = score_with(sample(timestamp))
    assert result.evidence["providers"]["fear_greed"]["source_time_status"] == "invalid"
    assert result.evidence["providers"]["fear_greed"]["source_age_s"] is None
    assert "extreme-fear" in result.vetoes
    assert "sentiment" in result.evidence["score_basis"]["available_components"]


def test_cached_evidence_does_not_mutate_original(monkeypatch):
    first = score_with(sample(str(NOW - 1000)))
    monkeypatch.setattr(fa_engine.time, "time", lambda: NOW + 30)
    second = score_with(sample(str(NOW - 1000)))
    assert second.evidence["providers"]["fear_greed"]["source_age_s"] == 1030
    assert first.evidence["providers"]["fear_greed"]["source_age_s"] == 1000
    assert first.score == second.score
    assert first.vetoes == second.vetoes


@pytest.mark.parametrize("value", [0, 8, 15, 16, 50, 85, 100])
def test_timestamp_metadata_never_changes_scoring_or_veto(monkeypatch, value):
    snapshots = []
    for timestamp in (str(NOW - 10), "946684800", None, "nonsense", str(NOW + 86400)):
        monkeypatch.setattr(fa_engine, "FA_CACHE", {})
        monkeypatch.setattr(fa_engine, "VETO_CACHE", {})
        monkeypatch.setattr(fa_engine, "_FNG_CACHE", {"ts": 0.0, "data": None, "degraded": False})
        row = sample(timestamp)
        row["value"] = str(value)
        result = score_with(row)
        snapshots.append((result.score, result.sentiment, result.vetoes, result.evidence["score_basis"]))
    assert all(row == snapshots[0] for row in snapshots)


def test_future_source_becomes_valid_when_local_clock_passes_it(monkeypatch):
    first = score_with(sample(str(NOW + 10)))
    monkeypatch.setattr(fa_engine.time, "time", lambda: NOW + 30)
    cached = score_with(sample(str(NOW + 10)))
    assert first.evidence["providers"]["fear_greed"]["source_time_status"] == "future"
    assert cached.evidence["providers"]["fear_greed"]["source_time_status"] == "valid"
    assert cached.evidence["providers"]["fear_greed"]["source_age_s"] == 20
    assert first.vetoes == cached.vetoes
