"""
Paper Trading Engine (ADR-0009, ADR-0012, ADR-0013) — real broker-simulation.

Features:
  - Same order state machine as live: PLANNED → RISK_CHECKED → SUBMITTED →
    OPENED → (partially) FILLED → TP/SL lifecycle → CLOSED
  - Slippage + fee modelling based on real orderbook depth (Nobitex v3)
  - Stop-loss / TP1-TP2 triggers driven by tick/candle updates
  - Persistent state to JSON (resumable, audit-friendly)
  - Metrics: equity curve, hit-rate, PF, R-multiples, MDD
"""
from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import fees
from fees import FEE_PCT  # re-exported: callers import it from here
from money import NoRate, Rate
from nobitex_client import NobitexClient
from risk_engine import MIN_RR, Preflight, RiskEngine, preflight
from units import min_notional_usd, round_price, truncate_amount

log = logging.getLogger("paper-trading")

STATE_FILE = Path(os.getenv("NBX_PAPER_STATE", "paper_state.json"))


def _backup_path(state_file: Path) -> Path:
    """The previous good document, next to the one currently configured.

    Derived at call time, not captured at import: the tests point `STATE_FILE`
    at a temporary directory per test, and a backup path frozen to the original
    file would let one test's account leak into the next one's.
    """
    return state_file.with_suffix(state_file.suffix + ".bak")


#: How long a USDT/IRT rate stays usable. Short enough that a moving market
#: cannot price an order off yesterday, long enough that marking every open
#: position does not turn into a rate request per tick.
RATE_TTL_S = max(5.0, float(os.getenv("NBX_RATE_TTL_S", "300")))
# Conservative fill model: marketable limit → fill at next level + half spread
SLIP_BPS = 6


def _env_flag(name: str, default: bool = False) -> bool:
    """A boolean knob, off unless the operator spelled it on."""
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on", "y"}


#: 3.3.5 — size-to-R:R. Production evidence (2026-12-29, the whole 19-minute
#: armed window: 95 candidate evaluations, 8 refusals, 0 orders): every plan was
#: 2.0R *at its plan entry*, but the book walk for the risk-sized quantity
#: filled 0.56–1.88R above it, so each order died at the TP2 floor after paying
#: for the walk. The plan was never the problem; the size was more than the book
#: could absorb. When this is on, the quantity is reduced to the largest one the
#: book can fill inside `MIN_RR`, and below `EXEC_MIN_NOTIONAL_USD` the order is
#: refused as `execution-depth-too-thin` with the numbers attached.
#:
#: OFF by default on purpose: shrinking a position is a trading decision, not a
#: bug fix. The mechanism ships, the behaviour changes the day an operator sets
#: `NBX_EXEC_SIZE_TO_RR=1`.
EXEC_SIZE_TO_RR = _env_flag("NBX_EXEC_SIZE_TO_RR", False)
#: The smallest reduced order worth the fee, the click and the heat.
EXEC_MIN_NOTIONAL_USD = max(0.0, float(os.getenv("NBX_EXEC_MIN_NOTIONAL_USD", "100")))


def _fee_pct(symbol: str) -> float:
    """Per-leg fee for ``symbol``'s quote market, as a fraction of notional.

    Nobitex charges the toman book and the USDT book differently (0.25 % vs
    0.13 % per leg at the base tier), so the fee has to follow the symbol. A
    module-level patch of :data:`FEE_PCT` still wins, which is what the what-if
    tests and the zero-fee scenarios rely on.
    """
    if FEE_PCT != fees.FEE_PCT:      # explicit override of the module constant
        return FEE_PCT
    return fees.per_leg(symbol=symbol)

#: Event kinds that move realized PnL. `refresh_risk_triggers` sums exactly
#: these over the day/week kill-switch windows, so `save()` must retain them
#: across restarts — with no age limit (see `_retained_orders`).
REALIZED_KINDS = frozenset({"tp1", "partial", "close"})

#: Ledger-context events that explain the account itself (a ledger-reset
#: re-bases `start_equity` and records why). They are not PnL, but they are
#: part of the ledger a reader uses to answer "where did the money go", so
#: they are retained without an age limit alongside the realized exits.
LEDGER_KINDS = frozenset({"ledger-reset"})

#: Event kinds that move **cash**. A fill spends cash and a close returns it, so
#: these are what makes `start + Σpnl = cash + open_cost` checkable at all. They
#: share a bounded budget with the realized ledger rather than the refusal tail.
EXECUTION_KINDS = frozenset({"submit", "fill"})

#: How many refusals the state file keeps. Measured on the live box: 4 652–6 515
#: refusals *per day* between 2026‑12‑23 and 2026‑12‑27. Under the old single
#: 400-event tail those rows evicted closed trades, and `save()` had no way to
#: put them back — the ledger and the noise now have separate budgets.
REJECT_TAIL = 300
#: Executions kept next to the ledger. One fill per trade, so this is generous.
EXECUTION_TAIL = 500

#: Points kept on the equity curve. The curve used to be appended on every
#: position tick (`TICK_S` = 8 s) and truncated to 500 points, so the file held
#: 67 minutes of history — measured 04:28→05:45Z on 2026‑12‑29, while the account
#: was 20.7 % down. 2 000 points at one mark a minute is 33 hours of curve, and
#: `peak_equity` / `max_drawdown_pct` are stored separately so correctness never
#: depends on how far back this window reaches.
EQUITY_MARK_MIN_S = 60.0
EQUITY_CURVE_POINTS = 2000


#: 3.3.5 — the four ways a plan can fail against an executable fill, as
#: separate codes. They used to share `execution-plan-invalid`, so production
#: read one sentence for four different faults and the operator could not tell
#: "the stop is on the wrong side of the fill" from "the price ran through TP1
#: before we could pay for it". The last one is the common case on a moving
#: book and it is *not* a malformed plan, which is exactly why it needed its own
#: name: `execution-fill-past-tp1` names the drift, not the signal.
PLAN_LEVELS_INVALID = "execution-plan-invalid"
STOP_BEHIND_FILL = "execution-stop-behind-fill"
FILL_PAST_TP1 = "execution-fill-past-tp1"
TARGETS_INVERTED = "execution-targets-inverted"
PLAN_GEOMETRY_CODES = frozenset({STOP_BEHIND_FILL, FILL_PAST_TP1, TARGETS_INVERTED})


def _execution_plan_error(side: str, entry: float, stop: float, tp1: float,
                          tp2: float) -> tuple[str | None, float | None]:
    """Validate the unchanged plan against the rounded, executable fill.

    A fresh signal/approval clock cannot guarantee executable target geometry.
    In particular, abs(reward) would turn a target behind entry into a profit.
    The shared policy uses TP2, not TP1; fees are modelled separately.

    3.3.5 — each geometry fault returns its own code, so the audit line says
    which side of the plan the fill landed on instead of one generic sentence.
    """
    if side not in ("buy", "sell") or any(
        not math.isfinite(v) or v <= 0 for v in (entry, stop, tp1, tp2)
    ):
        return PLAN_LEVELS_INVALID, None
    direction = 1 if side == "buy" else -1
    distance = direction * (entry - stop)
    reward1 = direction * (tp1 - entry)
    reward2 = direction * (tp2 - entry)
    if distance <= 0:
        return STOP_BEHIND_FILL, None
    if reward1 <= 0:
        return FILL_PAST_TP1, None
    if reward2 < reward1:
        return TARGETS_INVERTED, None
    rr = reward2 / distance
    # Decimal prices at exactly MIN_RR can lose a few ulps on subtraction.
    if rr < MIN_RR and not math.isclose(rr, MIN_RR, rel_tol=1e-12, abs_tol=1e-12):
        return "execution-rr-too-low", rr
    return None, rr


def stop_slip(side: str, entry: float, stop: float, exit_px: float) -> dict[str, float | None]:
    """How much worse than the model stop the exit actually filled.

    Positive = worse than the stop (the usual case: the book was walked past
    it), negative = better. `stop_slip_pct` is relative to the stop price,
    `stop_slip_r` relative to the entry→stop distance (the R the plan risked),
    so a 0.3 R slip on a 1 R stop means the trade lost 1.3 R. Recorded on
    every close, meaningful for `sl-hit`/`trail`; the reader filters.
    """
    out: dict[str, float | None] = {"stop_model": stop, "stop_slip_pct": None, "stop_slip_r": None}
    if not (math.isfinite(stop) and stop > 0 and math.isfinite(exit_px) and exit_px > 0):
        return out
    adverse = (stop - exit_px) if side == "buy" else (exit_px - stop)
    out["stop_slip_pct"] = round(adverse / stop * 100, 4)
    dist = abs(entry - stop) if math.isfinite(entry) else 0.0
    out["stop_slip_r"] = round(adverse / dist, 4) if dist > 0 else None
    return out


@dataclass
class Position:
    id: str
    symbol: str
    side: str           # buy | sell
    entry_price: float
    qty: float          # base asset amount
    size_quote: float   # quote value
    stop: float
    tp1: float
    tp2: float
    stop_pct: float
    opened_at: float
    state: str          # OPEN | PARTIAL | CLOSED
    realized_pnl: float = 0.0
    closed_at: float | None = None
    close_reason: str | None = None
    max_favorable: float = 0.0
    max_adverse: float = 0.0
    filled_qty: float = 0.0
    #: What the caller asked for, before the book capped the fill. Without it a
    #: market order that could only take 19 of 23,000 units reported
    #: `filled_pct: 100` — the row compared the fill with itself.
    requested_qty: float = 0.0
    tp1_filled: bool = False
    sl_filled: bool = False
    last_price: float = 0.0
    risk_amount: float = 0.0          # in the pair's quote currency
    size_usd: float = 0.0             # cost basis in account currency (USD)
    risk_usd: float = 0.0             # amount at risk in account currency
    risk_pct: float = 0.0             # risk_usd / equity at entry (percent)
    quote: str = "USDT"
    #: Idempotency key sent with the order, as documented (`clientOrderId`,
    #: at most 32 characters). The ticket has always claimed orders "receive a
    #: clientOrderId"; nothing produced one.
    client_order_id: str = ""
    #: ``market`` when the fill walked the book, ``limit`` when the caller
    #: named the price. The orders table prints it, and slippage only means
    #: something for the first kind.
    execution: str = "limit"
    #: Mid price at submit, when it was measured. Zero means "not measured",
    #: which the table shows as "—" rather than a made-up slippage figure.
    mid_at_submit: float = 0.0
    #: Quote units per USD at entry (1.0 for USDT pairs, USDTIRT for IRT pairs).
    #: Without it, marking a persisted position after a restart divided Toman by
    #: 1.0 and inflated equity by the FX rate.
    quote_usd: float = 0.0

@dataclass
class OrderEvent:
    ts: float
    kind: str           # submit|fill|partial|tp1|sl|close|reject|ledger-reset
    symbol: str
    side: str
    qty: float
    price: float
    extra: dict = field(default_factory=dict)


class PaperBroker:
    """Loads existing state if present, otherwise starts fresh."""

    def __init__(self, equity: float, client: NobitexClient, risk: RiskEngine):
        self.start_equity = equity
        self.equity = equity
        self.cash = equity
        self.client = client
        self.risk = risk
        self.positions: dict[str, Position] = {}
        self.orders: list[OrderEvent] = []
        self.equity_curve: list[tuple[float, float]] = [(time.time(), equity)]
        #: Highest equity ever seen, and the deepest drop from it.
        #
        # `metrics()` used to derive both by scanning `equity_curve`, and that
        # list is truncated to 500 points in `save()`. With a mark every 8 s that
        # is ~67 minutes of history, so after a restart `peak` became the first
        # surviving point and `max_drawdown` silently forgot everything before
        # it — a worse-than-10% drawdown could read as 2%. Two floats cost
        # nothing and cannot be truncated away.
        self.peak_equity: float = float(equity)
        self.max_drawdown_pct: float = 0.0
        #: How long the curve actually goes back, so a reader can tell a metric
        #: that covers a month from one that covers an hour.
        self.curve_started_at: float = float(self.equity_curve[0][0])
        #: Ledger epoch. Every `start_ledger_epoch()` call increments this and
        #: re-bases `start_equity` to the current equity, so a fresh ledger can
        #: start from the *real* balance instead of carrying an unexplained
        #: gap between `start_equity` and `cash`. The old epoch's `start_equity`
        # and the reset are recorded in the order ledger as a `ledger-reset`
        # event, so the history is never silently erased.
        self.ledger_epoch: int = 1
        self.ledger_epoch_at: float = float(self.equity_curve[0][0])
        self.concurrent_limit = 5
        #: Latest USDT/IRT rate in Toman, and when it was read. The rate used to
        #: be cached forever: `if not self.usdt_irt` meant "fetch once, keep for
        #: the life of the process", so a server up for a week valued new orders
        #: at last week's price. It now expires (NBX_RATE_TTL_S) and the age is
        #: reported.
        self.usdt_irt = 0.0
        self.usdt_irt_at = 0.0
        #: One warning per staleness episode, not one per request.
        self._stale_rate_logged = False
        self.halted = False
        #: The gate breakdown from the last order attempt, for the what-if panel.
        self.last_preflight: Preflight | None = None
        self.last_error: str | None = None
        #: What `load()` had to do about a damaged state file, or None.
        #: `/api/paper/state` publishes it, because "the account restarted from
        #: zero" is a fact the person holding the account must be told, not a
        #: line in a logfile nobody reads.
        self.state_recovery: dict | None = None
        #: Reviewed-resume PnL baselines, keyed by position id.  A resume is a
        #: new risk window, not a claim that an already-losing open leg became
        #: profitable.  Keep the raw mark-to-cost PnL and the quantity it was
        #: measured on so later partial exits can subtract only the pre-resume
        #: portion.  The map outlives CLOSED positions for exit-event accounting.
        self.risk_resume_baselines: dict[str, dict[str, float]] = {}
        self.risk_resume_baseline_at: float = 0.0
        self.risk_resume_baseline_migrated: bool = False
        self.load()

    def _sync_open_heat(self) -> float:
        """Reserved entry risk of remaining open legs, in entry-equity percent.

        Keep historical Position.risk_* intact for R-multiples. After partial
        exits only the remaining fraction is reserved; a trailed stop does not
        release additional budget. This conservative definition is identical
        before/after restart and does not need a network/FX read.
        """
        total = 0.0
        for pos in self.positions.values():
            if pos.state == "CLOSED" or pos.filled_qty <= 0:
                continue
            pct = float(pos.risk_pct or 0.0)
            if pct <= 0:
                # Older state may not contain risk_pct. Use stored entry risk
                # first; missing IRT FX must never silently make risk zero.
                amount = float(pos.risk_usd or 0.0)
                if amount <= 0:
                    amount = abs(pos.entry_price - pos.stop) * pos.qty / self._pos_rate(pos)
                pct = amount / max(float(self.equity), 1e-9) * 100
            fraction = min(1.0, pos.filled_qty / pos.qty) if pos.qty > 0 else 1.0
            if not math.isfinite(pct) or not math.isfinite(fraction):
                raise ValueError("non-finite open position risk")
            total += max(0.0, pct) * fraction
        self.risk.open_heat = round(total, 6)
        return self.risk.open_heat

    def _position_unrealized_pnl_usd(self, pos: Position) -> float | None:
        """Mark one open leg against its remaining cost basis, without I/O.

        ``size_usd`` is the remaining proportional cost basis after TP1/partial
        exits; older rows fall back to their stored quote/notional.  The result
        is gross of entry and exit fees, just like the price component of the
        existing exit-event metrics.  ``None`` means that a malformed legacy
        row cannot be valued; it is not silently treated as a zero-PnL leg.
        """
        if pos.state == "CLOSED" or float(pos.filled_qty or 0.0) <= 0:
            return None
        try:
            rate = float(self._pos_rate(pos))
            qty = float(pos.filled_qty)
            mark = float(pos.last_price or pos.entry_price)
            cost = float(pos.size_usd or 0.0)
            if cost <= 0 and float(pos.size_quote or 0.0) > 0 and rate > 0:
                cost = float(pos.size_quote) / rate
            if cost <= 0:
                cost = float(pos.entry_price) * qty / rate if rate > 0 else 0.0
            if rate <= 0 or mark <= 0 or cost <= 0:
                return None
            market_value = qty * mark / rate
            pnl = market_value - cost if pos.side != "sell" else cost - market_value
            return pnl if math.isfinite(pnl) else None
        except (TypeError, ValueError, ZeroDivisionError, OverflowError):
            # A malformed legacy row must not crash a risk refresh.  The
            # normal execution path always has the fields used above.
            return None

    def _unrealized_pnl_usd(self) -> float:
        """Sum the raw, last-observed open-leg marks without making I/O."""
        total = 0.0
        for pos in self.positions.values():
            pnl = self._position_unrealized_pnl_usd(pos)
            if pnl is not None:
                total += pnl
        return total

    def capture_resume_baseline(self, now_ts: float | None = None, *,
                                migrate: bool = False) -> None:
        """Snapshot each open leg at a reviewed resume.

        The snapshot is deliberately synchronous and uses the same last mark
        as the trigger refresh.  ``migrate`` is only for an older state file
        which has a resume floor but no baseline map: positions opened after
        that floor are new risk-window legs and must not receive a baseline.
        """
        floor = float(self.risk.resumed_at or 0.0)
        now = (floor if floor > 0 else
               (float(now_ts) if now_ts is not None else time.time()))
        self.risk_resume_baseline_at = now
        self.risk_resume_baseline_migrated = bool(migrate)
        baselines: dict[str, dict[str, float]] = {}
        for pid, pos in self.positions.items():
            if pos.state == "CLOSED" or float(pos.filled_qty or 0.0) <= 0:
                continue
            # During legacy migration, a leg opened after the resume belongs to
            # the new window and starts with a zero baseline (no map entry).
            if migrate and float(pos.opened_at or 0.0) >= floor and floor > 0:
                continue
            pnl = self._position_unrealized_pnl_usd(pos)
            if pnl is None:
                # Do not invent a zero baseline for an unvaluable leg.  Leaving
                # it unbaselined makes subsequent risk accounting fail closed
                # rather than hiding a pre-resume loss.
                continue
            baselines[str(pid)] = {
                "pnl_usd": float(pnl),
                "filled_qty": float(pos.filled_qty),
            }
        self.risk_resume_baselines = baselines

    def _ensure_resume_baseline(self, floor: float, now_ts: float) -> None:
        """Migrate old resume state once, without re-baselining every scan."""
        if floor <= 0 or self.risk_resume_baseline_at == floor:
            return
        self.capture_resume_baseline(now_ts=floor, migrate=True)

    def _baseline_for_position(self, pos: Position) -> tuple[float, float] | None:
        """Return ``(raw resume PnL, original resume quantity)`` for a leg."""
        if float(self.risk.resumed_at or 0.0) <= 0:
            return None
        baseline = self.risk_resume_baselines.get(str(pos.id))
        if not isinstance(baseline, dict):
            return None
        try:
            original_qty = float(baseline["filled_qty"])
            pnl = float(baseline["pnl_usd"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        if original_qty <= 0 or not math.isfinite(original_qty) or not math.isfinite(pnl):
            return None
        return pnl, original_qty

    def _remaining_baseline_for_position(self, pos: Position) -> tuple[float, float] | None:
        baseline = self._baseline_for_position(pos)
        if baseline is None:
            return None
        baseline_pnl, original_qty = baseline
        # Exits only reduce filled_qty.  Clamp a malformed increase rather than
        # manufacturing a negative baseline for the remaining leg.
        ratio = min(1.0, max(0.0, float(pos.filled_qty or 0.0) / original_qty))
        return baseline_pnl * ratio, original_qty

    def _risk_unrealized_pnl_usd(self) -> float:
        """Open-leg PnL counted by the post-resume risk window.

        Before a reviewed resume this is the raw mark PnL.  Afterwards each
        leg contributes its mark change from the persisted resume baseline;
        positions opened after the resume have no baseline and contribute their
        full mark PnL.
        """
        total = 0.0
        for pos in self.positions.values():
            raw = self._position_unrealized_pnl_usd(pos)
            if raw is None:
                continue
            baseline = self._remaining_baseline_for_position(pos)
            total += raw - baseline[0] if baseline is not None else raw
        return total

    def _event_position(self, event: OrderEvent) -> Position | None:
        extra = event.extra if isinstance(event.extra, dict) else {}
        pid = extra.get("position_id") or extra.get("positionId")
        if pid and str(pid) in self.positions:
            return self.positions[str(pid)]
        client_id = extra.get("clientOrderId")
        if client_id:
            return next((p for p in self.positions.values()
                         if p.client_order_id == client_id), None)
        return None

    def _event_risk_pnl(self, event: OrderEvent) -> float:
        """Return exit PnL in the current reviewed-resume risk window.

        New exit events carry ``risk_pnl`` directly.  The fallback also handles
        older events by allocating the position's baseline by sold quantity;
        this is what prevents a post-resume partial exit from counting the same
        pre-resume mark loss twice.
        """
        extra = event.extra if isinstance(event.extra, dict) else {}
        raw = float(extra.get("pnl", 0.0) or 0.0)
        if float(self.risk.resumed_at or 0.0) <= 0:
            return raw
        if "risk_pnl" in extra:
            try:
                value = float(extra["risk_pnl"])
                return value if math.isfinite(value) else raw
            except (TypeError, ValueError, OverflowError):
                return raw
        pos = self._event_position(event)
        if pos is None:
            return raw
        baseline = self._baseline_for_position(pos)
        if baseline is None:
            return raw
        baseline_pnl, original_qty = baseline
        try:
            sold_qty = float(event.qty or 0.0)
        except (TypeError, ValueError, OverflowError):
            return raw
        if original_qty <= 0 or sold_qty <= 0:
            return raw
        allocated = baseline_pnl * min(1.0, sold_qty / original_qty)
        return raw - allocated

    def _risk_exit_pnl(self, pos: Position, sold_qty: float, pnl: float) -> tuple[float, float]:
        """Return ``(risk-window exit PnL, allocated resume baseline)``."""
        baseline = self._baseline_for_position(pos)
        if baseline is None or sold_qty <= 0:
            return pnl, 0.0
        baseline_pnl, original_qty = baseline
        allocated = baseline_pnl * min(1.0, sold_qty / original_qty)
        return pnl - allocated, allocated

    def refresh_risk_triggers(self, now_ts: float | None = None) -> dict[str, Any]:
        """Apply ADR-0008 §2.4 to the next new order.

        Realised PnL comes from retained ``tp1``/``partial``/``close`` events;
        open legs add their last-observed unrealized PnL.  Daily and weekly
        amounts are USD divided by current equity.  The stop streak comes from
        fully closed positions, with a floor that prevents an old stop episode
        from re-arming itself after its 48-hour cooldown.
        """
        control_before = (
            self.halted, self.risk.halted,
            tuple(getattr(self.risk, "trigger_reasons", []) or []),
            float(getattr(self.risk, "daily_halt_until", 0.0) or 0.0),
            bool(getattr(self.risk, "weekly_halt", False)),
            float(getattr(self.risk, "consecutive_cooldown_until", 0.0) or 0.0),
            int(getattr(self.risk, "risk_tier", 0) or 0),
            bool(getattr(self.risk, "manual_halt", False)),
            float(getattr(self.risk, "resumed_at", 0.0) or 0.0),
            str(getattr(self.risk, "review_note", "") or ""),
            float(self.risk_resume_baseline_at or 0.0),
        )
        now_value = time.time() if now_ts is None else float(now_ts)
        now = datetime.fromtimestamp(now_value, UTC)
        day_start = datetime(now.year, now.month, now.day, tzinfo=UTC)
        week_start = day_start - timedelta(days=day_start.weekday())
        realized_kinds = REALIZED_KINDS
        equity = max(float(self.equity), 1e-9)
        floor = float(getattr(self.risk, "resumed_at", 0.0) or 0.0)

        # Compatibility for callers that perform the old manual resume sequence
        # directly (clear flags + set resumed_at), without calling the new
        # RiskEngine.resume method.  A genuinely later trigger has a later
        # timestamp and is not cleared by this migration branch.
        if floor > 0:
            daily_started = float(getattr(self.risk, "daily_halt_until", 0.0) or 0.0) - 24 * 3600
            cooldown_started = float(getattr(self.risk, "consecutive_cooldown_until", 0.0) or 0.0) - 48 * 3600
            if daily_started > 0 and floor >= daily_started:
                self.risk.daily_halt_until = 0.0
            if cooldown_started > 0 and floor >= cooldown_started:
                self.risk.consecutive_cooldown_until = 0.0
            self.risk.consecutive_floor = max(
                float(getattr(self.risk, "consecutive_floor", 0.0) or 0.0), floor)

        old_reasons = set(getattr(self.risk, "trigger_reasons", []) or [])
        # Legacy resume callers used to clear only the two public flags and
        # left ``trigger_reasons=['manual-halt']`` behind.  Treat that explicit
        # clear as a manual resume, while retaining any independent timed or
        # weekly latch.  The new HTTP path uses RiskEngine.resume instead.
        if not self.halted and not self.risk.halted and "manual-halt" in old_reasons:
            self.risk.manual_halt = False
            old_reasons.discard("manual-halt")
            self.risk.trigger_reasons = sorted(old_reasons)
        if "manual-halt" in old_reasons or ((self.halted or self.risk.halted) and not old_reasons):
            self.risk.manual_halt = True
        if "weekly-loss-halt" in old_reasons:
            self.risk.weekly_halt = True

        # A direct RiskEngine.resume or an old resume caller has no broker
        # snapshot yet.  Establish it once at the resume floor; thereafter the
        # persisted per-position map is authoritative, including after restart.
        self._ensure_resume_baseline(floor, now_value)

        day_start_ts = max(day_start.timestamp(), floor)
        week_start_ts = max(week_start.timestamp(), floor)
        daily_realized_usd = 0.0
        weekly_realized_usd = 0.0
        daily_risk_realized_usd = 0.0
        weekly_risk_realized_usd = 0.0
        for event in self.orders:
            if event.kind not in realized_kinds:
                continue
            stamp_ts = float(event.ts)
            pnl = float(event.extra.get("pnl", 0.0) or 0.0)
            risk_pnl = self._event_risk_pnl(event)
            if stamp_ts >= day_start_ts:
                daily_realized_usd += pnl
                daily_risk_realized_usd += risk_pnl
            if stamp_ts >= week_start_ts:
                weekly_realized_usd += pnl
                weekly_risk_realized_usd += risk_pnl

        unrealized_usd = self._unrealized_pnl_usd()
        risk_unrealized_usd = self._risk_unrealized_pnl_usd()
        daily_usd = daily_risk_realized_usd + risk_unrealized_usd
        weekly_usd = weekly_risk_realized_usd + risk_unrealized_usd

        # While a cooldown is active, retain the observed streak for evidence.
        # Once it expires, exclude the stops that caused that episode so the
        # same three positions cannot trigger a new 48-hour cooldown forever.
        closed_since_resume = sorted(
            (p for p in self.positions.values()
             if p.state == "CLOSED" and p.closed_at and float(p.closed_at) >= floor),
            key=lambda p: float(p.closed_at or 0.0),
        )
        cooldown_active = float(getattr(self.risk, "consecutive_cooldown_until", 0.0) or 0.0) > now_value
        consecutive_floor = float(getattr(self.risk, "consecutive_floor", 0.0) or 0.0)
        if not cooldown_active and consecutive_floor > floor:
            closed_for_streak = [p for p in closed_since_resume
                                 if float(p.closed_at or 0.0) > consecutive_floor]
        else:
            closed_for_streak = closed_since_resume
        streak = 0
        for pos in closed_for_streak:
            streak = streak + 1 if pos.close_reason == "sl-hit" else 0

        daily_pct = daily_usd / equity * 100
        weekly_pct = weekly_usd / equity * 100
        reasons = self.risk.triggers(daily_pct, weekly_pct, streak, now_ts=now_value)
        # Keep ``broker.halted`` as the explicit operator latch.  The engine's
        # ``halted`` flag is the combined automatic/manual latch read by the
        # order preflight; automatic timer expiry must not be mistaken for a
        # new manual halt on the next refresh.
        control_after = (
            self.halted, self.risk.halted,
            tuple(getattr(self.risk, "trigger_reasons", []) or []),
            float(getattr(self.risk, "daily_halt_until", 0.0) or 0.0),
            bool(getattr(self.risk, "weekly_halt", False)),
            float(getattr(self.risk, "consecutive_cooldown_until", 0.0) or 0.0),
            int(getattr(self.risk, "risk_tier", 0) or 0),
            bool(getattr(self.risk, "manual_halt", False)),
            float(getattr(self.risk, "resumed_at", 0.0) or 0.0),
            str(getattr(self.risk, "review_note", "") or ""),
            float(self.risk_resume_baseline_at or 0.0),
        )
        if control_after != control_before:
            # A tier drop/cooldown is safety state, not just diagnostic output.
            # Persist it at the trigger so a process restart cannot restore the
            # pre-drop risk budget.
            self.save()
        return {
            "daily_pnl_pct": daily_pct,
            "weekly_pnl_pct": weekly_pct,
            "realized_daily_pnl_usd": daily_realized_usd,
            "realized_weekly_pnl_usd": weekly_realized_usd,
            "risk_realized_daily_pnl_usd": daily_risk_realized_usd,
            "risk_realized_weekly_pnl_usd": weekly_risk_realized_usd,
            "unrealized_pnl_usd": unrealized_usd,
            "risk_unrealized_pnl_usd": risk_unrealized_usd,
            "resume_baseline_at": float(self.risk_resume_baseline_at or 0.0),
            "resume_baseline_migrated": bool(self.risk_resume_baseline_migrated),
            "consecutive_sl": streak,
            "reasons": reasons,
            "latched_reasons": list(getattr(self.risk, "trigger_reasons", [])),
            "basis": "retained-realized-exit-events+last-mark-unrealized-pnl",
            "unrealized_basis": "last-observed-position-mark-gross-of-entry-fee",
            "complete_account_history": False,
            "daily_halt_until": float(getattr(self.risk, "daily_halt_until", 0.0) or 0.0),
            "weekly_halt": bool(getattr(self.risk, "weekly_halt", False)),
            "consecutive_cooldown_until": float(getattr(self.risk, "consecutive_cooldown_until", 0.0) or 0.0),
            "risk_tier": int(getattr(self.risk, "risk_tier", 0)),
            "effective_risk_pct": float(getattr(self.risk, "effective_risk_pct", self.risk.cfg.risk_pct)),
        }

    # --------- persistence ----------
    def _apply_state(self, raw: dict) -> None:
        """Copy a decoded state document into this broker."""
        self.start_equity = float(raw.get("start_equity", self.start_equity))
        # Ledger epoch survives a restart; an older file without it is epoch 1.
        self.ledger_epoch = max(1, int(raw.get("ledger_epoch", 1) or 1))
        self.ledger_epoch_at = float(raw.get("ledger_epoch_at", 0.0) or 0.0)
        self.equity = raw.get("equity", self.equity)
        self.cash = raw.get("cash", self.cash)
        self.equity_curve = [tuple(x) for x in raw.get("equity_curve", [])]
        # Older state files have no high-water mark. Reconstruct the best one
        # available from what they do carry — never default to the current
        # equity, which would report a 0% drawdown for an account that is down.
        restored_peak = raw.get("peak_equity")
        if restored_peak is None:
            candidates = [float(self.start_equity), float(self.equity)]
            candidates += [float(v) for _, v in self.equity_curve]
            restored_peak = max(candidates) if candidates else float(self.equity)
        self.peak_equity = float(restored_peak)
        stored_dd = raw.get("max_drawdown_pct")
        if stored_dd is None:
            # Deepest drop implied by the surviving window, as a floor.
            peak = float(restored_peak)
            dd = 0.0
            for _, v in self.equity_curve:
                peak = max(peak, float(v))
                dd = max(dd, (peak - float(v)) / max(peak, 1) * 100)
            stored_dd = dd
        self.max_drawdown_pct = float(stored_dd)
        self.curve_started_at = float(
            raw.get("curve_started_at")
            or (self.equity_curve[0][0] if self.equity_curve else time.time()))
        self.positions = {k: Position(**v) for k, v in raw.get("positions", {}).items()}
        self.orders = [OrderEvent(**e) for e in raw.get("orders", [])]
        # Reviewed-resume baselines are part of the risk window, not a UI
        # detail.  Restore them before the first trigger evaluation; an older
        # document without them is migrated by refresh_risk_triggers once.
        self.risk_resume_baseline_at = float(raw.get("risk_resume_baseline_at", 0.0) or 0.0)
        self.risk_resume_baseline_migrated = bool(raw.get("risk_resume_baseline_migrated", False))
        raw_baselines = raw.get("risk_resume_baselines", {})
        restored_baselines: dict[str, dict[str, float]] = {}
        if isinstance(raw_baselines, dict):
            for pid, value in raw_baselines.items():
                if not isinstance(value, dict):
                    continue
                try:
                    pnl = float(value["pnl_usd"])
                    qty = float(value["filled_qty"])
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
                if math.isfinite(pnl) and math.isfinite(qty) and qty > 0:
                    restored_baselines[str(pid)] = {"pnl_usd": pnl, "filled_qty": qty}
        self.risk_resume_baselines = restored_baselines
        # The kill switch is a latch, and a latch that a restart releases is a
        # timer. The automatic triggers re-arm themselves from the persisted
        # exit events, but a halt an operator armed by hand (or one armed from
        # a reason the events no longer show) was lost with the process. It is
        # stored now and restored into both places that read it.
        reasons = raw.get("halt_reasons") or []
        if not isinstance(reasons, list):
            reasons = []
        reasons = {str(r) for r in reasons}
        # State is authoritative on both the raw document and a reused engine;
        # never leave old in-memory reasons behind after loading a cleared file.
        # ``broker.halted`` remains the explicit operator latch; an automatic
        # reason restored from disk must not become a permanent manual latch.
        raw_halted = bool(raw.get("halted"))
        manual_state = bool(
            raw.get("manual_halt", False) or "manual-halt" in reasons
            or (raw_halted and not reasons))
        self.halted = manual_state
        self.risk.halted = raw_halted
        if hasattr(self.risk, "trigger_reasons"):
            self.risk.trigger_reasons = sorted(reasons)
        for field_name in ("_last_daily_input", "_last_weekly_input", "_last_consecutive_input"):
            if hasattr(self.risk, field_name):
                setattr(self.risk, field_name, None)
        # The resume floor has to survive a restart too, or rebooting the box is
        # a back door around the button.
        self.risk.resumed_at = float(raw.get("resumed_at", 0.0) or 0.0)
        self.risk.manual_halt = manual_state
        self.risk.daily_halt_until = float(raw.get("daily_halt_until", 0.0) or 0.0)
        self.risk.weekly_halt = bool(raw.get("weekly_halt", False) or "weekly-loss-halt" in reasons)
        self.risk.weekly_halt_at = float(raw.get("weekly_halt_at", 0.0) or 0.0)
        self.risk.consecutive_cooldown_until = float(
            raw.get("consecutive_cooldown_until", 0.0) or 0.0)
        self.risk.consecutive_floor = float(
            raw.get("consecutive_floor", self.risk.resumed_at) or 0.0)
        self.risk.last_risk_tier_drop_at = float(raw.get("last_risk_tier_drop_at", 0.0) or 0.0)
        self.risk.risk_tier = max(0, min(3, int(raw.get("risk_tier", 0) or 0)))
        self.risk.review_note = str(raw.get("risk_review_note", "") or "")
        self.risk.reviewed_at = float(raw.get("risk_reviewed_at", 0.0) or 0.0)
        # Older state files stored only a reason and a boolean.  Give those
        # automatic latches a bounded migration window instead of either
        # releasing them or leaving them latched forever.
        if bool(raw.get("halted")):
            migrated_at = time.time()
            if "daily-loss-halt" in reasons and self.risk.daily_halt_until == 0:
                self.risk.daily_halt_until = migrated_at + 24 * 3600
            if "weekly-loss-halt" in reasons:
                self.risk.weekly_halt = True
                if self.risk.weekly_halt_at == 0:
                    self.risk.weekly_halt_at = migrated_at
            if "consecutive-stop-halt" in reasons and self.risk.consecutive_cooldown_until == 0:
                self.risk.consecutive_cooldown_until = migrated_at + 48 * 3600
        self.risk._sync_halt(time.time())
        self._sync_open_heat()

    def load(self):
        """Read the persisted account, and never lose it quietly.

        `write_text` is not atomic: a power loss, a `SIGKILL` from
        `MemoryMax=2G`, or a full disk in the middle of the write leaves a
        half-written JSON document. The old code caught every exception and said
        "starting fresh" — which meant a torn file silently produced an account
        with the starting equity, no positions and an empty equity curve. The
        numbers on screen looked normal; the record of what happened was gone.

        Three rules now:

        1. a good `.bak` from the previous save is preferred over starting over;
        2. a file that cannot be parsed is **moved aside**, never overwritten, so
           the trading record can still be recovered by hand;
        3. every branch that loses state records `state_recovery`, which the API
           surfaces and `diagnostics` can report.
        """
        if not STATE_FILE.exists():
            if _backup_path(STATE_FILE).exists():
                self._recover(_backup_path(STATE_FILE), "state file was missing; restored the backup")
            return
        try:
            self._apply_state(json.loads(STATE_FILE.read_text(encoding="utf-8")))
            log.info("loaded paper state: %d positions, equity=%s",
                     len(self.positions), self.equity)
            return
        except Exception as exc:
            problem = exc

        if _backup_path(STATE_FILE).exists():
            try:
                self._recover(_backup_path(STATE_FILE), "state file was unreadable; restored the backup")
                self.state_recovery = {**(self.state_recovery or {}), "error": str(problem)}
                return
            except Exception as exc:
                problem = exc

        quarantine = STATE_FILE.with_suffix(f".corrupt-{int(time.time())}.json")
        try:
            STATE_FILE.replace(quarantine)
            kept = str(quarantine)
        except OSError:
            kept = "could not be moved aside"
        self.state_recovery = {
            "at": int(time.time()),
            "reason": "state file and backup were both unreadable",
            "quarantined": kept,
            "error": str(problem),
        }
        log.error(
            "paper state could not be read (%s). The account starts from the "
            "configured equity with no positions. The damaged file was kept as "
            "%s — do not delete it before checking the trading record.", problem, kept)

    def _recover(self, path: Path, why: str) -> None:
        raw = json.loads(path.read_text(encoding="utf-8"))
        self._apply_state(raw)
        self.state_recovery = {"at": int(time.time()), "reason": why, "recovered_from": str(path)}
        log.warning("paper state: %s (%s)", why, path)

    def _retained_orders(self) -> list[OrderEvent]:
        """What a restart must not lose — three budgets, not one tail.

        * ``REALIZED_KINDS`` (tp1/partial/close) are kept **without an age
          limit**. They are the account's ledger: the daily/weekly kill-switch
          windows read them, and so does every attempt to answer "where did the
          money go". Losing them is not theoretical. On 2026‑12‑29 the surviving
          state file explained −3 817 of a −20 684 equity move: the days that
          logged 4 652–6 515 refusals each had filled the single 400-event tail
          with rejects, so every closed trade older than eight days was dropped
          at the next `save()` — roughly 80 % of the trading history.
        * ``EXECUTION_KINDS`` (submit/fill) are what moved cash, so the ledger
          and the cash balance can be reconciled at all.
        * ``reject`` is capped and newest-first: noise, useful for a day, never
          the ledger. It is the only thing that should ever be thrown away.
        """
        realized = [e for e in self.orders if e.kind in REALIZED_KINDS]
        ledger = [e for e in self.orders if e.kind in LEDGER_KINDS]
        executions = [e for e in self.orders if e.kind in EXECUTION_KINDS][-EXECUTION_TAIL:]
        refusals = [e for e in self.orders if e.kind == "reject"][-REJECT_TAIL:]
        # Same event object can only land in one bucket; the dict is here so an
        # event kind added later cannot be duplicated by two overlapping slices.
        unique = {id(e): e for e in (*realized, *ledger, *executions, *refusals)}
        return sorted(unique.values(), key=lambda e: float(e.ts))

    def start_ledger_epoch(self, new_start_equity: float, *, reason: str = "") -> dict:
        """Begin a fresh ledger epoch at the given equity.

        Re-bases `start_equity` (and the peak/drawdown) to the current real
        balance, so `cash` and `start_equity` reconcile from this point on.
        The previous epoch's `start_equity` and the reason are recorded as a
        `ledger-reset` order event — the history is not erased, it is
        contextualised. Returns a summary of what changed.

        This is an operator action, not a routine call: it exists so an
        account whose early history was lost (or whose ledger and cash have
        drifted apart) can be re-based to the real balance with a recorded
        reason, instead of carrying an unexplained gap forever.
        """
        if not math.isfinite(new_start_equity) or new_start_equity <= 0:
            raise ValueError("new_start_equity must be a positive finite number")
        old_start = self.start_equity
        self.start_equity = float(new_start_equity)
        self.equity = float(new_start_equity)
        self.cash = float(new_start_equity)
        self.peak_equity = float(new_start_equity)
        self.max_drawdown_pct = 0.0
        self.equity_curve = [(time.time(), float(new_start_equity))]
        self.curve_started_at = float(self.equity_curve[0][0])
        self.ledger_epoch += 1
        self.ledger_epoch_at = float(self.equity_curve[0][0])
        self.orders.append(OrderEvent(
            time.time(), "ledger-reset", "—", "—", 0.0, 0.0,
            {"reason": reason or "operator-rebase",
             "previous_start_equity": round(old_start, 2),
             "new_start_equity": round(float(new_start_equity), 2),
             "ledger_epoch": self.ledger_epoch},
        ))
        self.save()
        return {
            "ledger_epoch": self.ledger_epoch,
            "previous_start_equity": round(old_start, 2),
            "new_start_equity": round(float(new_start_equity), 2),
            "reason": reason or "operator-rebase",
        }

    def save(self):
        """Write the account atomically: temp file, fsync, rename.

        `os.replace` is the only step that changes what a reader sees, and it is
        atomic on POSIX, so a crash leaves either the old document or the new
        one — never a truncated one. The previous good document is kept as
        `.bak`, which is what makes recovery possible when the filesystem does
        not honour the rename ordering after a power cut.
        """
        payload = json.dumps({
            "ts": datetime.now(UTC).isoformat(),
            "start_equity": self.start_equity,
            "ledger_epoch": self.ledger_epoch,
            "ledger_epoch_at": self.ledger_epoch_at,
            "equity": self.equity,
            "cash": self.cash,
            "equity_curve": [list(x) for x in self.equity_curve[-EQUITY_CURVE_POINTS:]],
            # The curve above is truncated; these two are not.
            "peak_equity": self.peak_equity,
            "max_drawdown_pct": self.max_drawdown_pct,
            "curve_started_at": self.curve_started_at,
            "positions": {k: v.__dict__ for k, v in self.positions.items()},
            "orders": [e.__dict__ for e in self._retained_orders()],
            "halted": bool(self.halted or getattr(self.risk, "halted", False)),
            "halt_reasons": sorted(getattr(self.risk, "trigger_reasons", []) or []),
            "resumed_at": float(getattr(self.risk, "resumed_at", 0.0) or 0.0),
            "risk_resume_baseline_at": float(self.risk_resume_baseline_at or 0.0),
            "risk_resume_baselines": self.risk_resume_baselines,
            "risk_resume_baseline_migrated": bool(self.risk_resume_baseline_migrated),
            "manual_halt": bool(
                getattr(self.risk, "manual_halt", False)
                or "manual-halt" in (getattr(self.risk, "trigger_reasons", []) or [])
                or ((self.halted or getattr(self.risk, "halted", False))
                    and not (getattr(self.risk, "trigger_reasons", []) or []))),
            "daily_halt_until": float(getattr(self.risk, "daily_halt_until", 0.0) or 0.0),
            "weekly_halt": bool(getattr(self.risk, "weekly_halt", False)),
            "weekly_halt_at": float(getattr(self.risk, "weekly_halt_at", 0.0) or 0.0),
            "consecutive_cooldown_until": float(
                getattr(self.risk, "consecutive_cooldown_until", 0.0) or 0.0),
            "consecutive_floor": float(getattr(self.risk, "consecutive_floor", 0.0) or 0.0),
            "last_risk_tier_drop_at": float(
                getattr(self.risk, "last_risk_tier_drop_at", 0.0) or 0.0),
            "risk_tier": int(getattr(self.risk, "risk_tier", 0) or 0),
            "risk_review_note": str(getattr(self.risk, "review_note", "") or ""),
            "risk_reviewed_at": float(getattr(self.risk, "reviewed_at", 0.0) or 0.0),
        }, ensure_ascii=False, indent=1)
        tmp = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if STATE_FILE.exists():
            with contextlib.suppress(OSError):
                os.replace(STATE_FILE, _backup_path(STATE_FILE))
        os.replace(tmp, STATE_FILE)

    # --------- market helpers ----------
    def _pos_rate(self, pos: Position) -> float:
        """Quote units per USD used to value this position **now**.

        It used to be the rate recorded at entry, permanently. That is only
        correct if the account bought Tomans and held them; the account holds
        USDT. With a locked rate, a Toman that halves doubles the reported USD
        value of an untouched BTC/IRT position — a 100 % gain nobody earned —
        and every subsequent order looks proportionally safer than it is.

        The live rate is preferred; the entry rate remains as a fallback for a
        position opened before a rate was ever read, and as the last resort 1.0
        is *not* used: that would treat Toman as dollars (×100,000).
        """
        if self.usdt_irt > 0:
            return self.usdt_irt
        if pos.quote_usd > 0:
            return pos.quote_usd
        if pos.size_quote and pos.size_usd:
            return pos.size_quote / pos.size_usd
        return 1.0

    async def _mid_price(self, symbol: str) -> float:
        # A fresh WebSocket book is the same price a REST poll would return, one
        # request earlier. Marking every open position used to hit REST on every
        # tick even while the socket was delivering — the log looked like the
        # socket had failed. A stale book (or no socket) falls through to REST,
        # so the fallback is the exception, not the rule.
        if hot_mid_hook is not None:
            try:
                live_px = hot_mid_hook(symbol)
            except Exception:  # a bad hook must not stop a mark
                live_px = None
            if live_px and live_px > 0:
                return float(live_px)
        ob = await self.client.get_orderbook(symbol)
        if ob and ob.get("asks") and ob.get("bids"):
            a = float(ob["asks"][0][0])
            b = float(ob["bids"][0][0])
            return (a + b) / 2
        if s := ob and ob.get("lastTradePrice"):
            return float(s)
        raise ValueError(f"no price for {symbol}")

    async def _safe_mid(self, symbol: str) -> float:
        """`_mid_price` that answers 0.0 instead of raising.

        Used on rejection paths: a missing book must not turn "your limit does
        not cross" into a traceback.
        """
        try:
            return float(await self._mid_price(symbol))
        except (ValueError, KeyError, TypeError, IndexError, OSError):
            return 0.0

    async def _fx(self, *, force: bool = False) -> Rate | None:
        """The USDT/IRT rate, re-read when older than ``RATE_TTL_S``.

        Returns ``None`` when the exchange cannot answer and there is no
        previous value. Callers must treat ``None`` as "no rate", never as 1.0.
        """
        fresh = self.usdt_irt > 0 and (time.time() - self.usdt_irt_at) < RATE_TTL_S
        if not fresh or force:
            try:
                stats = await self.client.get_market_stats()
                # Stats are keyed by the tradable symbol (`USDTIRT`), which is
                # what the documented `usdt-rls` key becomes at the boundary.
                row = (stats.get("stats") or {}).get("USDTIRT") or {}
                px = float(row.get("latest") or row.get("last") or 0)
                if px > 0:
                    self.usdt_irt = px
                    self.usdt_irt_at = time.time()
            except Exception as e:  # handled by the caller
                log.warning("fx rate unavailable: %s", e)
        if self.usdt_irt <= 0:
            return None
        try:
            rate = Rate(toman_per_usdt=self.usdt_irt, as_of=self.usdt_irt_at,
                        source="usdt-irt", max_age_s=RATE_TTL_S)
        except NoRate:
            return None
        if rate.is_stale:
            # A rate that could not be refreshed is not a rate. Returning it let
            # `/api/risk/whatif` crash with `NoRate: 1935s old` (the caller did
            # `require_fresh`) while `place_limit` priced the very same order
            # with it and booked a fill — the preview refused, the broker
            # accepted, and only one of them was right. `None` makes every
            # caller take the `no-fx-rate` branch it already has.
            if not self._stale_rate_logged:
                log.warning(
                    "no fresh USDT/IRT rate: the cached one is %.0fs old "
                    "(limit %.0fs) and the exchange is not answering; "
                    "IRT-priced orders and previews are refused",
                    rate.age_s, rate.max_age_s)
                self._stale_rate_logged = True
            return None
        self._stale_rate_logged = False
        return rate

    async def _quote_rate(self, symbol: str) -> float:
        """Quote units per USD: 1.0 for a USDT pair, the USDT/IRT rate otherwise.

        Returns 0.0 when an IRT pair has no rate. ``place_limit`` turns that into
        the named `no-fx-rate` rejection; nothing downstream may substitute 1.0.
        """
        if not symbol.upper().endswith("IRT"):
            return 1.0
        rate = await self._fx()
        return rate.toman_per_usdt if rate else 0.0

    async def _execution_price(self, symbol: str, side: str, qty: float,
                               limit: float | None = None) -> tuple[float, float]:
        """Return (avg_price, fill_quantity) walking the orderbook.

        With ``limit``, only the levels the limit actually crosses are taken: a
        buy at 100 fills against asks priced 100 or below, a sell at 100 against
        bids at 100 or above. Whatever the book cannot fill inside the limit is
        left unfilled (`filled_qty < qty`) instead of filled anyway.

        Without that condition a limit order was filled at its own price, for
        its full size, without reading the book at all. The paper account
        therefore bought below the market and sold above it at any size — the
        one behaviour that makes a paper result meaningless, because the
        "profit" is the distance between the limit and the market.
        """
        ob = await self.client.get_orderbook(symbol)
        levels = ob["asks"] if side == "buy" else ob["bids"]
        filled_qty = 0.0
        cost = 0.0
        for price, amount in levels:
            p, a = float(price), float(amount)
            if limit is not None:
                crosses = p <= limit if side == "buy" else p >= limit
                if not crosses:
                    # Sorted from the touch outwards, so once a level is
                    # outside the limit every later level is too.
                    break
            take = min(a, qty - filled_qty)
            cost += p * take
            filled_qty += take
            if filled_qty >= qty:
                break
        if filled_qty == 0:
            return 0.0, 0.0
        return cost / filled_qty, filled_qty

    # --------- size to the R the book can still deliver ----------
    async def _fit_fill_to_rr(self, symbol: str, side: str, qty: float,
                              stop: float, tp1: float, tp2: float
                              ) -> tuple[float, float] | None:
        """Largest quantity whose book fill still clears ``MIN_RR`` on TP2.

        The average price of a book walk is monotone in quantity, so bisection
        is exact here. Returns ``(fill_price, qty)`` for the biggest order that
        fits, or ``None`` when even the touch is already past the floor — the
        answer the caller turns into ``execution-depth-too-thin``.
        """
        try:
            ob = await self.client.get_orderbook(symbol)
        except Exception as exc:  # preview/place already fail closed on no book
            log.info("size-to-rr: no book for %s (%s)", symbol, exc)
            return None
        rows: list[tuple[float, float]] = []
        for level in (ob.get("asks") if side == "buy" else ob.get("bids")) or []:
            try:
                p, a = float(level[0]), float(level[1])
            except (TypeError, ValueError, IndexError):
                continue
            if math.isfinite(p) and math.isfinite(a) and p > 0 and a > 0:
                rows.append((p, a))
        if not rows:
            return None

        def quote_for(amount: float) -> tuple[float, float]:
            cost = 0.0
            filled = 0.0
            for p, a in rows:
                take = min(a, amount - filled)
                if take <= 0:
                    break
                cost += p * take
                filled += take
                if filled >= amount:
                    break
            if filled <= 0:
                return 0.0, 0.0
            avg = cost / filled
            slip = avg * SLIP_BPS / 10000
            return (avg + slip if side == "buy" else avg - slip), filled

        def clears(price: float, amount: float) -> bool:
            price = round_price(price, symbol)
            amount = truncate_amount(amount, symbol)
            if price <= 0 or amount <= 0:
                return False
            bad, _ = _execution_plan_error(side, price, stop, tp1, tp2)
            return bad is None

        # Probe the touch with a quantity the pair can actually express: a
        # 1e-12 sentinel truncates to zero on every market and would report
        # "nothing fits" even when the best level is perfectly usable.
        probe = min(float(qty), rows[0][1])
        touch_price, touch_filled = quote_for(probe)
        if not clears(touch_price, touch_filled):
            return None
        lo, hi = 0.0, min(float(qty), sum(a for _, a in rows))
        full_price, full_qty = quote_for(hi)
        if clears(full_price, full_qty) and full_qty >= hi - 1e-12:
            return round_price(full_price, symbol), truncate_amount(full_qty, symbol)
        for _ in range(60):
            mid = (lo + hi) / 2
            price, amount = quote_for(mid)
            if amount >= mid - 1e-12 and clears(price, amount):
                lo = mid
            else:
                hi = mid
        price, amount = quote_for(lo)
        if not clears(price, amount):
            return None
        return round_price(price, symbol), truncate_amount(amount, symbol)

    # --------- shared execution quote ----------
    async def _execution_quote(self, symbol: str, side: str, qty: float,
                               price: float | None, stop: float | None,
                               tp1: float | None, tp2: float | None) -> dict[str, Any]:
        """Price/round one candidate exactly as ``place_limit`` will.

        This is the single source of truth for the market-fill estimate and the
        unchanged-target geometry gate. It performs no account mutation and
        writes no order event, so the queue can preview the same decision the
        broker will enforce at submit time.
        """
        mid_at_submit = 0.0
        execution = "market" if price is None else "limit"
        # Both branches walk the same book. A limit order is not a promise to
        # fill: it fills against the levels at or inside its price, and only for
        # the size those levels hold.
        px, filled_qty = await self._execution_price(symbol, side, qty, limit=price)
        if not px:
            # Nothing in the book satisfies the limit (or the book is empty).
            # The two are different answers for the queue: "wait" vs "no market".
            return {"reason": "no-cross" if price is not None else "no-depth",
                    "fill_price": 0.0, "filled_qty": 0.0,
                    "mid_at_submit": await self._safe_mid(symbol),
                    "execution": execution, "execution_rr": None,
                    "stop": stop, "tp1": tp1, "tp2": tp2,
                    "requested_qty": qty, "unfilled_qty": qty}
        if price is None:
            mid_at_submit = float(await self._mid_price(symbol))
            slip = px * SLIP_BPS / 10000
            fill_price = px + slip if side == "buy" else px - slip
        else:
            # The fill happens at the *book* price, which the limit condition
            # already guarantees is no worse than `price`. Filling at `price`
            # would hand back the difference as profit on every order.
            fill_price = px
            mid_at_submit = float(await self._safe_mid(symbol))

        filled_qty = truncate_amount(filled_qty, symbol)
        fill_price = round_price(fill_price, symbol)
        if filled_qty <= 0 or fill_price <= 0:
            return {"reason": "precision", "fill_price": fill_price, "filled_qty": filled_qty,
                    "mid_at_submit": mid_at_submit, "execution": execution,
                    "execution_rr": None, "stop": stop, "tp1": tp1, "tp2": tp2}

        stop_px = stop if stop is not None else fill_price * (0.96 if side == "buy" else 1.04)
        tp1_px = tp1 if tp1 is not None else fill_price * (1.04 if side == "buy" else 0.96)
        tp2_px = tp2 if tp2 is not None else fill_price * (1.06 if side == "buy" else 0.94)
        reason, execution_rr = _execution_plan_error(side, fill_price, stop_px, tp1_px, tp2_px)
        size_reduced: dict[str, Any] | None = None
        if (reason == "execution-rr-too-low" and EXEC_SIZE_TO_RR
                and execution_rr is not None and price is None):
            # A market order that cannot carry its own R:R is a size problem,
            # not a plan problem: ask the book for the biggest order it can
            # fill inside the floor, and say exactly why if there is none.
            fit = await self._fit_fill_to_rr(symbol, side, qty, stop_px, tp1_px, tp2_px)
            notional = 0.0 if fit is None else fit[0] * fit[1]
            if fit is None or notional < EXEC_MIN_NOTIONAL_USD:
                return {"reason": "execution-depth-too-thin", "fill_price": fill_price,
                        "filled_qty": 0.0, "mid_at_submit": mid_at_submit,
                        "execution": execution, "execution_rr": execution_rr,
                        "stop": stop_px, "tp1": tp1_px, "tp2": tp2_px,
                        "requested_qty": qty,
                        "max_qty": None if fit is None else fit[1],
                        "max_notional": round(notional, 2),
                        "min_notional": EXEC_MIN_NOTIONAL_USD}
            size_reduced = {
                "requested_qty": round(qty, 10),
                "qty": round(fit[1], 10),
                "requested_notional": round(fill_price * filled_qty, 2),
                "notional": round(notional, 2),
            }
            fill_price, filled_qty = fit
            reason, execution_rr = _execution_plan_error(
                side, fill_price, stop_px, tp1_px, tp2_px
            )
        out: dict[str, Any] = {
            "reason": reason, "fill_price": fill_price, "filled_qty": filled_qty,
            "mid_at_submit": mid_at_submit, "execution": execution,
            "execution_rr": execution_rr, "stop": stop_px, "tp1": tp1_px, "tp2": tp2_px,
        }
        if size_reduced is not None:
            out["size_reduced"] = size_reduced
        return out

    async def execution_preview(self, symbol: str, side: str, qty: float,
                                stop: float | None = None, tp1: float | None = None,
                                tp2: float | None = None,
                                price: float | None = None) -> dict[str, Any]:
        """Read-only executable preview for the approval queue.

        ``executable`` is a point-in-time statement about depth, precision and
        TP2 geometry, not a reservation. The broker still re-runs every gate at
        submit. Missing/invalid inputs fail closed.
        """
        as_of = time.time()
        base = {
            "symbol": symbol.upper(), "side": side, "as_of": as_of,
            "plan_entry": None, "execution_entry": None, "execution_rr": None,
            "min_rr": MIN_RR, "depth_ok": False, "depth_sufficient": False,
            "requested_qty": float(qty) if math.isfinite(qty) else None,
            "filled_qty": None, "unfilled_qty": float(qty) if math.isfinite(qty) and qty > 0 else None,
            "partial_fill": False, "executable": False, "blocked_by": None,
            "stop": stop, "tp1": tp1, "tp2": tp2,
        }
        if side not in ("buy", "sell") or not math.isfinite(qty) or qty <= 0:
            return {**base, "blocked_by": "execution-plan-invalid"}
        if self.halted or getattr(self.risk, "halted", False):
            return {**base, "blocked_by": "halted"}
        if len([p for p in self.positions.values() if p.state != "CLOSED"]) >= self.concurrent_limit:
            return {**base, "blocked_by": "concurrent-cap"}
        if not self.cash:
            return {**base, "blocked_by": "no-cash"}
        if market_closed_hook and market_closed_hook(symbol):
            return {**base, "blocked_by": "market-closed"}
        try:
            quote = await self._execution_quote(symbol, side, qty, price, stop, tp1, tp2)
        except Exception as exc:  # preview must fail closed, not raise
            log.warning("execution preview unavailable for %s: %s", symbol, exc)
            return {**base, "blocked_by": "execution-preview-unavailable"}
        fill_price = float(quote.get("fill_price") or 0.0)
        filled_qty = float(quote.get("filled_qty") or 0.0)
        # Depth describes the quote, not the mere presence of a limit price.
        # A non-crossing limit has no executable depth; a partial fill has some
        # depth but is not sufficient for the requested quantity.  Partial
        # fills remain allowed by policy, so ``executable`` and
        # ``depth_sufficient`` are deliberately different fields.
        depth_ok = fill_price > 0 and filled_qty > 0
        depth_sufficient = filled_qty >= qty - 1e-12
        unfilled_qty = max(0.0, float(qty) - filled_qty)
        out = {
            **base,
            "plan_entry": price,
            "execution_entry": fill_price if fill_price > 0 else None,
            "execution_rr": quote.get("execution_rr"),
            "depth_ok": depth_ok,
            "depth_sufficient": depth_sufficient,
            "filled_qty": filled_qty if filled_qty > 0 else None,
            "unfilled_qty": unfilled_qty,
            "partial_fill": filled_qty > 0 and not depth_sufficient,
            "stop": quote.get("stop"), "tp1": quote.get("tp1"), "tp2": quote.get("tp2"),
            "execution": quote.get("execution"),
            "mid_at_submit": quote.get("mid_at_submit") or None,
            # 3.3.5 — present only when the book forced a smaller order, so
            # the queue can say "reduced to fit the book" instead of showing a
            # size the operator never chose.
            **({"size_reduced": quote["size_reduced"]} if "size_reduced" in quote else {}),
        }
        reason = quote.get("reason")
        if reason:
            return {**out, "executable": False, "blocked_by": reason}
        return {**out, "executable": True, "blocked_by": None}

    # --------- order lifecycle ----------
    @staticmethod
    def _refusal_extra(quote: dict[str, Any], reason: str, detail: str, levels: dict[str, Any],
                       execution_rr: float | None, execution: str, source: str) -> dict[str, Any]:
        """The reject payload, plus the numbers that make a thin book actionable.

        `execution-depth-too-thin` is the one refusal an operator can act on
        without reading the code: it says what the book could take, what the
        account considers worth placing, and therefore how far apart the two
        are. Without them the sentence reads like a bug.
        """
        extra: dict[str, Any] = {"reason": reason, "detail": detail, **levels,
                                 "rr": execution_rr, "min_rr": MIN_RR,
                                 "execution": execution, "source": source}
        for key in ("requested_qty", "max_qty", "max_notional", "min_notional"):
            if key in quote:
                extra[key] = quote[key]
        if "size_reduced" in quote:
            extra["size_reduced"] = quote["size_reduced"]
        return extra

    def record_refusal(self, symbol: str, side: str, reason: str, *, source: str = "QUEUE",
                       qty: float = 0.0, price: float = 0.0, extra: dict | None = None) -> None:
        """2.5.2 — a refusal decided *before* the broker (queue clock, stale
        scan, moved price) used to leave no trace in the paper book, so the
        daily count of "approvals that never became orders" missed exactly the
        cases the queue work was about. Same `reject` event shape, same file."""
        safe = {k: v for k, v in (extra or {}).items() if isinstance(v, (str, int, float, bool, type(None), dict, list))}
        self.orders.append(OrderEvent(time.time(), "reject", symbol, side, qty, price,
                                      {"reason": reason, "source": source, "pre_broker": True, **safe}))
        self.save()

    async def place_limit(self, symbol: str, side: str, qty: float, price: float | None = None,
                          stop: float | None = None, tp1: float | None = None,
                          tp2: float | None = None, source="SEMI", *,
                          approval_guard: Callable[[], str | None] | None = None,
                          client_order_id: str | None = None) -> Position | None:
        self.last_error = None
        self.refresh_risk_triggers()
        if self.halted or getattr(self.risk, "halted", False):
            self.last_error = "halted: kill switch is armed"
            self.orders.append(OrderEvent(time.time(), "reject", symbol, side, qty, price or 0, {"reason": "halted", "source": source}))
            return None
        if len([p for p in self.positions.values() if p.state != "CLOSED"]) >= self.concurrent_limit:
            self.last_error = f"concurrent-cap: already {self.concurrent_limit} open positions"
            self.orders.append(OrderEvent(time.time(), "reject", symbol, side, qty, price or 0, {"reason": "concurrent-cap", "source": source}))
            return None
        if not self.cash:
            self.last_error = "no-cash: paper account is empty"
            self.orders.append(OrderEvent(time.time(), "reject", symbol, side, qty, price or 0, {"reason": "no-cash", "source": source}))
            return None

        # One shared quote path for preview and submit: same book walk, slip,
        # precision, omitted-level defaults and TP2 geometry gate.
        quote = await self._execution_quote(symbol, side, qty, price, stop, tp1, tp2)
        mid_at_submit = float(quote.get("mid_at_submit") or 0.0)
        execution = str(quote.get("execution") or ("market" if price is None else "limit"))
        fill_price = float(quote.get("fill_price") or 0.0)
        filled_qty = float(quote.get("filled_qty") or 0.0)
        reason = quote.get("reason")
        if reason in ("no-depth", "no-cross"):
            # "no-cross" is the honest answer to a limit the market never
            # reached: the order is refused, not filled at the limit.
            if reason == "no-cross":
                self.last_error = (f"no-cross: book did not trade through the limit "
                                   f"{price} for {side}; nothing filled")
            else:
                self.last_error = "no-depth: orderbook has no liquidity"
            self.orders.append(OrderEvent(time.time(), "reject", symbol, side, qty,
                                          mid_at_submit, {"reason": reason, "source": source,
                                                          "limit": price}))
            return None
        if reason == "precision":
            self.last_error = f"precision: {symbol} qty rounds to zero at the amount step"
            self.orders.append(OrderEvent(time.time(), "reject", symbol, side, qty, fill_price,
                                          {"reason": "precision", "source": source}))
            return None
        stop_px = float(quote["stop"])
        tp1_px = float(quote["tp1"])
        tp2_px = float(quote["tp2"])
        execution_rr = quote.get("execution_rr")
        if reason:
            detail = (f"{reason}: {side} entry={fill_price}, stop={stop_px}, "
                      f"tp1={tp1_px}, tp2={tp2_px}; TP2 R:R must be >= {MIN_RR}")
            self.last_error = detail
            # Keep rejection records JSON-safe, including malformed NaN/Inf.
            levels = {k: v if math.isfinite(v) else str(v)
                      for k, v in {"stop": stop_px, "tp1": tp1_px, "tp2": tp2_px}.items()}
            self.orders.append(OrderEvent(time.time(), "reject", symbol, side, qty, fill_price,
                                          self._refusal_extra(quote, reason, detail, levels,
                                                              execution_rr, execution, source)))
            self.save()
            return None
        notional = fill_price * filled_qty
        fee = notional * _fee_pct(symbol)

        # Everything below is in the *account* currency (USD). IRT pairs are
        # converted with the live USDTIRT rate so a 21,000 IRT order no longer
        # consumes 21,000 USD of the paper balance.
        rate = await self._quote_rate(symbol)
        if rate <= 0:
            self.last_error = "no-fx-rate: USDTIRT price unavailable for IRT-quoted pair"
            self.orders.append(OrderEvent(time.time(), "reject", symbol, side, qty, fill_price, {"reason": "no-fx-rate", "source": source}))
            return None
        notional_usd = notional / rate
        fee_usd = fee / rate
        # A long spends cash; a short sale credits proceeds and creates a base
        # asset liability. The liability is marked separately below, so this
        # cash credit must not be treated as profit.
        cash_delta = -(notional_usd + fee_usd) if side == "buy" else notional_usd - fee_usd

        # Hard cap: no single position may exceed 25% of equity (ADR-0008).
        cap = 0.25 * max(self.equity, 1e-9)
        if notional_usd > cap:
            self.last_error = (
                f"single-asset-cap: notional ${notional_usd:,.2f} exceeds 25% of equity (${cap:,.2f})"
            )
            self.orders.append(OrderEvent(time.time(), "reject", symbol, side, qty, fill_price, {"reason": "single-asset-cap", "source": source}))
            return None

        # Per-trade risk + portfolio heat + cash buffer gates (ADR-0008).
        # Evaluated by the shared `preflight`, which /api/risk/whatif also calls:
        # a preview that used its own copy of these rules would eventually
        # promise trades this function rejects.
        risk_amount = abs(fill_price - stop_px) * filled_qty
        risk_usd = risk_amount / rate
        risk_pct = risk_usd / max(self.equity, 1e-9) * 100
        self.last_preflight = preflight(
            equity=self.equity, cash=self.cash,
            open_heat=getattr(self.risk, "open_heat", 0.0),
            open_positions=len([p for p in self.positions.values() if p.state != "CLOSED"]),
            concurrent_limit=self.concurrent_limit,
            max_heat_pct=getattr(self.risk.cfg, "max_heat_pct", 6.0),
            min_cash_pct=getattr(self.risk.cfg, "min_cash_pct", 10.0),
            max_single_asset_pct=getattr(self.risk.cfg, "max_single_asset_pct", 25.0),
            risk_pct_cap=getattr(self.risk, "effective_risk_pct", getattr(self.risk.cfg, "risk_pct", 0.75)),
            halted=bool(self.halted or getattr(self.risk, "halted", False)),
            notional_usd=notional_usd, fee_usd=fee_usd, risk_usd=risk_usd,
            min_notional_usd=min_notional_usd(symbol, rate),
            market_closed=bool(market_closed_hook and market_closed_hook(symbol)),
        )
        # single-asset-cap is enforced above, before the fee is known; the rest
        # are decided here.
        skip = {"halted", "concurrent-cap", "cash-present", "single-asset-cap"}
        block = next((g for g in self.last_preflight.gates if not g.ok and g.id not in skip), None)
        if block is not None:
            self.last_error = f"{block.id}: {block.detail}"
            self.orders.append(OrderEvent(time.time(), "reject", symbol, side, qty, fill_price,
                                          {"reason": block.id, "detail": block.detail,
                                           "gate_value": block.value, "gate_limit": block.limit,
                                           "stop": stop_px, "risk_pct": risk_pct,
                                           "equity_usd": self.equity, "quote_rate": rate,
                                           "execution": execution, "source": source}))
            self.save()
            return None

        # Last synchronous boundary after all book/FX awaits. A click before
        # expiry must not commit after expiry, nor can two tabs replay a bar.
        reason = approval_guard() if approval_guard is not None else None
        if client_order_id and any(p.client_order_id == client_order_id for p in self.positions.values()):
            reason = "queue-proposal-already-used"
        if reason:
            self.last_error = reason
            self.orders.append(OrderEvent(time.time(), "reject", symbol, side, qty, fill_price,
                                          {"reason": reason, "source": source}))
            return None

        # take position
        # The id needs a unique tail: two orders on one symbol inside the same
        # millisecond used to produce the same `pp-…` key, and the second
        # position silently replaced the first in `self.positions` — the cash
        # for both was gone, one position was not.
        tail = uuid.uuid4().hex[:8]
        pid = f"pp-{int(time.time() * 1000)}-{symbol}-{tail}"
        # 27 characters: "nobi-" + epoch millis + 8 hex. The exchange documents a
        # 32-character limit and deduplicates on it.
        coid = client_order_id or f"nobi-{int(time.time() * 1000)}-{tail}"[:32]
        pos = Position(
            id=pid, symbol=symbol, side=side, entry_price=fill_price,
            qty=filled_qty, size_quote=notional,
            stop=stop_px,
            tp1=tp1_px,
            tp2=tp2_px,
            stop_pct=abs(fill_price - stop_px) / fill_price * 100,
            opened_at=time.time(), state="OPEN",
            filled_qty=filled_qty,
            requested_qty=float(qty),
            max_favorable=0.0, max_adverse=0.0,
            last_price=fill_price,
            risk_amount=risk_amount,
            size_usd=notional_usd,
            risk_usd=risk_usd,
            risk_pct=risk_pct,
            quote="IRT" if symbol.upper().endswith("IRT") else "USDT",
            quote_usd=rate,
            client_order_id=coid,
            execution=execution,
            mid_at_submit=mid_at_submit,
        )
        self.positions[pid] = pos
        self.risk.open_heat = round(getattr(self.risk, "open_heat", 0.0) + risk_pct, 4)
        self.cash += cash_delta
        self.orders.append(OrderEvent(time.time(), "submit", symbol, side, filled_qty, fill_price,
                                      {"source": source, "clientOrderId": coid,
                                       "execution": execution, "mid": mid_at_submit,
                                       "requested": float(qty)}))
        self.orders.append(OrderEvent(time.time(), "fill", symbol, side, filled_qty, fill_price,
                                      {"source": source, "fee": fee, "clientOrderId": coid,
                                       **({"size_reduced": quote["size_reduced"]}
                                          if "size_reduced" in quote else {}),
                                       "requested": float(qty),
                                       "unfilled": max(0.0, float(qty) - filled_qty),
                                       "partial_fill": filled_qty < float(qty) - 1e-12,
                                       # The account has to be able to audit itself:
                                       # `fee`/`qty` are in the pair's quote currency, so
                                       # without these three fields a reconciliation of
                                       # `cash` against the ledger needs the FX rate of a
                                       # past moment, which nothing recorded.
                                       "size_usd": round(notional_usd, 2),
                                       "quote_rate": rate,
                                       "fee_usd": round(fee_usd, 6)}))
        self._mark_equity_minute()
        self.save()
        return pos

    async def flatten(self, reason: str = "manual-flat") -> dict:
        """Close every open position at the book, and say what happened.

        `/api/paper/halt?flat=true` accepted the flag, audited it and sent it to
        Telegram — and closed nothing. An operator arming the kill switch during
        a drawdown was told the book had been flattened while every position was
        still open and still exposed.

        Returns `closed` / `failed` / `still_open` rather than a boolean, because
        a thin exit book means "some of this did not work" and the caller has to
        be able to say so.
        """
        open_ids = [pid for pid, p in self.positions.items() if p.state != "CLOSED"]
        before = len(open_ids)
        for pid in open_ids:
            pos = self.positions.get(pid)
            if pos is None or pos.state == "CLOSED":
                continue
            try:
                await self._close(pid, reason)
            except Exception as exc:  # one bad position must not abort the rest
                log.warning("flatten %s failed: %s", pid, exc)
        still = [pid for pid, p in self.positions.items() if p.state != "CLOSED"]
        closed = before - len(still)
        if closed:
            self.save()
        return {
            "requested": before,
            "closed": closed,
            "failed": len(still),
            "still_open": [
                {"id": pid, "symbol": self.positions[pid].symbol,
                 "remaining_qty": round(float(self.positions[pid].filled_qty), 8)}
                for pid in still
            ],
        }

    async def _close(self, pos_id: str, reason: str):
        """Exit as much of the open leg as the book actually supports.

        A thin exit book must not turn a partial sale into a full close. The
        sold fraction releases its proportional cost basis and realizes only
        its own PnL; any residual stays open, keeps its proportional risk
        budget, and can be retried by the next evaluation. Only a zero residual
        writes CLOSED/closed_at/close_reason.
        """
        pos = self.positions.get(pos_id)
        if not pos or pos.state == "CLOSED":
            return
        open_qty = float(pos.filled_qty)
        if open_qty <= 0:
            return
        spx, sold_qty = await self._execution_price(pos.symbol, "sell" if pos.side == "buy" else "buy", open_qty)
        if not spx or sold_qty <= 0:
            self.orders.append(OrderEvent(time.time(), "reject", pos.symbol, pos.side, open_qty, 0,
                                          {"reason": "revert-failed",
                                           "clientOrderId": pos.client_order_id}))
            return
        sold_qty = min(float(sold_qty), open_qty)
        fraction = sold_qty / open_qty
        notional_out = spx * sold_qty
        rate = self._pos_rate(pos)
        fee_out = notional_out * _fee_pct(pos.symbol)
        fee_out_usd = fee_out / rate
        cost_basis_quote = pos.size_quote * fraction
        cost_basis_usd = pos.size_usd * fraction
        if pos.side == "buy":
            pnl_net = (notional_out - cost_basis_quote) / rate - fee_out_usd
            self.cash += notional_out / rate - fee_out_usd
        else:
            pnl_net = (cost_basis_quote - notional_out) / rate - fee_out_usd
            # Closing a short buys the base asset back. It consumes the exit
            # notional plus the exit fee; it must not release the entry basis a
            # second time (the sale proceeds were already credited at entry).
            self.cash -= notional_out / rate + fee_out_usd

        risk_pnl, allocated_resume_baseline = self._risk_exit_pnl(pos, sold_qty, pnl_net)
        pos.filled_qty = max(0.0, open_qty - sold_qty)
        pos.size_quote = max(0.0, pos.size_quote - cost_basis_quote)
        pos.size_usd = max(0.0, pos.size_usd - cost_basis_usd)
        pos.realized_pnl += pnl_net
        pos.last_price = spx

        # Floating-point dust is not an open position. The relative term keeps
        # large base-asset quantities from leaving a meaningless residual.
        residual_is_dust = pos.filled_qty <= max(1e-9, open_qty * 1e-12)
        if residual_is_dust:
            pos.filled_qty = 0.0
            pos.size_quote = 0.0
            pos.size_usd = 0.0
            pos.state = "CLOSED"
            pos.closed_at = time.time()
            pos.close_reason = reason
            kind = "close"
        else:
            pos.state = "PARTIAL"
            kind = "partial"

        # _mark_equity_minute recomputes open heat from the remaining fraction;
        # subtracting the full entry risk here would double-release partial legs.
        self._mark_equity_minute()
        self.orders.append(OrderEvent(time.time(), kind, pos.symbol, pos.side, sold_qty, spx,
                                      {"reason": reason, "pnl": pnl_net, "fee": fee_out,
                                       "size_usd": round(notional_out / rate, 2),
                                       "quote_rate": rate,
                                       "fee_usd": round(fee_out_usd, 6),
                                       "risk_pnl": risk_pnl,
                                       "risk_resume_baseline_pnl": allocated_resume_baseline,
                                       "position_id": pos.id,
                                       "risk": pos.risk_usd, "clientOrderId": pos.client_order_id,
                                       "requested_exit_qty": open_qty,
                                       "remaining_open": pos.filled_qty,
                                       # 2.5.2 (item 9) — the model stop the exit was measured
                                       # against, and how far the real fill landed past it.
                                       **stop_slip(pos.side, float(pos.entry_price), float(pos.stop), float(spx))}))
        self.save()

    async def evaluate_positions(self):
        """Called on every scan tick: triggers TP1/SL/trailing based on fresh prices."""
        to_close = []
        changed = False
        for pid, pos in self.positions.items():
            if pos.state == "CLOSED":
                continue
            # derive live price
            try:
                mid = await self._mid_price(pos.symbol)
            except Exception:
                continue
            pos.last_price = mid
            base_entry = pos.entry_price
            diff = (mid - base_entry) / base_entry * 100
            if pos.side == "sell":
                diff = -diff
            pos.max_favorable = max(pos.max_favorable, diff)
            pos.max_adverse = min(pos.max_adverse, diff)
            # TP1 (50% exit at first target)
            hit_tp1 = (pos.side == "buy" and mid >= pos.tp1) or (pos.side == "sell" and mid <= pos.tp1)
            hit_sl = (pos.side == "buy" and mid <= pos.stop) or (pos.side == "sell" and mid >= pos.stop)
            if hit_tp1 and not pos.tp1_filled:
                exit_qty = pos.filled_qty * 0.5
                out_side = "sell" if pos.side == "buy" else "buy"
                # TP1 is an exit like any other: walk the book, never fill at
                # `mid`. A mid fill pretended the liquidity a print at the
                # target does not prove — no depth check, no spread, so large
                # TP1s "filled" 100% in accounts the book could not absorb.
                spx, sold_qty = await self._execution_price(pos.symbol, out_side, exit_qty)
                if spx and sold_qty and sold_qty > 0:
                    # Single attempt: sell what the book takes of the TP1 half
                    # (full when depth allows), release only that fraction's
                    # cost basis, and mark TP1 done — the remainder rides with
                    # the ratchet below. An empty book sells nothing and does
                    # not arm the ratchet: the next scan retries, the same
                    # contract `_close` uses for a residual.
                    frac = min(1.0, sold_qty / pos.filled_qty) if pos.filled_qty > 0 else 0.0
                    notional_tp1 = sold_qty * spx
                    rate = self._pos_rate(pos)
                    fee_tp1 = notional_tp1 * _fee_pct(pos.symbol)
                    cost_basis_tp1 = pos.size_usd * frac
                    if pos.side == "buy":
                        pnl_tp1 = (notional_tp1 - pos.size_quote * frac) / rate - fee_tp1 / rate
                        self.cash += notional_tp1 / rate - fee_tp1 / rate
                    else:
                        pnl_tp1 = (pos.size_quote * frac - notional_tp1) / rate - fee_tp1 / rate
                        self.cash -= notional_tp1 / rate + fee_tp1 / rate
                    risk_pnl_tp1, allocated_resume_baseline_tp1 = self._risk_exit_pnl(
                        pos, sold_qty, pnl_tp1)
                    pos.filled_qty -= sold_qty
                    pos.size_quote -= pos.size_quote * frac
                    pos.size_usd -= cost_basis_tp1
                    pos.realized_pnl += pnl_tp1
                    pos.state = "PARTIAL"
                    pos.tp1_filled = True
                    changed = True
                    self.orders.append(OrderEvent(time.time(), "tp1", pos.symbol, pos.side, sold_qty, spx,
                                                  {"pnl_pct": diff, "pnl": pnl_tp1, "fee": fee_tp1,
                                                   "size_usd": round(notional_tp1 / rate, 2),
                                                   "quote_rate": rate,
                                                   "fee_usd": round(fee_tp1 / rate, 6),
                                                   "risk_pnl": risk_pnl_tp1,
                                                   "risk_resume_baseline_pnl": allocated_resume_baseline_tp1,
                                                   "position_id": pos.id,
                                                   "risk": pos.risk_usd,
                                                   "requested_exit_qty": exit_qty,
                                                   "clientOrderId": pos.client_order_id}))
            # Breakeven + entry fee ratchet after TP1: lock entry * (1 + fee)
            # so the remainder exits net-flat. It does NOT trail the price —
            # it moves once, to that fixed level (same number in the backtest
            # and in journal.TRAIL_R).
            if pos.tp1_filled:
                old_stop = pos.stop
                if pos.side == "buy":
                    pos.stop = max(pos.stop, pos.entry_price * (1 + FEE_PCT))
                else:
                    pos.stop = min(pos.stop, pos.entry_price * (1 - FEE_PCT))
                changed = changed or pos.stop != old_stop
            stop_now = hit_sl or (
                pos.tp1_filled and pos.filled_qty > 0
                and ((pos.side == "buy" and mid <= pos.stop)
                     or (pos.side == "sell" and mid >= pos.stop))
            )
            hit_tp2 = pos.tp1_filled and pos.filled_qty > 0 and (
                (pos.side == "buy" and mid >= pos.tp2)
                or (pos.side == "sell" and mid <= pos.tp2)
            )
            if stop_now:
                # Conservative ordering if one tick spans TP2 and the stop.
                to_close.append((pid, "sl-hit" if not pos.tp1_filled else "trail"))
            elif hit_tp2:
                to_close.append((pid, "tp2-hit"))
            elif time.time() - pos.opened_at > 48 * 3600 and abs(diff) < 1:
                # Time stop is only an alternative reason, never a second close.
                to_close.append((pid, "time-stop"))
        for pid, reason in to_close:
            await self._close(pid, reason)
        self._mark_equity_minute()
        if changed:
            self.save()

    def _mark_equity_minute(self):
        """Re-price open legs, and append a curve point at most once a minute.

        The name promised a minute and the code appended on every call — and
        `evaluate_positions` calls this once per position tick (`TICK_S` = 8 s).
        With `save()` keeping 500 points the curve therefore held ~67 minutes,
        which is why a 20.7 % drawdown read as −0.06 % off the curve. The mark
        itself still happens on every tick (`self.equity` is what the risk gates
        size against); only the *history* is throttled.
        """
        # Mark open legs to the last observed price (not to their entry cost).
        open_val = sum(
            (1.0 if p.side == "buy" else -1.0)
            * p.filled_qty * (p.last_price or p.entry_price)
            / self._pos_rate(p)
            for p in self.positions.values()
            if p.state != "CLOSED"
        )
        current_eq = self.cash + open_val
        self.equity = current_eq
        self._sync_open_heat()
        # One place updates the high-water mark, so every path that moves equity
        # (fill, partial exit, close, tick) keeps the same numbers.
        self._track_drawdown(current_eq)
        now = time.time()
        last = float(self.equity_curve[-1][0]) if self.equity_curve else 0.0
        if not self.equity_curve or now - last >= EQUITY_MARK_MIN_S:
            self.equity_curve.append((now, current_eq))

    def _track_drawdown(self, equity: float) -> None:
        """Raise the high-water mark, or deepen the recorded drawdown.

        `max_drawdown_pct` is the deepest point ever measured, not the deepest
        point still visible in a truncated curve. It never decreases.
        """
        if not math.isfinite(equity):
            return
        if equity > self.peak_equity:
            self.peak_equity = equity
            return
        if self.peak_equity > 0:
            dd = (self.peak_equity - equity) / self.peak_equity * 100
            if dd > self.max_drawdown_pct:
                self.max_drawdown_pct = dd

    # --------- metrics ----------
    def metrics(self) -> dict:
        realized = [e for e in self.orders if e.kind in ("tp1", "partial", "close")]
        pnl_list = [e.extra.get("pnl", 0) for e in realized]
        # R-multiple = realised PnL / the amount that was at risk on entry.
        r_mult = [p / e.extra.get("risk", 0) for p, e in zip(pnl_list, realized, strict=True) if e.extra.get("risk")]
        wins = [p for p in pnl_list if p > 0]
        losses = [p for p in pnl_list if p <= 0]
        hit_rate = (len(wins) / len(pnl_list) * 100) if pnl_list else 0
        # A break-even exit is not a positive loss denominator. In particular,
        # [profit, 0] must not turn a read-only dashboard request into ZeroDivisionError.
        loss_total = abs(sum(losses))
        pf = (sum(wins) / loss_total) if loss_total > 0 else (99.99 if wins else 0.0)
        pf_capped = bool(wins) and (loss_total == 0 or pf >= 99.99)
        pf_defined = bool(pnl_list) and (bool(wins) or loss_total > 0)
        pf = min(float(pf), 99.99)
        expectancy = (sum(pnl_list) / len(pnl_list)) if pnl_list else 0
        # The stored high-water mark, not the surviving window. `curve_dd` is
        # kept alongside so the two can be compared: when the curve one is much
        # smaller, that is the truncation, not a recovery.
        eq_vals = [v for _, v in self.equity_curve]
        curve_dd = 0.0
        peak = eq_vals[0] if eq_vals else self.equity
        for v in eq_vals:
            peak = max(peak, v)
            curve_dd = max(curve_dd, (peak - v) / max(peak, 1) * 100)
        # `getattr` because a broker can legitimately reach `metrics()` without
        # `__init__` having run (tests build one that way, and a partially
        # constructed object must not raise on a read-only route).
        mdd = max(float(getattr(self, "max_drawdown_pct", 0.0) or 0.0), curve_dd)
        return {
            "trades": len(pnl_list),
            "exit_events": len(pnl_list),
            "profit_factor_defined": pf_defined,
            "profit_factor_is_capped": pf_capped,
            "measurement": {
                "basis": "retained-exit-events",
                "time_filter_days": None,
                "partial_exits_separate": True,
                "entry_fees_included": False,
                "persisted_event_limit": 400,
                "complete_account_history": False,
                "profit_factor_display_cap": 99.99,
            },
            "start_equity": round(self.start_equity, 2),
            "ledger_epoch": int(getattr(self, "ledger_epoch", 1) or 1),
            "ledger_epoch_at": float(getattr(self, "ledger_epoch_at", 0.0) or 0.0),
            "openPositions": sum(1 for p in self.positions.values() if p.state != "CLOSED"),
            "cash": round(self.cash, 2),
            "equity": round(self.equity, 2),
            "hit_rate": round(hit_rate, 1),
            "profit_factor": round(pf, 2),
            "expectancy": round(expectancy, 2),
            "expectancy_r": round(sum(r_mult) / len(r_mult), 3) if r_mult else 0.0,
            "max_drawdown": round(mdd, 1),
            #: Same number as `max_drawdown` before this field existed, i.e. what
            #: the 500-point window alone reports. Published so the difference is
            #: visible rather than hidden inside one figure.
            "max_drawdown_curve_window": round(curve_dd, 1),
            "peak_equity": round(float(getattr(self, "peak_equity", self.equity) or 0.0), 2),
            "curve_covers_s": round(max(0.0, time.time() - float(
                getattr(self, "curve_started_at", time.time()) or time.time())), 0),
            "drawdown_basis": "all-observed-marks",
            "daily_pnl": round(self.risk.daily_pnl, 2),
        }


PAPER_BROKER: PaperBroker | None = None

#: Set by `main` to the exchange's `isClosed` view of each market. A paper fill
#: in a market the exchange has closed is a fill that could not have happened.
market_closed_hook: Callable[[str], bool] | None = None

#: Set by `main` to the stream executor's *fresh* mid (``None`` when the book
#: is older than the freshness window). Marking positions from the live socket
#: avoids a REST poll per position per tick.
hot_mid_hook: Callable[[str], float | None] | None = None
def get_broker(equity: float, client: NobitexClient, risk: RiskEngine) -> PaperBroker:
    global PAPER_BROKER
    if PAPER_BROKER is None:
        PAPER_BROKER = PaperBroker(equity, client, risk)
    return PAPER_BROKER
