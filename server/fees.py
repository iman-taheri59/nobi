"""The one place a trading fee is written down — per market, set directly.

Before this module the paper broker, the backtester, the allocation route and the
browser bundle each charged the same flat 0.2 % per leg. Nobitex does not charge
a flat rate: the fee depends on **the quote market** (تومانی/IRT vs تتری/USDT)
and on **maker vs taker**.

For reference, the published schedule (per-leg, fraction of notional,
<https://nobitex.ir/pricing/>, transcribed 2026-12-27). ``PUBLISHED["base"]`` is
what this module defaults to:

===========  =============  =============  ============  ============
volume tier  IRT maker      IRT taker      USDT maker    USDT taker
===========  =============  =============  ============  ============
base         0.25 %         0.25 %         0.10 %        0.13 %
vip1         0.17 %         0.20 %         0.095 %       0.12 %
vip2         0.15 %         0.19 %         0.09 %        0.11 %
vip3         0.125 %        0.175 %        0.08 %        0.10 %
vip4         0.10 %         0.155 %        0.07 %        0.10 %
vip5         0.09 %         0.145 %        0.065 %       0.095 %
vip6         0.08 %         0.135 %        0.06 %        0.09 %
===========  =============  =============  ============  ============

The tier is decided by the account's 30-day volume, on the exchange's own
schedule. **There is deliberately no tier setting here:** the operator reads the
four numbers off the panel (or off the table above) and sets them. One knob per
number, and no indirection between "which tier am I" and "which rate is actually
charged".

Configuration, all optional and read once at import (``reset()`` re-reads):

- ``NBX_FEE_USDT_TAKER``, ``NBX_FEE_USDT_MAKER``, ``NBX_FEE_IRT_TAKER``,
  ``NBX_FEE_IRT_MAKER`` — per-leg fractions, e.g. ``0.0011`` for 0.11 %.

A value that cannot be understood (negative, non-finite, >= 5 %) is refused with a
warning and the default kept, because a silently wrong fee is exactly the class of
bug this module exists to prevent. :func:`describe` reports which of the four are
still at their default, so a report can say whether the cost model is the
published baseline or the operator's own numbers.
"""
from __future__ import annotations

import logging
import math
import os
from typing import Any

log = logging.getLogger(__name__)

MARKETS: tuple[str, ...] = ("USDT", "IRT")
ROLES: tuple[str, ...] = ("maker", "taker")

#: The published schedule, kept for reference and for copying a row into the
#: environment when the account's tier moves. Nothing selects a row from it.
PUBLISHED: dict[str, dict[str, dict[str, float]]] = {
    "base": {"USDT": {"maker": 0.0010, "taker": 0.0013}, "IRT": {"maker": 0.0025, "taker": 0.0025}},
    "vip1": {"USDT": {"maker": 0.00095, "taker": 0.0012}, "IRT": {"maker": 0.0017, "taker": 0.0020}},
    "vip2": {"USDT": {"maker": 0.00090, "taker": 0.0011}, "IRT": {"maker": 0.0015, "taker": 0.0019}},
    "vip3": {"USDT": {"maker": 0.00080, "taker": 0.0010}, "IRT": {"maker": 0.00125, "taker": 0.00175}},
    "vip4": {"USDT": {"maker": 0.00070, "taker": 0.0010}, "IRT": {"maker": 0.0010, "taker": 0.00155}},
    "vip5": {"USDT": {"maker": 0.00065, "taker": 0.00095}, "IRT": {"maker": 0.00090, "taker": 0.00145}},
    "vip6": {"USDT": {"maker": 0.00060, "taker": 0.00090}, "IRT": {"maker": 0.00080, "taker": 0.00135}},
}

#: The four numbers actually charged before any environment override: **the
#: published base tier** (30-day volume < 100 M toman), i.e. 0.10 %/0.13 % on the
#: USDT book and 0.25 %/0.25 % on the toman book. An operator on a higher tier
#: replaces them with `NBX_FEE_*`; leaving them unset is a deliberate statement
#: that the account is still on the base tier, and `defaulted()` says so.
DEFAULTS: dict[str, dict[str, float]] = {
    market: dict(roles) for market, roles in PUBLISHED["base"].items()
}

DEFAULT_MARKET = "USDT"

#: Sanity ceiling: no realistic retail rate reaches 5 % per leg. Anything above
#: it is treated as a typo (percent written as a fraction, say) and refused.
MAX_PER_LEG = 0.05

#: Source of the verified base-tier rates. Re-fetched from
#: https://nobitex.ir/pricing on 2027-01-01: the **base** tier row (30-day
#: volume < 100 M toman) reads IRT 0.25 %/0.25 % and USDT 0.10 %/0.13 %,
#: i.e. exactly the published numbers already held in DEFAULTS — the
#: baseline tier needed no change. A different tier's row is copied into the
#: environment only when the operator's account volume moves it up.
CURRENT_SOURCE = "nobitex-pricing-2027-01-01"


def _valid_rate(value: Any) -> float | None:
    try:
        rate = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(rate):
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
                log.warning("%s must be a fraction in [0, %.3f), got %r — keeping the default",
                            name, MAX_PER_LEG, raw)
                continue
            out[f"{market}_{role.upper()}"] = rate
    return out


def _all_keys() -> list[str]:
    return [f"{market}_{role.upper()}" for market in MARKETS for role in ROLES]


#: Mutable state, replaced by :func:`configure` / :func:`reset`.
_RATES: dict[str, dict[str, float]] = {}
_OVERRIDES: dict[str, float] = {}


def _rebuild() -> None:
    global _RATES, FEE_PCT, FEE_SOURCE, FEE_ACCOUNT_TIER_VERIFIED
    rates = {market: dict(DEFAULTS[market]) for market in MARKETS}
    for key, rate in _OVERRIDES.items():
        market, role = key.split("_", 1)
        rates[market][role.lower()] = rate
    _RATES = rates
    #: Per-leg default for callers that cannot tell the market apart.
    FEE_PCT = rates[DEFAULT_MARKET]["taker"]
    # Kept for the callers that ask "is this an assumption?" — true only once the
    # operator has set all four rates themselves.
    FEE_ACCOUNT_TIER_VERIFIED = not defaulted()
    FEE_SOURCE = CURRENT_SOURCE + (":custom" if _OVERRIDES else ":defaults")


def defaulted() -> list[str]:
    """Which of the four rates are still the published default.

    ``[]`` means every rate was set by the operator; ``["IRT_MAKER"]`` means that
    one cell is still the published baseline.
    """
    return sorted(key for key in _all_keys() if key not in _OVERRIDES)


def configure(*, overrides: dict[str, float] | None = None) -> dict[str, Any]:
    """Apply per-cell overrides, validate, and return a snapshot.

    Invalid input never raises into a caller that is merely importing this module:
    an unknown key or an out-of-range rate is dropped with a warning.
    """
    global _OVERRIDES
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
    _rebuild()
    return describe()


def reset() -> dict[str, Any]:
    """Drop every runtime override and re-read the environment."""
    global _OVERRIDES
    _OVERRIDES = {}
    return configure(overrides=_env_overrides())


def market_of(symbol: str | None, price_contract: str | None = None) -> str:
    """Which quote market ``symbol`` settles in.

    ``price_contract`` wins when it names a known market (the journal stores it
    for rows whose symbol alone is ambiguous). Otherwise the suffix decides:
    ``*IRT`` is the toman market and everything else is treated as the USDT book,
    which is what the exchange's own symbol list does.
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
        "rates": rates(),
        "defaulted": defaulted(),
        "overrides": dict(_OVERRIDES),
        "source": FEE_SOURCE,
        "pricing_url": "https://nobitex.ir/pricing/",
        "default_market": DEFAULT_MARKET,
        "env": ["NBX_FEE_USDT_TAKER", "NBX_FEE_USDT_MAKER",
                "NBX_FEE_IRT_TAKER", "NBX_FEE_IRT_MAKER"],
        "round_trip_pct": {market: round_trip_pct(market) for market in MARKETS},
    }


def published_schedule() -> dict[str, dict[str, dict[str, float]]]:
    """The exchange's published rows, for docs and for copying one into env."""
    return {tier: {market: dict(roles) for market, roles in row.items()}
            for tier, row in PUBLISHED.items()}


#: The paper account's starting equity in USD when `NBX_EQUITY_USD` is unset.
#: Every install example ships the same default; the deployer decides the real
#: capital with that variable.
DEFAULT_EQUITY_USD: float = 100_000.0

# Populate the module state at import. Declared before `_rebuild` runs so the
# names exist even if a future edit reorders the definitions above.
FEE_PCT: float = 0.0
FEE_SOURCE: str = CURRENT_SOURCE
FEE_ACCOUNT_TIER_VERIFIED: bool = False
_rebuild()
configure(overrides=_env_overrides())
