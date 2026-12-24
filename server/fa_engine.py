"""
Fundamental Analysis engine (ADR-0006) — free data sources only.

Signals produced per symbol:
  FA / 100 score  (0..100)
  vetoes: list[str]  (hard block reasons; see ADR-0006 §8)

Providers (Phase 2, free tier):
  CoinGecko  — market cap, FDV, vol/mcap, listing age, social
  DefiLlama  — TVL (for L1/L2/DeFi protocols), fees, revenue
  CryptoPanic — news event detection (optional; gently-limited)
  Internal   — USDTIRT premium & Nobitex liquidity features

Score formula (YAML-config'd weights, per-asset-class):
  fa = w1·Market + w2·Tokenomics + w3·OnChain + w4·Sentiment + w5·MacroFit − Penalties

Default v1 weights: 0.25/0.25/0.20/0.20/0.10 (ADR-0006 §7).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("fa-engine")

# ---------------- data carriers ----------------
CG_BASE = "https://api.coingecko.com/api/v3"
LLAMA_BASE = "https://api.llama.fi"

#: The verified map — one source, not two (ADR-0025). `coin_registry.json` was
#: already curated for the coin icons and held fifty IDs while this module kept
#: its own fourteen, so 36 mappable symbols went unused and the two copies could
#: drift apart. The literal below stays as the floor: if the file cannot be read
#: the engine must still answer for the majors rather than lose every mapping.
REGISTRY = Path(__file__).with_name("coin_registry.json")


def _load_registry() -> dict[str, str]:
    try:
        data = json.loads(REGISTRY.read_text(encoding="utf-8"))
    except Exception as e:                      # a missing registry is not a crash
        log.warning("coin registry unreadable, using the built-in majors: %s", e)
        return {}
    return {str(k).upper(): str(v) for k, v in data.items() if k and v}


# Map Nobitex symbols → CoinGecko/DefiLlama ids for majors
_BUILTIN_CG_IDS = {
    "BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana", "ADA": "cardano",
    "TON": "the-open-network", "TRX": "tron", "DOGE": "dogecoin",
    "LTC": "litecoin", "XRP": "ripple", "DOT": "polkadot", "LINK": "chainlink",
    "AVAX": "avalanche-2", "SHIB": "shiba-inu", "MATIC": "matic-network",
}
#: Registry first, built-ins as the fallback: a curated file always wins over a
#: literal, and the union means an unreachable file costs nothing.
KNOWN_CG_IDS: dict[str, str] = {**_BUILTIN_CG_IDS, **_load_registry()}
LLAMA_CHAINS_MAPPED = {
    "ETH": "Ethereum", "SOL": "Solana", "ADA": "Cardano", "TON": "TON",
    "TRX": "Tron", "AVAX": "Avalanche", "MATIC": "Polygon",
}
VETO_CACHE: dict[str, tuple[float, list[str]]] = {}
# Shared upstream payloads: DefiLlama /protocols is ~1MB and Fear&Greed is a
# single global value, so fetching them once per symbol is wasteful (and got
# us rate-limited by CoinGecko in testing).
_LLAMA_CACHE: dict[str, Any] = {"ts": 0.0, "data": None, "degraded": False}
#: Historical F&G threshold retained for diagnostics/compatibility only.
#: The filter is suspended: this value does not trigger a veto or affect scoring
#: until an explicit redesign and re-enable.
def parse_fng_severe_max(raw: str | None) -> int:
    if raw is None or not raw.strip():
        return 15
    try:
        value = int(raw.strip(), 10)
    except ValueError:
        raise ValueError(f"NBX_FNG_SEVERE_MAX={raw!r} is not an integer") from None
    if not 0 <= value <= 100:
        raise ValueError(f"NBX_FNG_SEVERE_MAX={raw!r} must be between 0 and 100")
    return value


def _fng_severe_max_from_env() -> int:
    """A bad value keeps the documented default and says so in the log — a
    silently different veto would be worse than a loudly kept one (same rule
    the live risk ladder and stop multiplier follow)."""
    try:
        return parse_fng_severe_max(os.getenv("NBX_FNG_SEVERE_MAX"))
    except ValueError as exc:
        log.warning("%s — keeping historical F&G diagnostic threshold 15 (filter suspended)", exc)
        return 15


FNG_SEVERE_MAX = _fng_severe_max_from_env()


def _fng_source_time(raw: Any, now: float) -> dict[str, Any]:
    """Report the provider's source time as diagnostics, never as a policy."""
    if raw is None:
        return {"source_timestamp": None, "source_time_status": "missing", "source_age_s": None}
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        return {"source_timestamp": None, "source_time_status": "invalid", "source_age_s": None}
    text = str(raw)
    if not text.isascii() or not text.isdigit() or len(text) > 12:
        return {"source_timestamp": None, "source_time_status": "invalid", "source_age_s": None}
    timestamp = int(text)
    if not 0 < timestamp <= 253402300799:
        return {"source_timestamp": None, "source_time_status": "invalid", "source_age_s": None}
    if timestamp > now:
        return {"source_timestamp": timestamp, "source_time_status": "future", "source_age_s": None}
    return {
        "source_timestamp": timestamp,
        "source_time_status": "valid",
        "source_age_s": round(now - timestamp, 1),
    }


_FNG_CACHE: dict[str, Any] = {
    "ts": 0.0,
    "data": None,
    "degraded": False,
    "retry_after": 0.0,
    "refreshing": False,
}
SHARED_TTL_S = 60
SHARED_STALE_TTL_S = 60 * 10  # stale data may degrade, never become timeless
FNG_FAILURE_BACKOFF_S = 180.0
FA_CACHE: dict[str, tuple[float, FAResult]] = {}


def _fng_cached_data() -> dict | None:
    """Return usable cached F&G evidence without performing network I/O."""
    data = _FNG_CACHE.get("data")
    if data is None:
        return None
    age = max(0.0, time.time() - float(_FNG_CACHE.get("ts") or 0.0))
    if age >= SHARED_STALE_TTL_S:
        return None
    if age >= SHARED_TTL_S:
        _FNG_CACHE["degraded"] = True
    return data


CACHE_TTL_S = 60 * 10  # 10 minutes per symbol for FA lookup

FALLBACK_FA_PROFILES: dict[str, dict[str, Any]] = {
    "BTC": {"mcap": 1.44e12, "fdv": 1.53e12, "vol": 3.8e10, "tvl": 0, "days": 5700, "pow": True},
    "ETH": {"mcap": 4.05e11, "fdv": 4.05e11, "vol": 1.9e10, "tvl": 6.4e10, "days": 3350},
    "SOL": {"mcap": 8.2e10, "fdv": 9.9e10, "vol": 4.2e9, "tvl": 8.4e9, "days": 1700},
    "TON": {"mcap": 1.4e10, "fdv": 2.8e10, "vol": 3.5e8, "tvl": 4.5e8, "days": 1500},
    "TRX": {"mcap": 2.0e10, "fdv": 2.0e10, "vol": 5.1e8, "tvl": 7.6e9, "days": 2600},
    "DOGE": {"mcap": 3.1e10, "fdv": 3.1e10, "vol": 2.1e9, "tvl": 0, "days": 4000, "pow": True},
    "XRP": {"mcap": 1.25e11, "fdv": 2.2e11, "vol": 3.4e9, "tvl": 8.0e7, "days": 4200},
    "ADA": {"mcap": 2.5e10, "fdv": 3.2e10, "vol": 6.2e8, "tvl": 3.8e8, "days": 2650},
    "AVAX": {"mcap": 1.3e10, "fdv": 2.2e10, "vol": 4.8e8, "tvl": 1.3e9, "days": 1550},
    "LINK": {"mcap": 1.1e10, "fdv": 1.8e10, "vol": 3.9e8, "tvl": 1.1e9, "days": 2700},
    "DOT": {"mcap": 9.5e9, "fdv": 1.05e10, "vol": 2.7e8, "tvl": 2.5e8, "days": 1600},
    "LTC": {"mcap": 6.8e9, "fdv": 7.4e9, "vol": 4.1e8, "tvl": 0, "days": 4800, "pow": True},
    "SHIB": {"mcap": 1.4e10, "fdv": 1.4e10, "vol": 6.5e8, "tvl": 2.5e7, "days": 1650},
    "MATIC": {"mcap": 4.5e9, "fdv": 4.8e9, "vol": 2.2e8, "tvl": 9.5e8, "days": 2150},
}


def norm_base(sym: str) -> str:
    s = sym.upper()
    for suf in ("IRT", "USDT", "USD", "IRT"):
        if s.endswith(suf) and len(s) > len(suf):
            return s[: -len(suf)]
    return s


@dataclass
class FAResult:
    score: float = 50.0
    market: float = 50.0
    tokenomics: float = 50.0
    onchain: float = 50.0
    sentiment: float = 50.0
    macro: float = 50.0
    vetoes: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    #: True only when the numbers were fetched from a provider during this call.
    fresh: bool = False
    #: True when the answer came from the cache. A cached live read is still a
    #: live read — it must not be described as a static profile.
    cached: bool = False


class FAEngine:
    """Fetch, cache and score fundamentals for Nobitex symbols."""
    WEIGHTS = {"market": 0.25, "tokenomics": 0.25, "onchain": 0.20, "sentiment": 0.20, "macro": 0.10}

    def __init__(self, session_factory: Callable[[], httpx.AsyncClient] | None = None):
        self._factory = session_factory or (lambda: httpx.AsyncClient(timeout=httpx.Timeout(4.0)))
        self._client: httpx.AsyncClient | None = None
        self._last_err: str | None = None
        self._circuit_open_until: dict[str, float] = {}

    async def _ensure(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = self._factory()
        return self._client

    async def close(self):
        if self._client:
            await self._client.aclose()
            self._client = None

    def _is_circuit_open(self, provider: str) -> bool:
        return time.monotonic() < self._circuit_open_until.get(provider, 0.0)

    def _trip_circuit(self, provider: str, duration_s: float = 180.0) -> None:
        # Independent failures must not silence a healthy, unrelated provider.
        self._circuit_open_until[provider] = time.monotonic() + duration_s

    # ---------- data fetchers ----------
    async def _cg_overview(self, cg_id: str) -> dict:
        if self._is_circuit_open("coingecko"):
            raise RuntimeError("CoinGecko circuit open")
        c = await self._ensure()
        r = await c.get(f"{CG_BASE}/coins/{cg_id}", params={"localization": "false", "tickers": "false"})
        r.raise_for_status()
        return r.json()

    async def _llama_protocols(self) -> list:
        if _LLAMA_CACHE["data"] is not None and (time.time() - _LLAMA_CACHE["ts"]) < SHARED_TTL_S:
            return _LLAMA_CACHE["data"]
        def stale_cache() -> list | None:
            if (_LLAMA_CACHE["data"] is not None
                    and time.time() - _LLAMA_CACHE["ts"] < SHARED_STALE_TTL_S):
                _LLAMA_CACHE["degraded"] = True
                return _LLAMA_CACHE["data"]
            return None

        if self._is_circuit_open("defillama"):
            cached = stale_cache()
            if cached is not None:
                return cached
            raise RuntimeError("DefiLlama circuit open; no usable cache")
        try:
            c = await self._ensure()
            r = await c.get(f"{LLAMA_BASE}/protocols")
            r.raise_for_status()
            data = r.json() or []
        except Exception:
            self._trip_circuit("defillama")
            cached = stale_cache()
            if cached is not None:
                return cached
            raise
        _LLAMA_CACHE["data"] = data
        _LLAMA_CACHE["ts"] = time.time()
        _LLAMA_CACHE["degraded"] = False
        return _LLAMA_CACHE["data"]

    async def _listen_prices(self) -> dict | None:
        """Read F&G evidence from cache only; scoring never waits on this provider."""
        return _fng_cached_data()

    @staticmethod
    def _record_fng_evidence(
        evidence: dict[str, Any],
        fg: dict | None,
        error: Exception | None = None,
    ) -> None:
        """Attach diagnostics only; F&G is deliberately absent from score inputs."""
        evidence["fear_greed_decision_use"] = "informational-only"
        providers = evidence.setdefault("providers", {})
        if error is not None:
            evidence["fear_greed"] = None
            providers["fear_greed"] = {
                "status": "unavailable",
                "error": str(error)[:180],
            }
            return
        if not fg:
            evidence["fear_greed"] = None
            providers["fear_greed"] = {
                "status": "refreshing" if _FNG_CACHE.get("refreshing") else "unavailable",
                "severe_max": FNG_SEVERE_MAX,
            }
            return

        fgi = int(fg["fg_value"])
        now = time.time()
        age = max(0.0, now - float(_FNG_CACHE.get("ts") or 0.0))
        source_time = fg.get("source_time", _fng_source_time(None, now))
        if isinstance(source_time, dict):
            timestamp = source_time.get("source_timestamp")
            if timestamp is not None:
                source_time = _fng_source_time(timestamp, now)
        else:
            source_time = _fng_source_time(None, now)
        evidence["fear_greed"] = fgi
        providers["fear_greed"] = {
            "status": (
                "stale-cache"
                if _FNG_CACHE.get("degraded") or age >= SHARED_TTL_S
                else "live"
            ),
            "age_s": round(age, 1),
            "severe_max": FNG_SEVERE_MAX,
            **source_time,
        }

    async def _refresh_fng_once(self) -> None:
        """Refresh informational F&G in the background without touching FA circuits."""
        if _FNG_CACHE.get("refreshing"):
            return
        cached = _FNG_CACHE.get("data")
        age = max(0.0, time.time() - float(_FNG_CACHE.get("ts") or 0.0))
        if cached is not None and age < SHARED_TTL_S:
            return
        if time.monotonic() < float(_FNG_CACHE.get("retry_after") or 0.0):
            return

        # Set before the first await so concurrent refresh calls on this loop
        # observe the in-flight request and cannot duplicate it.
        _FNG_CACHE["refreshing"] = True
        try:
            c = await self._ensure()
            r = await c.get("https://api.alternative.me/fng/", params={"limit": 1})
            r.raise_for_status()
            dat = (r.json() or {}).get("data", [{}])[0]
            value = int(dat["value"])
            if not 0 <= value <= 100:
                raise ValueError("Fear & Greed value outside 0..100")
            fetched_at = time.time()
            _FNG_CACHE["data"] = {
                "fg_value": value,
                "source_time": _fng_source_time(dat.get("timestamp"), fetched_at),
            }
            _FNG_CACHE["ts"] = fetched_at
            _FNG_CACHE["degraded"] = False
            _FNG_CACHE["retry_after"] = 0.0
        except asyncio.CancelledError:
            raise
        except Exception:
            # Keep cooldown state F&G-local; this refresh must not trip any
            # CoinGecko, DefiLlama, or shared analysis circuit.
            _FNG_CACHE["retry_after"] = time.monotonic() + FNG_FAILURE_BACKOFF_S
            data = _FNG_CACHE.get("data")
            cached_at = float(_FNG_CACHE.get("ts") or 0.0)
            if data is not None and time.time() - cached_at < SHARED_STALE_TTL_S:
                _FNG_CACHE["degraded"] = True
        finally:
            _FNG_CACHE["refreshing"] = False

    async def fng_refresh_loop(self) -> None:
        """Refresh F&G outside the scoring path; one supervised loop per process."""
        while True:
            await self._refresh_fng_once()
            await asyncio.sleep(SHARED_TTL_S)

    # ---------- scorers ----------
    async def score(self, symbol: str, usdt_premium_dev: float | None = 0, nobil_depth_score: int = 50) -> FAResult:
        base = norm_base(symbol)
        # The premium veto fires on a threshold crossing, so the cache key has to
        # carry which side of it we are on. Without this a cached "clean" score
        # would survive a premium spike for ten minutes.
        prem_bucket = "missing" if usdt_premium_dev is None else (
            1 if usdt_premium_dev > 0.04 else (-1 if usdt_premium_dev < -0.04 else 0)
        )
        # Retain the historical threshold in the cache key for evidence
        # provenance; it does not affect verdicts while the F&G filter is suspended.
        cache_key = f"{symbol.upper()}|p{prem_bucket}|d{int(nobil_depth_score)}|f{FNG_SEVERE_MAX}"
        if cache_key in FA_CACHE and (time.time() - FA_CACHE[cache_key][0]) < CACHE_TTL_S:
            cached_at, cached_res = FA_CACHE[cache_key]
            evidence = dict(cached_res.evidence)
            evidence["providers"] = dict(evidence.get("providers") or {})
            try:
                # A cached FA score may predate the background refresh. Refresh
                # its F&G diagnostic snapshot without changing score or vetoes.
                self._record_fng_evidence(evidence, _fng_cached_data())
            except Exception as e:
                self._record_fng_evidence(evidence, None, e)
            evidence["cache"] = {
                "cached": True,
                "age_s": round(max(0.0, time.time() - cached_at), 1),
                "stored_at": datetime.fromtimestamp(cached_at, UTC).isoformat(),
            }
            return FAResult(
                score=cached_res.score,
                market=cached_res.market,
                tokenomics=cached_res.tokenomics,
                onchain=cached_res.onchain,
                sentiment=cached_res.sentiment,
                macro=cached_res.macro,
                vetoes=list(cached_res.vetoes),
                evidence=evidence,
                fresh=False,
                cached=True,
            )

        ev: dict[str, Any] = {"providers": {}, "fetched_at": datetime.now(UTC).isoformat()}
        mkt, tok, onc, sen, mac = 50.0, 50.0, 50.0, 50.0, 50.0
        vetoes: list[str] = []
        available: set[str] = set()
        cg_live = False

        cg = KNOWN_CG_IDS.get(base)
        days_since_genesis = None
        used_fallback = False

        try:
            if cg and not self._is_circuit_open("coingecko"):
                ov = await self._cg_overview(cg)
                md = ov.get("market_data", {})
                mcap = md.get("market_cap", {}).get("usd") or 0
                fdv = md.get("fully_diluted_valuation", {}).get("usd") or 0
                vol = md.get("total_volume", {}).get("usd") or 0
                ts = md.get("total_supply") or 0
                ms = md.get("max_supply") or 0
                if mcap >= 5e10:
                    mkt = 85
                elif mcap >= 1e10:
                    mkt = 74
                elif mcap >= 1e9:
                    mkt = 62
                elif mcap >= 1e8:
                    mkt = 50
                else:
                    mkt = 38
                vmc = (vol / mcap) if mcap > 0 else 0
                if vmc > 0.5:
                    mkt = min(mkt - 10, 100)
                elif vmc > 0.05:
                    mkt += 6
                if mcap and fdv:
                    ratio = mcap / fdv
                    tok = int(min(100, ratio * 130))
                if mcap and ts and ms and ms > 0:
                    dilution_gap = (ts / ms)
                    tok -= 12 if dilution_gap < 0.6 else 0
                gen = (ov.get("genesis_date") or None)
                if gen:
                    try:
                        dayms = (datetime.now(UTC) - datetime.fromisoformat(gen).replace(tzinfo=UTC)).days
                        days_since_genesis = dayms
                        if dayms < 90:
                            vetoes.append(f"new-listing<{dayms}d")
                    except Exception:
                        pass
                ev.update({"mcap": mcap, "fdv": fdv, "vmc": round(vmc, 3), "mcap_tfv_ratio": round(mcap / fdv, 2) if fdv else None, "days": days_since_genesis})
                cg_live = mcap > 0
                if cg_live:
                    available.add("market")
                    if fdv:
                        available.add("tokenomics")
                ev["providers"]["coingecko"] = {
                    "status": "live" if cg_live else "empty", "id": cg,
                }
            elif base in FALLBACK_FA_PROFILES:
                used_fallback = True
        except Exception as e:
            self._last_err = str(e)
            self._trip_circuit("coingecko")
            used_fallback = True
            ev["providers"]["coingecko"] = {"status": "failed", "error": str(e)[:180]}

        if used_fallback and base in FALLBACK_FA_PROFILES:
            prof = FALLBACK_FA_PROFILES[base]
            mcap = prof["mcap"]
            fdv = prof["fdv"]
            vol = prof["vol"]
            tvl = prof.get("tvl", 0)
            days_since_genesis = prof.get("days", 1500)
            if mcap >= 5e10:
                mkt = 85
            elif mcap >= 1e10:
                mkt = 74
            elif mcap >= 1e9:
                mkt = 62
            else:
                mkt = 50
            vmc = (vol / mcap) if mcap > 0 else 0
            if vmc > 0.05:
                mkt += 6
            tok = int(min(100, (mcap / fdv) * 95)) if fdv else 70
            if tvl > 0:
                onc = round(40 + min(55, math.log10(tvl + 1) * 5.2), 1)
                ev["tvl"] = tvl
            else:
                onc = 58
            if prof.get("pow"):
                onc += 12
                ev["pow_bonus"] = True
            ev.update({"mcap": mcap, "fdv": fdv, "vmc": round(vmc, 3), "mcap_tfv_ratio": round(mcap / fdv, 2) if fdv else None, "days": days_since_genesis})
            available.update({"market", "tokenomics", "onchain"})
            ev["providers"]["static_profile"] = {"status": "fallback", "as_of": "unversioned-legacy-profile"}
        else:
            try:
                if cg:
                    chains = await self._llama_protocols()
                    expected_name = KNOWN_CG_IDS[base].replace("-", " ").casefold()
                    # Symbol-only matching can attach an unrelated protocol's TVL
                    # to a coin. Exact provider-name matching may miss data, but a
                    # missing component is safer than fabricated on-chain evidence.
                    match = next(
                        (p for p in chains if str(p.get("name") or "").strip().casefold() == expected_name),
                        None,
                    )
                    tvl = float((match or {}).get("tvl") or 0)
                    if match and math.isfinite(tvl) and tvl > 0:
                        onc = 40 + min(60, math.log10(tvl + 1) * 18)
                        ev["tvl"] = tvl
                        ev["tvl_protocol"] = match.get("name")
                        if tvl <= 1e7:
                            vetoes.append("thin-tvl")
                        available.add("onchain")
                        if base in {"BTC", "LTC", "DOGE"}:
                            onc += 12
                            ev["pow_bonus"] = True
                    else:
                        ev["tvl"] = None
                    age = max(0.0, time.time() - float(_LLAMA_CACHE["ts"] or 0))
                    ev["providers"]["defillama"] = {
                        "status": "stale-cache" if _LLAMA_CACHE.get("degraded") else "live",
                        "age_s": round(age, 1),
                    }
            except Exception as e:
                log.warning("defillama failed for %s: %s", symbol, e)
                ev["providers"]["defillama"] = {"status": "unavailable", "error": str(e)[:180]}
                if not self._is_circuit_open("defillama"):
                    self._trip_circuit("defillama")

        # F&G is informational only: it cannot add a veto or score component.
        try:
            fg = await self._listen_prices()
            self._record_fng_evidence(ev, fg)
        except Exception as e:
            self._record_fng_evidence(ev, None, e)

        # macro fit vs premium & IRT context; missing is not the same as 0 %.
        if usdt_premium_dev is None:
            ev["premium_dev"] = None
        else:
            available.add("macro")
            ev["premium_dev"] = usdt_premium_dev
            if usdt_premium_dev > 0.04:
                mac = 40
                vetoes.append("premium-stretched")
            elif usdt_premium_dev < -0.04:
                mac = 62
                ev["cheap_irt"] = True
            else:
                mac = 55

        # unlocks / vesting — placeholder for calendar integration
        if base in {"XYZ"}:  # demo chain
            vetoes.append("unlock-7d>5%")

        components = {"market": mkt, "tokenomics": tok, "onchain": onc,
                      "sentiment": sen, "macro": mac}
        weight_total = sum(self.WEIGHTS[name] for name in available)
        if weight_total > 0:
            # Unknown is not neutral evidence. Reweight only measured components
            # and publish exactly which ones survived.
            score = sum(self.WEIGHTS[name] * components[name] for name in available) / weight_total
            # Penalty-only by design (external audit 2026-11-02, F4): depth
            # above 50 can never raise the score, only below-50 depth can
            # lower it. On the scan path `nobil_depth_score` is liquidity_score
            # = 50 + 4*log10(volume+1) >= 50, so this is a no-op there; it only
            # bites callers that pass a genuinely thin book. A symmetric bonus
            # remains an open product decision — it would move every live FA
            # score upward, so it is not slipped in behind a refactor.
            score += min(0.0, (nobil_depth_score - 50) * 0.2)
        else:
            score = 50.0
        score = max(0, min(100, round(score, 1)))
        ev["score_basis"] = {
            "available_components": sorted(available),
            "weight_total": round(weight_total, 4),
            "renormalized": weight_total < 1.0,
            "nobitex_depth_score": nobil_depth_score,
            "depth_adjustment": "penalty-only",
        }

        # ADR-0025: three states, not two. A symbol no provider is mapped for used
        # to leave here as `profile: "live"` and `fresh: True`, so a score built
        # from five neutral 50s and one market-wide Fear&Greed was counted as a
        # measurement (measured: "XYZIRT" -> 52.6, live, evidence {fear_greed: 51}).
        # The score itself does not change: only the claim about it does.
        # `cg` is the mapped provider id for this base asset; empty means no
        # provider is mapped at all, which is what `none` now says out loud.
        mapped = bool(cg)
        if used_fallback and base in FALLBACK_FA_PROFILES:
            ev["profile"] = "fallback"
        elif not mapped:
            ev["profile"] = "none"
        elif cg_live:
            ev["profile"] = "live"
        else:
            ev["profile"] = "unavailable"
        res = FAResult(score=score, market=mkt, tokenomics=tok, onchain=onc, sentiment=sen, macro=mac,
                       vetoes=vetoes, evidence=ev, fresh=cg_live)
        VETO_CACHE[cache_key] = (time.time(), list(vetoes))
        FA_CACHE[cache_key] = (time.time(), res)
        return res


FA_ENGINE = FAEngine()
__all__ = ["FA_ENGINE", "FAResult", "norm_base"]
