"""Bounded closed-candle approvals. All timestamps are server epoch seconds.

 A source candle opens at t, closes at t+step, and can be approved only until
 t+2*step. Reissuing a preview never moves that deadline. Missing clocks,
unfinished candles, non-LONG signals, composites below MIN_COMPOSITE and
stale data fail closed.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
from collections.abc import Mapping
from typing import Any

TF_SECONDS = {"15m": 900, "1h": 3600, "4h": 14400, "D": 86400}


def _min_atr_pct() -> float:
    """The volatility admission floor, env-overridable, fail-closed to 0 (off).

    Evidence (live journal, k=3/H2, 2026-11-01..2026-12-31, 17 398 rows): the
    round-trip cost in R is `fee% / d_pct` with `d_pct = K × ATR%`, so a tight
    stop explodes it. Bucketing the same rows by ATR% of price:

        USDT  ATR < 0.5%   net −0.47..−1.35 R      ATR ≥ 1.5%   net +0.20 R
        IRT   ATR < 0.5%   net −0.47..−1.35 R      ATR ≥ 1.5%   net +0.09 R

    The floor is a **filter on the admission axis**, not a reweighting: it
    removes the low-volatility candidates whose cost exceeds any gross edge the
    ranking can produce, and leaves the score untouched. It is off by default
    because which ATR% band is tradeable is a trading decision that has to be
    measured per installation, not a bug fix. An unparsable value keeps the
    documented default — a silently different floor would move every queue
    decision without saying so.
    """
    raw = os.getenv("NBX_MIN_ATR_PCT")
    if raw is None or not str(raw).strip():
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(10.0, value))


#: Minimum ATR% of price for a LONG to be admittable anywhere: queue describe,
#: auto_tick, auto_approve. Produced as the `atr-low` reason in
#: signal_cycles.complete so the ledger records why a row never became an order.
#: 0.0 means the filter is off.
MIN_ATR_PCT = _min_atr_pct()


def atr_pct_of(signal: Mapping[str, Any] | None) -> float | None:
    """ATR as a percent of the signal's last close, or None when unusable.

    Fail-closed at the call site: a missing price or ATR is not a pass, it is
    an unknown. ``None`` here means "cannot compute", never "below the floor".
    """
    if not signal:
        return None
    try:
        raw_entry = signal.get("lastClose")
        raw_atr = (signal.get("risk") or {}).get("atr")
        entry = float(raw_entry) if raw_entry is not None else 0.0
        atr = float(raw_atr) if raw_atr is not None else 0.0
    except (TypeError, ValueError, AttributeError):
        return None
    if not (math.isfinite(entry) and entry > 0 and math.isfinite(atr) and atr > 0):
        return None
    return atr / entry * 100.0


def _min_composite() -> float:
    """The queue/auto admission floor, env-overridable, fail-closed to 60.

    60 is the dashboard's emerald threshold and the auto picker's preference
    (nbx-app.js): the server now enforces the line the UI already draws, so a
    LONG the page colors amber or red is never an order candidate. An
    unparsable value keeps the documented default — a silently different floor
    would move every queue decision without saying so.
    """
    raw = os.getenv("NBX_MIN_COMPOSITE")
    if raw is None or not str(raw).strip():
        return 60.0
    try:
        value = float(raw)
    except ValueError:
        return 60.0
    if not math.isfinite(value):
        return 60.0
    return max(0.0, min(100.0, value))


#: Minimum composite for a LONG to be admittable anywhere: queue describe,
#: auto_tick, auto_approve. Produced as the `score-low` reason in
#: signal_cycles.complete so the ledger records why a row never became an order.
MIN_COMPOSITE = _min_composite()


def closed_rows(rows: list[dict], tf: str, *, now: float | None = None) -> list[dict]:
    """Only finished bars may feed a closed-bar signal (never relabel a partial)."""
    stamp = time.time() if now is None else now
    step = TF_SECONDS[tf]
    out = []
    for row in rows:
        opened = float(row["t"])
        if not math.isfinite(opened) or opened < 0:
            raise ValueError("unusable candle clock")
        if opened + step <= stamp:
            out.append(row)
    return sorted(out, key=lambda row: float(row["t"]))


def scan_provenance(scanned_at: Any, max_scan_age: float | None, *, now: float) -> dict:
    """How old the scan behind a queue plan is, and whether that is too old.

    2.5.2 — the candle window (`expires_at`) says the *source bar* is still the
    latest closed one; it says nothing about whether anybody has re-scored it
    since. When the dashboard stops polling (hidden tab, lost network) the scan
    stops too, and a 15m plan could sit approvable for up to thirty minutes on
    a score nobody refreshed. The automatic path already refuses that
    (`_auto_signal_refusal`); the human path showed it as fresh.

    Missing/invalid provenance is stale (fail closed), not "unknown but fine".
    """
    try:
        at = float(scanned_at)
    except (TypeError, ValueError, OverflowError):
        at = float("nan")
    if not math.isfinite(at) or at <= 0 or at > now + 5:
        return {"scanned_at": None, "scan_age_s": None, "max_scan_age_s": max_scan_age, "stale": True,
                "stale_reason": "scan-clock-unavailable"}
    age = max(0.0, now - at)
    stale = max_scan_age is not None and age > max_scan_age
    return {"scanned_at": at, "scan_age_s": round(age, 1), "max_scan_age_s": max_scan_age, "stale": stale,
            "stale_reason": "scan-too-old" if stale else None}


def price_drift(plan_entry: Any, mid: Any, atr: Any, *, pct_limit: float, atr_limit: float) -> dict:
    """How far the market has moved from the price the plan was built on.

    2.5.2 — a fresh scan does not make a plan current: between two scans a thin
    pair can move 3 % and the row still says "enter at 100". Both yardsticks
    are reported, whichever trips first locks (`exceeded`): a flat market makes
    0.5×ATR smaller than 1.5 %, and that is exactly when it must speak. Signed
    `drift_pct` keeps the direction (minus = fell toward the stop); the lock
    uses the absolute value. A missing mid is "unknown", not fine: `exceeded`
    is True with reason `mid-unavailable`.
    """
    try:
        entry = float(plan_entry)
        px = float(mid)
    except (TypeError, ValueError, OverflowError):
        entry, px = float("nan"), float("nan")
    out: dict[str, Any] = {"mid": None, "drift_pct": None, "drift_atr": None,
                           "limit_pct": pct_limit, "limit_atr": atr_limit, "exceeded": True, "reason": "mid-unavailable"}
    if not (math.isfinite(entry) and entry > 0 and math.isfinite(px) and px > 0):
        return out
    pct = (px - entry) / entry * 100.0
    out.update({"mid": px, "drift_pct": round(pct, 3)})
    try:
        a = float(atr)
    except (TypeError, ValueError, OverflowError):
        a = float("nan")
    in_atr = (px - entry) / a if math.isfinite(a) and a > 0 else None
    out["drift_atr"] = round(in_atr, 3) if in_atr is not None else None
    by_pct = abs(pct) > pct_limit
    by_atr = in_atr is not None and abs(in_atr) > atr_limit
    out["exceeded"] = by_pct or by_atr
    out["reason"] = "price-moved-pct" if by_pct else ("price-moved-atr" if by_atr else None)
    return out


def describe(
    symbol: str, tf: str, signal: dict | None, bar: Any, *, now: float | None = None,
    scanned_at: Any = None, max_scan_age: float | None = None,
) -> dict:
    stamp = time.time() if now is None else now
    step = TF_SECONDS.get(tf)
    error = None
    try:
        opened = float(bar)
    except (TypeError, ValueError, OverflowError):
        opened = float("nan")
    if not step:
        error = "queue-timeframe-required"
    elif not signal:
        error = "queue-signal-unavailable"
    elif not math.isfinite(opened) or opened <= 0 or opened > stamp + step:
        error = "queue-signal-clock-invalid"
    elif stamp < opened + step:
        error = "queue-signal-candle-open"
    elif stamp >= opened + 2 * step:
        error = "queue-signal-expired"
    elif signal.get("direction") != "LONG":
        error = "queue-signal-not-LONG"
    if not error and signal:
        score = None
        try:
            usable = all(
                x is not None and math.isfinite(float(x)) and float(x) > 0
                for x in (signal.get("lastClose"), (signal.get("risk") or {}).get("atr"))
            )
            score = signal.get("composite")
            usable = usable and score is not None and math.isfinite(float(score))
        except (TypeError, ValueError, OverflowError):
            usable = False
        if not usable or score is None:
            # `score is None` is unreachable when usable (it implies a finite
            # composite), but stating it keeps the fail-closed path explicit
            # — and lets the type checker see a non-Optional below.
            error = "queue-signal-values-invalid"
        elif float(score) < MIN_COMPOSITE:
            # Admission floor: the UI already colors <60 as not-a-candidate;
            # before this the queue would approve any finite LONG regardless
            # of how weak its composite was.
            error = "queue-signal-score-low"
    if error:
        return {"ok": False, "blocked": True, "error": error}
    if MIN_ATR_PCT > 0.0:
        # Volatility admission floor (see `_min_atr_pct`): a LONG whose stop
        # distance is a fraction of a percent cannot carry its own round-trip
        # cost. The composite says nothing about this — it is a cost-of-entry
        # filter, applied after the score so a high score on a quiet market is
        # still refused, with its own code.
        atr_pct = atr_pct_of(signal)
        if atr_pct is None or atr_pct < MIN_ATR_PCT:
            return {"ok": False, "blocked": True, "error": "queue-signal-atr-low",
                    "atr_pct": None if atr_pct is None else round(atr_pct, 4),
                    "min_atr_pct": MIN_ATR_PCT}
    assert step is not None and signal is not None
    # Changes within the same source candle must invalidate an old preview too.
    material = {
        "symbol": symbol,
        "tf": tf,
        "bar": opened,
        "direction": signal.get("direction"),
        "entry": signal.get("lastClose"),
        "atr": (signal.get("risk") or {}).get("atr"),
        "score": signal.get("composite"),
    }
    digest = hashlib.sha256(
        json.dumps(material, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()
    return {
        "ok": True,
        "symbol": symbol,
        "tf": tf,
        "bar_open": opened,
        "bar_close": opened + step,
        "expires_at": opened + 2 * step,
        "server_now": stamp,
        "signal_key": digest,
        "score": signal.get("composite"),
        **scan_provenance(scanned_at, max_scan_age, now=stamp),
    }


def order_id(context: dict) -> str:
    # Replays (also after a restart) meet the same persisted clientOrderId.
    raw = f"{context['symbol']}:{context['tf']}:{context['bar_open']}"
    return "nobi-q-" + hashlib.sha256(raw.encode()).hexdigest()[:24]
