"""
Risk engine & position sizing (ADR-0008).

Computes ATR-based sizing, applies global caps, evaluates gate violations,
produces a per-trade risk plan. Same math is used by paper + live brokers.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from itertools import pairwise


@dataclass
class RiskPlan:
    symbol: str
    action: str
    entry: float
    stop: float
    tp1: float
    tp2: float
    rr_ratio: float
    size_quote: float
    risk_pct: float
    warnings: list[str] = field(default_factory=list)
    blocked: bool = False
    risk_budget_pct: float = 0.0


#: Reward-to-risk below this is flagged on the plan. It is a policy line, not
#: an account setting, so it lives here as a constant — and `/api/risk/state`
#: publishes it, because the dashboard must not keep its own copy of the number
#: it warns about.
MIN_RR = 1.5

# ADR-0008 §2.4 timing and the explicitly approved risk-tier ladder.  The
# ladder is a multiplier of the configured base risk_pct, not a compounding
# multiplier of the already-reduced value.  The absolute floor prevents the
# bottom tier from silently going below the ADR's 0.25% minimum.
DAILY_HALT_S = 24 * 60 * 60
CONSECUTIVE_COOLDOWN_S = 48 * 60 * 60
RISK_TIER_MULTIPLIERS: tuple[float, ...] = (1.0, 0.75, 0.5, 0.25)
MIN_RISK_PCT = 0.25
#: Bump when the §2.4 event/resume semantics change so backtest provenance
#: cannot make an old and a new risk policy look like the same configuration.
RISK_POLICY_VERSION = "adr0008-2.4-resume-baseline-v1"

#: Take-profit levels as multiples of the stop distance: (tp1, tp2). The last one
#: is the plan's reward-to-risk ratio. This is the shared default for live,
#: Paper, Journal and the backtester. Walk-forward may explicitly search other
#: values on train data; `NBX_RR_LEVELS` changes the deployed policy — see
#: ADR-0008 §6.
DEFAULT_RR_LEVELS: tuple[float, ...] = (1.2, 2.0)


DEFAULT_RISK_K = 2.0
#: ADR-0050: the stop multiplier is one setting, read here and nowhere else.
#: Bounds are deliberate — below 1×ATR a 15m stop is noise, above 5× the
#: position is too small to matter — and a bad value raises like a bad ladder.
RISK_K_BOUNDS = (1.0, 5.0)


def parse_risk_k(raw: str | None) -> float:
    """`"3"` → `3.0`; empty → default; anything outside the bounds raises."""
    if raw is None or not str(raw).strip():
        return DEFAULT_RISK_K
    try:
        k = float(str(raw).strip())
    except ValueError as exc:
        raise ValueError(f"NBX_RISK_K={raw!r} is not a number") from exc
    lo, hi = RISK_K_BOUNDS
    if not (lo <= k <= hi) or k != k:
        raise ValueError(f"NBX_RISK_K={raw!r} must be between {lo:g} and {hi:g}")
    return k


def parse_rr_levels(raw: str | None) -> tuple[float, ...]:
    """`"1.5,2.5"` → `(1.5, 2.5)`; anything unusable raises.

    A wrong take-profit ladder is a silent change in trading behaviour, so this
    refuses rather than guesses: two or more levels, all positive, strictly
    increasing. The caller decides whether a bad value is fatal (the server logs
    it and keeps the default) — the parser never returns a half-understood
    ladder.
    """
    if raw is None or not str(raw).strip():
        return DEFAULT_RR_LEVELS
    parts = [p.strip() for p in str(raw).replace(";", ",").split(",") if p.strip()]
    try:
        levels = tuple(float(p) for p in parts)
    except ValueError as exc:
        raise ValueError(f"NBX_RR_LEVELS is not a list of numbers: {raw!r}") from exc
    if len(levels) < 2:
        raise ValueError(f"NBX_RR_LEVELS needs at least two levels, got {raw!r}")
    if any(not math.isfinite(v) or v <= 0 for v in levels):
        # `nan` slips past every comparison, which is exactly the value a
        # broken config would produce quietly.
        raise ValueError(f"NBX_RR_LEVELS must be finite and positive, got {raw!r}")
    if any(b <= a for a, b in pairwise(levels)):
        raise ValueError(f"NBX_RR_LEVELS must be strictly increasing, got {raw!r}")
    return levels


@dataclass
class RiskConfig:
    equity: float
    risk_pct: float = 0.75            # % equity per trade (default 0.75%)
    max_concurrent: int = 5
    max_single_asset_pct: float = 25.0
    max_heat_pct: float = 6.0
    min_cash_pct: float = 10.0
    risk_k_multiplier: float = 2.0     # stop distance = k * ATR
    max_risk_pct: float = 2.0          # hard ceiling
    #: Take-profit levels as multiples of the stop distance: (tp1, tp2). The
    #: last one is the plan's reward-to-risk ratio, so this is the only number
    #: that can put a plan below `MIN_RR`. It used to be a literal default in
    #: `_tp`, which made the "low-rr" warning unreachable — a check that could
    #: never fire is a comment pretending to be a gate.
    rr_levels: tuple[float, ...] = DEFAULT_RR_LEVELS
    #: Kill-switch thresholds. These used to be literals in two places inside
    #: `RiskEngine` (`triggers` and the direct `evaluate` latch), so an
    #: operator who tuned one of them in config would have been silently
    #: ignored. Positive numbers; `triggers` negates them when comparing.
    daily_loss_pct: float = 3.0     # % equity daily loss that latches halt
    weekly_loss_pct: float = 6.0    # % equity weekly loss that latches halt
    consecutive_sl: int = 3         # consecutive full-stop closes that latch


@dataclass
class Gate:
    """One admission rule, with the numbers that decided it."""
    id: str
    ok: bool
    value: float | None = None
    limit: float | None = None
    detail: str = ""


@dataclass
class Preflight:
    """What would happen to the account if this order were placed.

    Pure data: no I/O, no state change. The paper broker runs it to decide
    whether to accept an order, and `/api/risk/whatif` runs it to *show* the
    same decision before it is placed. One implementation, so the preview
    cannot disagree with the executor — a preview that lies is worse than no
    preview, because it is believed.
    """
    equity: float
    notional_usd: float
    fee_usd: float
    risk_usd: float
    risk_pct: float
    heat_before: float
    heat_after: float
    max_heat: float
    open_positions: int
    max_concurrent: int
    cash_before: float
    cash_after: float
    min_cash: float
    loss_at_stop_usd: float
    gates: list[Gate] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return any(not g.ok for g in self.gates)

    def first_block(self) -> Gate | None:
        return next((g for g in self.gates if not g.ok), None)

    def summary(self) -> dict:
        first_block = self.first_block()
        return {
            "equity": round(self.equity, 2),
            "notional_usd": round(self.notional_usd, 2),
            "fee_usd": round(self.fee_usd, 2),
            "risk_usd": round(self.risk_usd, 2),
            "risk_pct": round(self.risk_pct, 3),
            "heat_before": round(self.heat_before, 3),
            "heat_after": round(self.heat_after, 3),
            "max_heat": self.max_heat,
            "heat_headroom_pct": round(max(0.0, self.max_heat - self.heat_after), 3),
            "open_positions": self.open_positions,
            "max_concurrent": self.max_concurrent,
            "slots_left": max(0, self.max_concurrent - self.open_positions - 1),
            "cash_before": round(self.cash_before, 2),
            "cash_after": round(self.cash_after, 2),
            "min_cash": round(self.min_cash, 2),
            "loss_at_stop_usd": round(self.loss_at_stop_usd, 2),
            "loss_at_stop_pct_of_equity": round(
                self.loss_at_stop_usd / self.equity * 100 if self.equity else 0.0, 3),
            "blocked": self.blocked,
            "blocked_by": (first_block.id if first_block else None),
            "gates": [{"id": g.id, "ok": g.ok, "value": None if g.value is None else round(g.value, 3),
                       "limit": None if g.limit is None else round(g.limit, 3),
                       "detail": g.detail} for g in self.gates],
        }


def preflight(*, equity: float, cash: float, open_heat: float, open_positions: int,
              concurrent_limit: int, max_heat_pct: float, min_cash_pct: float,
              max_single_asset_pct: float, risk_pct_cap: float,
              halted: bool, notional_usd: float, fee_usd: float,
              risk_usd: float, min_notional_usd: float = 0.0,
              market_closed: bool = False) -> Preflight:
    """Evaluate every admission gate for one candidate order.

    Mirrors the checks in `PaperBroker.place_limit` exactly — same order, same
    thresholds, same arithmetic. If they ever diverge, the what-if panel starts
    promising trades the broker will reject.
    """
    equity = max(float(equity or 0.0), 1e-9)
    risk_pct = float(risk_usd) / equity * 100
    heat_before = float(open_heat or 0.0)
    # A rejected order must not move heat; report the projected value anyway and
    # let the gate list explain why it would not happen.
    heat_after = heat_before + risk_pct
    min_cash = float(min_cash_pct) / 100 * equity
    cash_after = float(cash) - (notional_usd + fee_usd)

    gates = [
        Gate("halted", not halted, None, None,
             "kill switch is armed" if halted else ""),
        # From the exchange documentation: a market can be temporarily closed
        # (`isClosed` on /market/stats, `MarketClosed` on order placement). A
        # paper fill in a closed market is a fill that could not have happened.
        Gate("market-closed", not market_closed, None, None,
             "the exchange reports this market as closed" if market_closed else ""),
        Gate("concurrent-cap", open_positions < concurrent_limit,
             float(open_positions), float(concurrent_limit),
             f"{open_positions} of {concurrent_limit} slots in use"),
        Gate("cash-present", float(cash) > 0, float(cash), 0.0,
             "paper account is empty" if float(cash) <= 0 else ""),
        # A size computed as exactly `cap` is not "over the cap"; floating
        # division made 25% of equity a hair larger than 25% of equity.
        Gate("single-asset-cap", notional_usd <= max_single_asset_pct / 100 * equity * (1 + 1e-9),
             notional_usd / equity * 100, float(max_single_asset_pct),
             f"notional {notional_usd / equity * 100:.2f}% of equity"),
        # `SmallOrder` on the exchange: 3,000,000 Rial or 11 USDT depending on
        # the quote. Default 0 keeps older callers working unchanged.
        Gate("min-notional",
             notional_usd >= float(min_notional_usd) - 1e-9,
             notional_usd, float(min_notional_usd),
             # The detail explains a *failure*; printing it on a passing gate
             # made the panel say "$25,000 is below the minimum ($2.95)".
             (f"${notional_usd:,.2f} is below the exchange minimum "
              f"(${min_notional_usd:,.2f})"
              if min_notional_usd and notional_usd < min_notional_usd - 1e-9 else "")),
        # The broker allows 5 % slack over the configured per-trade risk; the
        # preview has to allow the same or it will block trades that fill.
        Gate("risk-cap", risk_pct <= float(risk_pct_cap) * 1.05,
             risk_pct, float(risk_pct_cap),
             f"this order risks {risk_pct:.2f}% of equity"),
        Gate("heat-cap", heat_after <= float(max_heat_pct), heat_after, float(max_heat_pct),
             f"heat {heat_before:.2f}% + {risk_pct:.2f}% = {heat_after:.2f}%"),
        Gate("min-cash", cash_after >= min_cash, cash_after, min_cash,
             f"cash after the order ${cash_after:,.2f}, floor ${min_cash:,.2f}"),
        Gate("funds", cash_after >= 0, cash_after, 0.0,
             f"needs ${notional_usd + fee_usd:,.2f}, available ${cash:,.2f}"),
    ]
    return Preflight(
        equity=equity, notional_usd=notional_usd, fee_usd=fee_usd,
        risk_usd=risk_usd, risk_pct=risk_pct,
        heat_before=heat_before, heat_after=heat_after,
        max_heat=float(max_heat_pct), open_positions=int(open_positions),
        max_concurrent=int(concurrent_limit), cash_before=float(cash),
        cash_after=cash_after, min_cash=min_cash,
        # Losing the full stop distance plus the entry fee is the real worst
        # case; quoting only the stop distance understates it.
        loss_at_stop_usd=float(risk_usd) + float(fee_usd),
        gates=gates,
    )


class RiskEngine:
    def __init__(self, cfg: RiskConfig):
        self.cfg = cfg
        self.open_heat: float = 0.0
        self.cluster_exposure: dict = {}
        self.asset_exposure: dict = {}
        self.daily_pnl: float = 0.0
        self.weekly_pnl: float = 0.0
        self.consecutive_sl: int = 0
        self.trigger_reasons: list[str] = []
        self.halted = False
        #: When an operator last cleared the kill switch, as a unix timestamp.
        #: The daily/weekly/streak windows restart here, because the trigger
        #: inputs are *derived* from retained exit events rather than stored as
        #: counters: clearing the latch alone left the three losing closed
        #: positions in place, so `consecutive_sl >= 3` was true again on the
        #: next scan and `resume` re-armed the halt within one cycle.
        self.resumed_at: float = 0.0
        # §2.4 state is explicit and persistent; a date rollover must not be
        # able to erase a weekly halt or an operator's manual halt.
        self.manual_halt: bool = False
        self.daily_halt_until: float = 0.0
        self.weekly_halt: bool = False
        self.weekly_halt_at: float = 0.0
        self.consecutive_cooldown_until: float = 0.0
        self.consecutive_floor: float = 0.0
        self.last_risk_tier_drop_at: float = 0.0
        self.risk_tier: int = 0
        self.review_note: str = ""
        self.reviewed_at: float = 0.0
        # A repeated read is not a new loss/stop event.  Keep independent
        # observations: a weekly PnL movement must not re-arm an unchanged daily
        # loss, and a PnL movement must not re-drop a tier for an unchanged
        # consecutive-stop streak.  `close_trade` and the broker supply new
        # observations whenever their respective inputs change.
        self._last_daily_input: float | None = None
        self._last_weekly_input: float | None = None
        self._last_consecutive_input: int | None = None

    @property
    def risk_tier_multiplier(self) -> float:
        """Multiplier for the current trading-risk tier (not fee tier)."""
        index = max(0, min(int(self.risk_tier), len(RISK_TIER_MULTIPLIERS) - 1))
        return RISK_TIER_MULTIPLIERS[index]

    @property
    def effective_risk_pct(self) -> float:
        """Risk budget after the approved tier drop, in percent of equity.

        Never raise a deliberately small configured risk budget to the absolute
        floor; the floor is a ceiling on reduction, not a reason to increase it.
        """
        base = max(0.0, float(self.cfg.risk_pct))
        floor = min(base, MIN_RISK_PCT)
        return max(floor, base * self.risk_tier_multiplier)

    def drop_risk_tier(self, now_ts: float | None = None) -> int:
        """Drop one tier once per consecutive-stop episode and return its index."""
        now = time.time() if now_ts is None else float(now_ts)
        if self.risk_tier < len(RISK_TIER_MULTIPLIERS) - 1:
            self.risk_tier += 1
            self.last_risk_tier_drop_at = now
        return self.risk_tier

    def _sync_halt(self, now: float, *, manual: bool = False) -> list[str]:
        """Synchronize the public latch with the currently active §2.4 reasons.

        ``manual_halt`` is explicit in new code.  The final fallback keeps a
        legacy state file that only had ``halted=true`` fail closed instead of
        silently releasing it during migration.
        """
        old_reasons = set(self.trigger_reasons)
        if "weekly-loss-halt" in old_reasons:
            self.weekly_halt = True
        legacy_manual = bool(self.halted and not old_reasons)
        if manual or self.manual_halt or "manual-halt" in old_reasons or legacy_manual:
            self.manual_halt = True
        reasons: list[str] = []
        if self.manual_halt:
            reasons.append("manual-halt")
        if self.daily_halt_until > now:
            reasons.append("daily-loss-halt")
        if self.weekly_halt:
            reasons.append("weekly-loss-halt")
        if self.consecutive_cooldown_until > now:
            reasons.append("consecutive-stop-halt")
        # Unknown legacy reasons are not permission to silently release a halt.
        # Keep them visible and fail-closed until an explicit resume; known
        # timed reasons above are still allowed to expire normally.
        known = {"manual-halt", "daily-loss-halt", "weekly-loss-halt",
                 "consecutive-stop-halt"}
        reasons.extend(sorted(str(r) for r in old_reasons if str(r) not in known))
        self.trigger_reasons = sorted(set(reasons))
        self.halted = bool(reasons)
        return reasons

    def _tp(self, entry: float, stop: float, side: str,
            rr_levels: tuple[float, ...] | None = None) -> tuple[float, float]:
        levels = rr_levels if rr_levels is not None else self.cfg.rr_levels
        dist = abs(entry - stop)
        if side == "buy":
            return entry + dist * levels[0], entry + dist * levels[-1]
        return entry - dist * levels[0], entry - dist * levels[-1]

    def evaluate(self, symbol: str, side: str, entry: float, atr: float, exec_tf="15m",
                 equity_quote: float | None = None, preview: bool = False) -> RiskPlan:
        """Size one trade.

        ``equity_quote`` is the account equity expressed in the *quote currency
        of the pair* (IRT for `*IRT`, USDT for `*USDT`). Without it, sizing an
        IRT pair against a USD balance mixes units and under-sizes by ~68,000x.

        ``preview=True`` answers "what would this trade size to?" without
        reserving heat. Previously the caller had to subtract the heat after
        the fact, which corrupted any concurrent request that read state in
        between.
        """
        warnings: list[str] = []
        # Preserve the original direct-engine contract: setting ``halted`` by
        # hand is a fail-closed signal even before a reason has been attached.
        # Do not run the legacy-reason migration on that transient flag; doing
        # so would turn a test/operator's temporary flag into a persistent
        # manual latch after the flag is cleared.
        if self.halted and not self.trigger_reasons:
            return RiskPlan(symbol, "blocked", entry, entry, entry, entry, 0.0, 0.0, 0.0,
                            ["kill-switch-armed"], True)
        # Evaluate the same timed latch used by the paper broker.  In
        # particular, an expired daily/cooldown latch must not remain armed
        # merely because ``halted`` was true on the previous scan.
        self.triggers(self.daily_pnl, self.weekly_pnl, self.consecutive_sl,
                      now_ts=time.time())
        if self.halted:
            warnings = ["kill-switch-armed", *self.trigger_reasons]
            return RiskPlan(symbol, "blocked", entry, entry, entry, entry, 0.0, 0.0, 0.0, warnings, True)

        equity = float(equity_quote) if equity_quote and equity_quote > 0 else self.cfg.equity
        # volatility-based size: risk / (2*ATR), using the effective tier budget
        configured_rp = self.effective_risk_pct
        risk_amt = equity * configured_rp / 100
        stop_dist = self.cfg.risk_k_multiplier * atr
        if stop_dist <= 0 or entry <= 0:
            return RiskPlan(symbol, "blocked", entry, entry, entry, entry, 0.0, 0.0, 0.0, ["bad-atr"], True)
        size_base = risk_amt / stop_dist
        size_quote = size_base * entry

        # precision guard (approximate — Nobitex steps usually safe to round 6)
        size_quote = float(f"{size_quote:.2f}")
        nominal_pct = size_quote / max(equity, 1e-9) * 100

        rp = configured_rp
        # Hard ceiling on per-trade risk. It existed in the config but nothing
        # read it, so a mis-set risk_pct could silently exceed the mandate.
        if rp > self.cfg.max_risk_pct:
            warnings.append("risk-pct-clamped")
            rp = self.cfg.max_risk_pct
            if risk_amt > 0 and configured_rp:
                size_quote *= rp / configured_rp
        if self.open_heat + rp > self.cfg.max_heat_pct:
            warnings.append("heat-cap-exceeded")
            previous_rp = rp
            rp = max(0, self.cfg.max_heat_pct - self.open_heat)
            # Shrink the order to whatever heat budget is left (was: only a
            # warning, which let the cap be exceeded silently).
            if risk_amt > 0:
                size_quote *= (rp / previous_rp) if previous_rp else 0

        # Enforce (not merely warn about) the per-asset exposure cap: shrink the
        # order to the cap instead of letting an outlier ATR produce a giant size.
        nominal_pct = size_quote / max(equity, 1e-9) * 100
        if nominal_pct > self.cfg.max_single_asset_pct:
            scale = self.cfg.max_single_asset_pct / nominal_pct
            size_quote = float(f"{size_quote * scale:.2f}")
            nominal_pct = self.cfg.max_single_asset_pct
            warnings.append("single-asset-cap-resized")
        if rp <= 0 or size_quote <= 0:
            return RiskPlan(symbol, "blocked", entry, entry, entry, entry, 0.0, 0.0, 0.0, warnings, True)

        stop = entry - stop_dist if side == "buy" else entry + stop_dist
        tp1, tp2 = self._tp(entry, stop, side)
        rr = abs((tp2 - entry) / (entry - stop))
        if rr < MIN_RR:
            # The token stays bare: the UI translates warnings by name and the
            # plan already carries the measured ratio in `rr_ratio`. Reachable
            # only through configuration — with `rr_levels` at its default 2.0
            # this branch is dead, which is why it never fired.
            warnings.append("low-rr")

        # Report/reserve risk of the FINAL capped notional, not the original
        # budget. Preserve enough precision for low-priced USDT pairs too.
        entry_out, stop_out = round(entry, 8), round(stop, 8)
        actual_risk = (abs(entry_out - stop_out) * (size_quote / entry_out)
                       / equity * 100) if entry_out > 0 else 0.0
        reported_risk = round(actual_risk, 6)
        if not preview:
            self.open_heat += reported_risk
        return RiskPlan(
            symbol=symbol,
            action="open",
            entry=entry_out,
            stop=stop_out,
            tp1=round(tp1, 8),
            tp2=round(tp2, 8),
            rr_ratio=round(rr, 2),
            size_quote=size_quote,
            risk_pct=reported_risk,
            risk_budget_pct=round(rp, 6),
            warnings=warnings,
            blocked=False,
        )

    def close_trade(self, risk_pct: float, pnl_pct: float):
        self.open_heat = max(0, self.open_heat - risk_pct)
        self.daily_pnl += pnl_pct
        self.weekly_pnl += pnl_pct
        self.consecutive_sl = self.consecutive_sl + 1 if pnl_pct < 0 else 0
        self.triggers(self.daily_pnl, self.weekly_pnl, self.consecutive_sl)

    def triggers(self, portfolio_pnl_today: float, weekly: float, consecutive_sl: int,
                 now_ts: float | None = None) -> list[str]:
        """Apply ADR-0008 §2.4 and return reasons met by this evaluation.

        Daily loss freezes entries for 24 hours from the first trigger.  Weekly
        loss is a manual-review latch.  Three consecutive stop-outs start a
        48-hour cooldown and drop one approved risk tier; the tier itself does
        not recover when the cooldown expires.  Exits remain possible, while
        new orders read the same ``halted`` flag in the shared preflight.
        """
        now = time.time() if now_ts is None else float(now_ts)
        old_reasons = set(self.trigger_reasons)
        daily_value = float(portfolio_pnl_today)
        weekly_value = float(weekly)
        consecutive_value = int(consecutive_sl)
        first_observation = (
            self._last_daily_input is None
            and self._last_weekly_input is None
            and self._last_consecutive_input is None
        )
        daily_changed = self._last_daily_input != daily_value
        weekly_changed = self._last_weekly_input != weekly_value
        consecutive_changed = self._last_consecutive_input != consecutive_value
        # A state restore can contain an already-expired timer but no in-memory
        # observations.  Suppress only the dimension that already has a latch
        # or timer; a genuinely new value in another dimension remains eligible.
        if first_observation:
            if self.daily_halt_until or "daily-loss-halt" in old_reasons:
                daily_changed = False
            if self.weekly_halt or "weekly-loss-halt" in old_reasons:
                weekly_changed = False
            if self.consecutive_cooldown_until or "consecutive-stop-halt" in old_reasons:
                consecutive_changed = False
        self._last_daily_input = daily_value
        self._last_weekly_input = weekly_value
        self._last_consecutive_input = consecutive_value
        # Migrate a legacy latch only when its timestamp is absent.  Once a
        # timestamp exists, an expired window must be allowed to expire.
        if "daily-loss-halt" in old_reasons and self.daily_halt_until == 0:
            self.daily_halt_until = now + DAILY_HALT_S
        if "weekly-loss-halt" in old_reasons:
            self.weekly_halt = True
            if self.weekly_halt_at == 0:
                self.weekly_halt_at = now
        if "consecutive-stop-halt" in old_reasons and self.consecutive_cooldown_until == 0:
            self.consecutive_cooldown_until = now + CONSECUTIVE_COOLDOWN_S
        if "manual-halt" in old_reasons:
            self.manual_halt = True

        self.daily_pnl = daily_value
        self.weekly_pnl = weekly_value
        self.consecutive_sl = consecutive_value
        if (daily_changed and self.daily_pnl <= -self.cfg.daily_loss_pct
                and self.daily_halt_until <= now):
            self.daily_halt_until = now + DAILY_HALT_S
        if weekly_changed and self.weekly_pnl <= -self.cfg.weekly_loss_pct:
            if not self.weekly_halt:
                self.weekly_halt_at = now
            self.weekly_halt = True
        if (consecutive_changed and self.consecutive_sl >= self.cfg.consecutive_sl
                and self.consecutive_cooldown_until <= now):
            self.consecutive_cooldown_until = now + CONSECUTIVE_COOLDOWN_S
            # The broker uses this floor to exclude the stops that caused this
            # episode when the cooldown expires, preventing an endless re-latch.
            self.consecutive_floor = now
            self.drop_risk_tier(now)
        self._sync_halt(now)
        # ``reasons`` describes the thresholds met by this evaluation.  The
        # persistent latch is exposed separately as ``trigger_reasons`` /
        # ``latched_reasons``; this distinction keeps rollover evidence honest
        # without erasing a still-active 24h/48h/manual control.
        reasons: list[str] = []
        if self.daily_pnl <= -self.cfg.daily_loss_pct:
            reasons.append("daily-loss-halt")
        if self.weekly_pnl <= -self.cfg.weekly_loss_pct:
            reasons.append("weekly-loss-halt")
        if self.consecutive_sl >= self.cfg.consecutive_sl:
            reasons.append("consecutive-stop-halt")
        return reasons

    def resume(self, review_note: str = "", *, restore_risk_tier: bool = False,
               now_ts: float | None = None) -> dict:
        """Explicitly reset halts, optionally restoring the approved tier.

        A weekly halt (or an explicit tier restoration) always requires a
        non-empty review note.  The note is retained as an audit field; it is
        not silently treated as approval to weaken any other gate.
        """
        now = time.time() if now_ts is None else float(now_ts)
        note = str(review_note or "").strip()
        weekly_active = self.weekly_halt or "weekly-loss-halt" in self.trigger_reasons
        if (weekly_active or restore_risk_tier) and not note:
            raise ValueError("review-note-required")
        self.manual_halt = False
        self.daily_halt_until = 0.0
        self.weekly_halt = False
        self.weekly_halt_at = 0.0
        self.consecutive_cooldown_until = 0.0
        self.consecutive_floor = now
        self.resumed_at = now
        self.trigger_reasons = []
        self.halted = False
        self.daily_pnl = 0.0
        self.weekly_pnl = 0.0
        self.consecutive_sl = 0
        self._last_daily_input = 0.0
        self._last_weekly_input = 0.0
        self._last_consecutive_input = 0
        if note:
            self.review_note = note
            self.reviewed_at = now
        # A later non-review resume must not erase the earlier review audit
        # trail.  ``review_note_recorded`` in the response describes this call;
        # the persisted review fields describe the latest actual review.
        if restore_risk_tier:
            self.risk_tier = 0
            self.last_risk_tier_drop_at = 0.0
        return {
            "resumed_at": now,
            "review_note_recorded": bool(note),
            "risk_tier": self.risk_tier,
            "effective_risk_pct": self.effective_risk_pct,
            "risk_tier_restored": bool(restore_risk_tier),
        }


__all__ = [
    "CONSECUTIVE_COOLDOWN_S", "DAILY_HALT_S", "MIN_RISK_PCT", "RISK_POLICY_VERSION",
    "RISK_TIER_MULTIPLIERS", "RiskConfig", "RiskEngine", "RiskPlan",
]
