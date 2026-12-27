"""Paper-only auto-approval of Manual Trading Desk approval-queue rows.

Operators asked for a continuous evaluation loop: a toggle that approves the
signals the desk queue shows, so the outcomes of the *ordered* paper signals
can be scored without a human at each Approve button. This module holds the
persisted switch; the decision loop lives in ``main.auto_approve_tick`` and
deliberately reuses the human Approve path end to end:

* ``_queue_context`` (side/mode/provenance/staleness) — the same code the
  Approve button falls through to;
* ``risk.evaluate`` sizing — the same call the plan route makes;
* ``POST /api/paper/order`` with ``source="QUEUE"`` — the same route the
  Approve button hits, including the drift guard, the execution-plan guards
  and the per-candle ``nobi-q-…`` idempotency key.

This is NOT the mode executor (``exec_mode`` / ``auto_tick``): that path
bypasses the queue and trades whatever its pool holds. Nothing here ever
touches a live path — the repository holds no exchange key and has no
``POST /market/orders`` route; promotion to live is an owner decision with
its own evidence gate, not a flag in this file.

Two switches, both OFF by default: a default ``paper`` override and optional
per-symbol overrides, persisted in the journal KV under ``auto_approve``.
``EXEC_MODE.mode_for(symbol) == "semi"`` is still required, so a symbol flipped
to manual (or left on auto) is excluded automatically.
"""

from __future__ import annotations

import math
from typing import Any

MODES = ("off", "paper")
DEFAULT = "off"

#: 3.3.1 — *floor* of the scan-age ceiling, not the ceiling itself.
#:
#: It is a hard limit only for an installation whose cache is refreshed by an
#: open dashboard (`/api/signals`, `SIGNALS_TTL_S=90`): five minutes there means
#: two missed polls. It is **not** a valid limit for the unattended loop, whose
#: only refresher is the bar-aligned scan loop: with the documented
#: `NBX_SCAN_LOOP_S=300` on a `15m` scan the effective cadence is 900 s, so a
#: 300 s ceiling refused 63 % of every cycle in production (3 996 `scan-too-old`
#: out of 6 344 refusals in 24 h on capoy.ir).
#:
#: `main.scan_age_ceiling()` now derives the effective ceiling from the cadence
#: (`max(start value, one scan period + grace + slack)`); this constant stays as
#: the documented minimum so the two numbers cannot drift apart silently.
MAX_SCAN_AGE_CEILING_S = 300.0


def normalise(mode: str | None) -> str:
    m = (mode or DEFAULT).strip().lower()
    if m not in MODES:
        raise ValueError(f"auto approve mode must be one of {', '.join(MODES)}")
    return m


def _ts(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return x if math.isfinite(x) and x > 0 else None


class AutoApproveStore:
    """Persisted default switch plus per-symbol overrides (KV ``auto_approve``)."""

    def __init__(self) -> None:
        self.load(None)

    def load(self, payload: dict | None) -> None:
        payload = payload or {}
        try:
            self.default = normalise(payload.get("default"))
        except ValueError:
            self.default = DEFAULT
        self.symbols: dict[str, str] = {}
        for k, v in (payload.get("symbols") or {}).items():
            sym = str(k).strip().upper()
            if not sym:
                continue
            try:
                m = normalise(v)
            except ValueError:
                continue
            self.symbols[sym] = m
        self.enabled_at = _ts(payload.get("enabled_at"))
        self.disabled_at = _ts(payload.get("disabled_at"))

    def snapshot(self) -> dict:
        return {
            "default": self.default,
            "symbols": dict(self.symbols),
            "enabled_at": self.enabled_at,
            "disabled_at": self.disabled_at,
        }

    def to_json(self) -> dict:
        return self.snapshot()

    def mode_for(self, symbol: str) -> str:
        return self.symbols.get(symbol.strip().upper(), self.default)

    def armed(self) -> bool:
        return self.default == "paper" or any(m == "paper" for m in self.symbols.values())

    def set_default(self, mode: str, *, now: float) -> str:
        m = normalise(mode)
        self.default = m
        if m == "paper":
            self.enabled_at = now
        else:
            self.disabled_at = now
        return m

    def set_symbol(self, symbol: str, mode: str | None, *, now: float) -> str | None:
        sym = symbol.strip().upper()
        if not sym:
            raise ValueError("symbol required")
        if mode is None:
            self.symbols.pop(sym, None)
            return None
        m = normalise(mode)
        self.symbols[sym] = m
        if m == "paper":
            self.enabled_at = now
        else:
            self.disabled_at = now
        return m


STORE = AutoApproveStore()
