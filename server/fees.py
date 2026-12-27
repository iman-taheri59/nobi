"""The one place a trading fee is written down — now per market and per role.

Before this module the paper broker, the backtester, the allocation route and the
browser bundle each charged the same flat 0.2 % per leg. Nobitex does not charge
a flat rate: the fee depends on **the quote market** (تومانی/IRT vs تتری/USDT),
on **maker vs taker**, and on the **30-day volume tier**, which changes daily.

The schedule below was transcribed from <https://nobitex.ir/pricing/> on
2026-12-27 (per-leg, as a fraction of notional):

===========  =============  =============  ============  ============
tier         IRT maker      IRT taker      USDT maker    USDT taker
===========  =============  =============  ============  ============
base         0.25 %         0.25 %         0.10 %        0.13 %
vip1         0.17 %         0.20 %         0.095 %       0.12 %
vip2         0.15 %         0.19 %         0.09 %        0.11 %
vip3         0.125 %        0.175 %        0.08 %        0.10 %
vip4         0.10 %         0.155 %        0.07 %        0.10 %
vip5         0.09 %         0.145 %        0.065 %       0.095 %
vip6         0.08 %         0.135 %        0.06 %        0.09 %
===========  =============  =============  ============  ============

Configuration, all optional and read once at import (``configure()`` re-reads):

- ``NBX_FEE_TIER`` — ``base``, ``vip1`` … ``vip6``. Selects the whole row. The
  tier is decided by the account's 30-day volume, so an operator whose volume
  grows must move this number; nothing here can discover it.
- ``NBX_FEE_USDT_TAKER``, ``NBX_FEE_USDT_MAKER``, ``NBX_FEE_IRT_TAKER``,
  ``NBX_FEE_IRT_MAKER`` — per-leg fractions that override a single cell after the
  tier is applied (e.g. a negotiated VIP rate, or a zero-fee promotion).
- ``NBX_FEE_TIER_VERIFIED`` — mark the tier as confirmed against the exchange
  panel instead of assumed.

Every value is validated: a non-finite, negative or implausibly large rate is
refused with a warning and the previous value kept, because a silently wrong fee
is exactly the class of bug this module exists to prevent.

``FEE_PCT`` remains as the default single rate — the USDT taker rate — for the
callers that genuinely cannot tell the market apart (the browser bundle, a
backtest scenario with no symbol). Anything that knows its symbol should call
:func:`per_leg` or :func:`round_trip_pct` instead.
"""
from __future__ import annotations

import logging
import math
import os
from typing import Any

log = logging.getLogger(__name__)

MARKETS: tuple[str, ...] = ("USDT", "IRT")
ROLES: tuple[str, ...] = ("maker", "taker")
TIER_NAMES: tuple[str, ...] = ("base", "vip1", "vip2", "vip3", "vip4", "vip5", "vip6")

#: Per-leg fee fractions by tier → market → role. Transcribed from the official
#: page; keep the ordering and rounding exactly as published.
TIER_TABLE: dict[str, dict[str, dict[str, float]]] = {
    "base": {"USDT": {"maker": 0.0010, "taker": 0.0013}, "IRT": {"maker": 0.0025, "taker": 0.0025}},
    "vip1": {"USDT": {"maker": 0.00095, "taker": 0.0012}, "IRT": {"maker": 0.0017, "taker": 0.0020}},
    "vip2": {"USDT": {"maker": 0.00090, "taker": 0.0011}, "IRT": {"maker": 0.0015, "taker": 0.0019}},
    "vip3": {"USDT": {"maker": 0.00080, "taker": 0.0010}, "IRT": {"maker": 0.00125, "taker": 0.00175}},
    "vip4": {"USDT": {"maker": 0.00070, "taker": 0.0010}, "IRT": {"maker": 0.0010, "taker": 0.00155}},
    "vip5": {"USDT": {"maker": 0.00065, "taker": 0.00095}, "IRT": {"maker": 0.00090, "taker": 0.00145}},
    "vip6": {"USDT": {"maker": 0.00060, "taker": 0.00090}, "IRT": {"maker": 0.00080, "taker": 0.00135}},
}

DEFAULT_TIER = "base"
DEFAULT_MARKET = "USDT"

#: Sanity ceiling: no realistic retail tier reaches 5 % per leg. Anything above
#: it is treated as a typo (percent written as a fraction, say) and refused.
MAX_PER_LEG = 0.05

CURRENT_SOURCE = "nobitex-pricing-2026-12-27"


def market_of(symbol: str | None, price_contract: str | None = None) -> str:
    """Which quote market ``symbol`` settles in.

    ``price_contract`` wins when it names a known market (the journal stores it
    for rows whose symbol alone is ambiguous). Otherwise the suffix decides:
    ``*IRT`` is the toman market, everything else is treated as USDT — which is
    what the exchange's own symbol list does.
    """
    for candidate in (price_contract, symbol):
        if not candidate:
            continue
        text = str(candidate).strip().upper()
        if text in MARKETS:
            return text
        if text.endswith("IRT"):
            return "IRT"
        if text.endswith("USDT") or text.endswith("USD"):
            return "USDT"
    return DEFAULT_MARKET


def _valid_rate(value: Any) -> float | None:
    try:
        rate = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(rate):  # NaN / ±inf
        return None
    if rate < 0 or rate >= MAX_PER_LEG:
        return None
    return rate


def _env_overrides() -> dict[str, float]:
    out: dict[str, float] = {}
    for market in MARKETS:
        for role in ROLES:
            name = f"NBX_FEE_{market}_{role.upper()}"
            raw = os.getenv(name)
            if raw is None or not str(raw).strip():
                continue
            rate = _valid_rate(raw)
            if rate is None:
                log.warning("%s must be a fraction in [0, %.3f), got %r — keeping the schedule value",
                            name, MAX_PER_LEG, raw)
                continue
            out[f"{market}_{role.upper()}"] = rate
    return out


#: Mutable state, replaced by :func:`configure`.
_RATES: dict[str, dict[str, float]] = {}
_TIER: str = DEFAULT_TIER
_OVERRIDES: dict[str, float] = {}
_VERIFIED: bool = False


def _rebuild() -> None:
    global _RATES, _TIER, _OVERRIDES, _VERIFIED, FEE_PCT, FEE_SOURCE, FEE_ACCOUNT_TIER_VERIFIED
    rates = {market: dict(TIER_TABLE[_TIER][market]) for market in MARKETS}
    for key, rate in _OVERRIDES.items():
        market, role = key.split("_", 1)
        rates[market][role.lower()] = rate
    _RATES = rates
    #: Per-leg default for callers that cannot tell the market apart.
    FEE_PCT = rates[DEFAULT_MARKET]["taker"]
    FEE_ACCOUNT_TIER_VERIFIED = _VERIFIED
    suffix = "" if _VERIFIED else "-unverified"
    overridden = "+" + ",".join(sorted(_OVERRIDES)) if _OVERRIDES else ""
    FEE_SOURCE = f"{CURRENT_SOURCE}:tier={_TIER}{overridden}{suffix}"


def configure(*, tier: str | None = None, overrides: dict[str, float] | None = None,
              verified: bool | None = None) -> dict[str, Any]:
    """Set the tier and/or per-cell overrides, validate, and return a snapshot.

    Invalid input never raises into a caller that is merely importing this
    module: an unknown tier keeps the previous one, an out-of-range rate is
    dropped with a warning. :func:`describe` is what a UI should render.
    """
    global _TIER, _OVERRIDES, _VERIFIED
    if tier is not None:
        name = str(tier).strip().lower()
        if name in TIER_TABLE:
            _TIER = name
        else:
            log.warning("NBX_FEE_TIER must be one of %s, got %r — keeping %s",
                        ", ".join(TIER_NAMES), tier, _TIER)
    if overrides:
        merged = dict(_OVERRIDES)
        for key, value in overrides.items():
            market, _, role = str(key).upper().partition("_")
            if market not in MARKETS or role.lower() not in ROLES:
                log.warning("fee override key %r must look like USDT_TAKER", key)
                continue
            rate = _valid_rate(value)
            if rate is None:
                log.warning("fee override %s must be a fraction in [0, %.3f), got %r — ignored",
                            key, MAX_PER_LEG, value)
                continue
            merged[f"{market}_{role}"] = rate
        _OVERRIDES = merged
    if verified is not None:
        _VERIFIED = bool(verified)
    _rebuild()
    return describe()


def reset() -> dict[str, Any]:
    """Drop every runtime override and re-read the environment.

    ``configure`` merges rather than replaces, so a one-off what-if override
    would otherwise live until the process restarts. Tests call this between
    cases; an operator never needs it (the env is the configuration).
    """
    global _TIER, _OVERRIDES, _VERIFIED
    _TIER = DEFAULT_TIER
    _OVERRIDES = {}
    _VERIFIED = False
    return configure(tier=os.getenv("NBX_FEE_TIER"), overrides=_env_overrides(),
                     verified=_env_verified())


def per_leg(market: str | None = None, role: str = "taker", *,
            symbol: str | None = None, price_contract: str | None = None) -> float:
    """Per-leg fee fraction for a market (or, via ``symbol``, for its market)."""
    if market is None:
        market = market_of(symbol, price_contract)
    market_key = str(market).strip().upper()
    if market_key not in MARKETS:
        market_key = market_of(market)
    role_key = str(role).strip().lower()
    if role_key not in ROLES:
        role_key = "taker"
    return _RATES[market_key][role_key]


def round_trip(market: str | None = None, *, entry_role: str = "taker",
               exit_role: str = "taker", symbol: str | None = None,
               price_contract: str | None = None) -> float:
    """Both legs, as a fraction of notional (entry + exit)."""
    return (per_leg(market, entry_role, symbol=symbol, price_contract=price_contract)
            + per_leg(market, exit_role, symbol=symbol, price_contract=price_contract))


def round_trip_pct(market: str | None = None, **kwargs: Any) -> float:
    """Both legs in **percent** — the unit the journal stores in ``fee_pct``."""
    return round(round_trip(market, **kwargs) * 100.0, 6)


def rates() -> dict[str, dict[str, float]]:
    """A copy of the live schedule, safe to serialise."""
    return {market: dict(roles) for market, roles in _RATES.items()}


def describe() -> dict[str, Any]:
    """Everything an operator or a UI needs to say *which* fee is in force."""
    return {
        "tier": _TIER,
        "tiers": list(TIER_NAMES),
        "rates": rates(),
        "overrides": dict(_OVERRIDES),
        "source": FEE_SOURCE,
        "pricing_url": "https://nobitex.ir/pricing/",
        "tier_verified": FEE_ACCOUNT_TIER_VERIFIED,
        "default_market": DEFAULT_MARKET,
        "env": ["NBX_FEE_TIER", "NBX_FEE_USDT_TAKER", "NBX_FEE_USDT_MAKER",
                "NBX_FEE_IRT_TAKER", "NBX_FEE_IRT_MAKER", "NBX_FEE_TIER_VERIFIED"],
        "round_trip_pct": {market: round_trip_pct(market) for market in MARKETS},
    }


def tier_table() -> dict[str, dict[str, dict[str, float]]]:
    """The published schedule, for docs, tests and the settings panel."""
    return {tier: {market: dict(roles) for market, roles in row.items()}
            for tier, row in TIER_TABLE.items()}


def _env_verified() -> bool:
    raw = (os.getenv("NBX_FEE_TIER_VERIFIED") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


#: The paper account's starting equity in USD when `NBX_EQUITY_USD` is unset.
#: Every install example ships the same default; the deployer decides the real
#: capital with that variable.
DEFAULT_EQUITY_USD: float = 100_000.0

# Populate the module state at import. Assigned here so the names exist even if
# a future edit reorders the definitions above.
FEE_PCT: float = 0.0
FEE_SOURCE: str = CURRENT_SOURCE
FEE_ACCOUNT_TIER_VERIFIED: bool = False
_rebuild()
configure(tier=os.getenv("NBX_FEE_TIER"), overrides=_env_overrides(), verified=_env_verified())
