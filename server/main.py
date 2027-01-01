"""
FastAPI main app — Phase 1: real backend for the dashboard.

What it serves:
  GET  /api/health          — backend & Nobitex reachability check
  GET  /api/universe        — ranked tradable symbols from /market/stats
  GET  /api/signals?tf=15m  — full scan + Python-computed TA scores
  GET  /api/candles/{sym}   — candles for one symbol

Run:
    cd server
    python -m venv .venv && source .venv/bin/activate
    pip install -r requirements.txt
    uvicorn main:app --port 8000 --reload
"""

from __future__ import annotations

# (notify.TOKEN, security.API_TOKEN, ws_execution.WS_URL are all
# read at import time, so a later load would be a silent no-op)
import asyncio
import base64
import contextlib
import json
import logging
import math
import os
import shutil
import sqlite3
import time
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.gzip import GZipMiddleware

import _env  # noqa: F401 — must precede every module that reads os.environ
import adaptive
import archive_watch
import auth
import auth_api
import backup_state
import build_info
import coin_metadata
import devsuite
import diagnostics
import errorlog
import freshness
import gate_ledger
import gates
import identity
import install_api
import install_wizard
import journal as signal_journal
import live_api
import nobitex_metadata
import notify
import operations_api
import paper_trading
import price_alerts
import queue_policy
import reference_feed
import regime
import setup_api
import shadow_arms
import signal_cycles
import signal_drift
import signal_evidence_view
import signal_intelligence
from adaptive import AdaptiveError as AdaptiveRefusal
from auto_approve import STORE as AUTO_APPROVE
from backtest import SLIP_BPS, grid_search, run_and_save
from benchmark import MIN_OBS as BENCH_MIN_OBS
from benchmark import PERIODS_PER_YEAR
from benchmark import relative as relative_to
from benchmark import summarise as summarise_relative
from exec_mode import EXEC_MODE, InvalidMode
from fa_engine import FA_ENGINE, FAResult
from fees import DEFAULT_EQUITY_USD
from market_overview import overview as market_overview
from money import Rate, toman, usd
from nobitex_client import ClientError, NobitexClient, UpstreamUnavailable
from paper_trading import FEE_PCT as PAPER_FEE_PCT
from paper_trading import get_broker
from portfolio import (
    Candidate,
    Limits,
    aligned_closes,
    log_returns,
    pairwise_corr_matrix,
    symbol_returns,
)
from portfolio import allocate as allocate_portfolio
from risk_engine import (
    DEFAULT_RISK_K,
    DEFAULT_RR_LEVELS,
    MIN_RR,
    RISK_POLICY_VERSION,
    RiskConfig,
    RiskEngine,
    parse_risk_k,
    parse_rr_levels,
    preflight,
)
from security import (
    API_TOKEN,
    READ_RATE_LIMIT,
    auth_mode,
    client_host,
    cors_origins,
    read_rate_ok,
    require_client,
    startup_problem,
    trusted_proxies,
)
from ta_engine import RISK_K, candles_to_df, ta_score, ta_score_series
from units import apply_options, market_symbol, min_notional_usd
from upstream_logging import CANDLE_WARNINGS
from ws_execution import STREAM_EXECUTOR, streams_start

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("nbx-app")

TICK_S = float(os.getenv("NBX_TICK_S", "8"))
_ticks = [0]  # scheduler heartbeat, also used by /api/ws/status


async def tick_once(broker=None) -> list:
    """Evaluate every open position once. Returns the ones that closed.

    `broker` defaults to the live paper account. Kept separate from the timer
    so it can be tested deterministically.
    """
    broker = broker if broker is not None else paper_trading.PAPER_BROKER
    if broker is None:
        return []
    open_positions = [p for p in broker.positions.values() if p.state != "CLOSED"]
    if not open_positions:
        return []
    await streams_start(broker, client)
    before = {p.id for p in open_positions}
    await broker.evaluate_positions()
    closed = [p for p in broker.positions.values() if p.state == "CLOSED" and p.id in before]
    if closed:
        log.info(
            "tick closed %d position(s): %s",
            len(closed),
            ", ".join(f"{p.symbol}({p.close_reason})" for p in closed),
        )
    return closed


async def journal_scan(tf: str = "15m", *, scan_cycle_id: str | None = None) -> int:
    """Record one journalled row per symbol for the last closed bar.

    Runs after every live rescan. The timestamp is the bar's **close**, so a
    rescan every 90 s cannot create duplicate rows for the same bar.
    """
    snaps = _cached["signals_by_tf"].get(tf) or _cached["signals"] or {}
    if not snaps:
        return 0
    ranked = sorted(snaps.values(), key=lambda r: r.get("composite") or 0, reverse=True)
    rows = []
    for rank, snap in enumerate(ranked, start=1):
        if snap.get("direction") not in ("LONG", "EXIT", "NEUTRAL"):
            continue
        # Persist the close of the SAME bar that was scored. Fetching another
        # series here could attach an older score to a newer/forming candle.
        bar = (_cached.get("signals_bars", {}).get(tf) or {}).get(snap["symbol"])
        if bar is None:
            continue
        ts = int(bar) + signal_journal.TF_SECONDS[tf]
        if ts > time.time():
            continue
        enriched = {**snap, "tf": tf, "config_hash": signal_journal.CONFIG_HASH}
        row = signal_journal.make_row(
            enriched, ts, rank=rank, origin="live", source=snap.get("data_source")
        )
        if row is not None:
            rows.append(row)
    if not rows:
        return 0
    conn = signal_journal.connect()
    try:
        return signal_journal.insert_rows(
            conn,
            rows,
            scan_cycle_id=scan_cycle_id,
            engine_version=signal_cycles.ENGINE_VERSION if scan_cycle_id else None,
        )
    finally:
        conn.close()


def journal_void(active: list[str] | None = None, *, authoritative: bool = False) -> int:
    """Only an explicitly authoritative complete market list may retire evidence.

    The cached scan universe is a top-60 ranking, NOT a delisting feed. Absence
    there cannot justify an irreversible VOID. Automatic retirement is suspended
    until a complete authoritative lifecycle feed/grace policy is available.
    Historical VOID records are deliberately not rewritten here.
    """
    if not authoritative or not active:
        return 0
    conn = signal_journal.connect()
    try:
        return signal_journal.mark_void(conn, active)
    finally:
        conn.close()


def audit(
    action: str,
    *,
    actor: str = "api",
    result: str = "ok",
    detail=None,
    request: Request | None = None,
) -> int | None:
    """Record a control action. An audit failure must never break the action."""
    try:
        client_ip = None
        if request is not None:
            client_ip = request.client.host if request.client else None
        conn = signal_journal.connect()
        try:
            return signal_journal.audit_record(
                conn, action, actor=actor, result=result, detail=detail, client=client_ip
            )
        finally:
            conn.close()
    except Exception as e:
        log.warning("audit write failed for %s: %s", action, e)
        return None


async def journal_resolve(tf: str | None = None,
                         symbols: list[str] | None = None) -> int:
    """Fill in every horizon whose future bars now exist, for every timeframe.

    Two defects lived in the old signature `tf: str = "15m"`, and the box journal
    shows both (2026-12-28): 15m held 13,633 resolved rows while 1h/4h/D held 273
    rows and **zero** resolved, because the scheduled call below only ever asked
    for 15m; and rows the venue can no longer serve were retried forever instead of
    being frozen. Both are fixed here rather than in the caller: whoever calls this
    should not have to know which timeframes the journal happens to contain.

    Returns the number of outcomes written (the log line and `_ticks` accounting
    both treat 0 as "nothing new", which is the common case).
    """
    conn = signal_journal.connect()
    filled = 0
    orphaned = 0
    try:
        frames = [tf] if tf else signal_journal.unresolved_timeframes(conn)
        syms = symbols or [r["symbol"] for r in _cached["universe"][:SCAN_TOP]]
        for frame in frames:
            for sym in syms:
                # 2.5.2 — the scan never scores these (no public candles), so the
                # journal has nothing to resolve for them; asking cost one refused
                # request per cycle and an `info` line nobody needed.
                if sym in NOT_A_TA_SYMBOL:
                    continue
                try:
                    rows, _src = await client.get_candles_ex(sym, frame, 1200)
                except UpstreamUnavailable as e:
                    # A pair the exchange refuses to publish history for is a fact
                    # about that pair, not a warning to act on: the client has
                    # already remembered it. Reserving `warning` for the cases a
                    # reader should do something about is what keeps the errors tab
                    # worth opening.
                    if (getattr(e, "meta", None) or {}).get("refused"):
                        log.info("resolve %s/%s skipped: %s", sym, frame, e)
                    else:
                        log.warning("resolve %s/%s skipped: %s", sym, frame, e)
                    continue
                if not rows:
                    continue
                df = candles_to_df(rows)
                filled += signal_journal.resolve_symbol(conn, sym, frame, df)
                # Everything older than the first bar this symbol still serves is
                # unreachable from now on; freezing it keeps `pending` meaning
                # "still being worked on" instead of growing by the day.
                oldest = int(signal_journal.epoch_seconds(df["t"])[0])
                orphaned += signal_journal.mark_orphaned(conn, frame, oldest, symbol=sym)
    finally:
        conn.close()
    if orphaned:
        log.warning("journal: %d prediction(s) marked %s (older than the venue's "
                    "candle window)", orphaned, signal_journal.ORPHAN_REASON)
    return filled


async def _position_tick_loop() -> None:
    """Evaluate open paper positions on a timer.

    Before this loop, stop-losses only fired when a browser happened to call
    ``/api/paper/positions``. A position could sit past its stop for hours.
    """
    while True:
        try:
            await tick_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # the scheduler must survive
            log.warning("position tick failed: %s", e)
        _ticks[0] += 1
        if _ticks[0] % max(1, int(300 / max(TICK_S, 1))) == 0:
            try:
                filled = await signal_journal.retry_locked(journal_resolve, what="journal resolve")
                if filled:
                    log.info("journal: %d outcome(s) resolved", filled)
                voided = journal_void()
                if voided:
                    log.warning("journal: %d prediction(s) VOID (symbol left universe)", voided)
            except Exception as e:
                log.warning("journal resolve failed: %s", e)
        await asyncio.sleep(TICK_S)


#: Conditional market alerts (ADR-0049). The extra REST read exists only while
#: an operator has an enabled rule; it never touches the Paper/Live executors.
ALERT_TICK_S = max(15.0, float(os.getenv("NBX_ALERT_TICK_S", "30")))
ALERT_MAX_AGE_S = max(
    ALERT_TICK_S * 2, float(os.getenv("NBX_ALERT_MAX_AGE_S", "90"))
)


def _evaluate_alert_batch(observations: dict[str, dict[str, Any]], now: int
                          ) -> list[dict[str, Any]]:
    conn = price_alerts.connect()
    try:
        return price_alerts.evaluate(
            conn, observations, now=now, max_age_s=ALERT_MAX_AGE_S,
        )
    finally:
        conn.close()


def _record_alert_delivery(event_id: int, result: dict[str, Any]) -> None:
    conn = price_alerts.connect()
    try:
        price_alerts.record_delivery(conn, event_id, result)
    finally:
        conn.close()


async def evaluate_price_alerts(*, now: int | None = None) -> dict[str, Any]:
    """Evaluate the current cache and record delivery facts for new events.

    Kept separate from the timer so tests can provide deterministic timestamps
    without running a scheduler or making a network request.
    """
    stamp = int(time.time() if now is None else now)
    rows = _cached.get("alert_universe") or _cached.get("universe") or []
    observations = price_alerts.observations_from_universe(
        rows, float(_cached.get("universe_ts") or 0), _cached.get("premium_pct"),
    )
    events = await asyncio.to_thread(_evaluate_alert_batch, observations, stamp)
    deliveries: list[dict[str, Any]] = []
    for event in events:
        try:
            delivery = await notify.send(price_alerts.alert_text(event))
        except Exception as exc:  # notify.send itself is also fail-safe
            log.warning("price alert sender escaped its guard: %s", type(exc).__name__)
            delivery = {"sent": False, "transport": "unknown", "reason": "sender-error"}
        await asyncio.to_thread(_record_alert_delivery, int(event["id"]), delivery)
        sent = delivery.get("sent") is True
        reason = str(delivery.get("reason") or ("sent" if sent else "unknown"))[:80]
        if not sent:
            # The event row already holds this fact; the errors tab is where an
            # operator looks without opening the bell. Reason only, never the
            # transport's response body.
            errorlog.capture(
                level="warning", source="task.price-alerts",
                message=f"alert delivery not confirmed ({reason}) for event {int(event['id'])}",
            )
        deliveries.append({"event_id": int(event["id"]), "sent": sent, "reason": reason})
    return {
        "observations": len(observations),
        "triggered": len(events),
        "deliveries": deliveries,
    }


def _price_alert_health(**update: Any) -> None:
    """Keep the scheduler's state readable from `/api/health` (ADR-0024).

    Like `scan_loop`, this is how a five-day soak notices a dead or failing
    alert tick without anyone opening the bell. Durable counts come from
    SQLite; the per-tick facts are process-local and reset on restart.
    """
    prev = _cached.get("price_alerts") or {}
    _cached["price_alerts"] = {
        "interval_s": ALERT_TICK_S,
        "max_age_s": ALERT_MAX_AGE_S,
        "runs": int(prev.get("runs") or 0),
        "last_at": prev.get("last_at"),
        "last_ok": prev.get("last_ok"),
        "last_error": prev.get("last_error"),
        "last_triggered": prev.get("last_triggered"),
        "enabled_rules": prev.get("enabled_rules"),
        "deliveries": prev.get("deliveries"),
        "oldest_pending_at": prev.get("oldest_pending_at"),
        **update,
    }


async def _price_alert_loop() -> None:
    _price_alert_health()
    while True:
        started = time.time()
        try:
            summary = await asyncio.to_thread(price_alerts.health_summary)
            triggered = 0
            if summary["enabled_rules"]:
                # Reuse the canonical loader and lock. No alert-only exchange
                # client, credential, order route, or parallel market cache.
                await load_universe()
                result = await evaluate_price_alerts()
                triggered = int(result["triggered"])
                if triggered:
                    log.info("price alerts: %d new trigger(s)", triggered)
                    summary = await asyncio.to_thread(price_alerts.health_summary)
            _price_alert_health(
                **summary, runs=int((_cached.get("price_alerts") or {}).get("runs") or 0) + 1,
                last_at=started, last_ok=True, last_error=None, last_triggered=triggered,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # one bad tick must not kill the supervisor
            # Only the exception type is kept: upstream messages can carry URLs
            # with credentials, and the errors tab is readable by every role.
            log.warning("price alert tick failed: %s", type(exc).__name__,
                        extra={"nbx_captured": True})
            errorlog.capture(
                level="warning", source="task.price-alerts",
                message=f"price alert tick failed: {type(exc).__name__}",
            )
            _price_alert_health(
                runs=int((_cached.get("price_alerts") or {}).get("runs") or 0) + 1,
                last_at=started, last_ok=False, last_error=type(exc).__name__,
            )
        await asyncio.sleep(ALERT_TICK_S)


#: Scheduled export + digest (ADR-0012 §2.6). Off by default: writing files
#: and sending messages are side effects an operator should opt into.
DIGEST_HOURS = float(os.getenv("NBX_DIGEST_HOURS", "0"))
EXPORT_DIR = Path(os.getenv("NBX_EXPORT_DIR", str(Path(__file__).resolve().parent / "exports")))
_last_digest = [0.0]


def write_digest_files(*, days: int = 1) -> dict:
    """Write one CSV+JSON pair for the window and return the digest summary."""
    conn = signal_journal.connect()
    try:
        since = int(time.time()) - days * 86400
        rows = signal_journal.export_rows(conn, since=since)
        info = signal_journal.digest(conn, days=days)
    finally:
        conn.close()
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%MZ")
    csv_path = EXPORT_DIR / f"journal-{stamp}.csv"
    csv_path.write_text(signal_journal.export_csv(rows), encoding="utf-8")
    info["rows"] = len(rows)
    info["path"] = str(csv_path)
    return info


async def _digest_loop() -> None:
    """Run the scheduled export at most once per `NBX_DIGEST_HOURS`."""
    if DIGEST_HOURS <= 0:
        log.info("digest: disabled (set NBX_DIGEST_HOURS to enable)")
        return
    interval = DIGEST_HOURS * 3600
    while True:
        try:
            if time.time() - _last_digest[0] >= interval:
                info = await asyncio.to_thread(write_digest_files, days=1)
                _last_digest[0] = time.time()
                log.info("digest: wrote %s (%d rows)", info["path"], info["rows"])
                audit("journal.digest", detail={"rows": info["rows"], "path": info["path"]})
                await notify.send(signal_journal.digest_text(info))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # the scheduler must survive
            log.warning("digest failed: %s", e)
            _last_digest[0] = time.time()  # back off a full interval
        await asyncio.sleep(min(300, max(30, interval / 10)))


async def _drift_schedule_loop() -> None:
    while True:
        try:
            result = await signal_journal.retry_locked(
                lambda: asyncio.to_thread(signal_drift.run_due),
                what="signal drift scheduler")
            if result:
                log.info("signal drift scheduler completed run %s", result.get("run", {}).get("id"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("signal drift scheduler failed: %s", exc)
        await asyncio.sleep(60)


#: How long shutdown waits for background loops to acknowledge cancellation.
#: They poll on 1-30 s timeouts, so this is generous for a clean stop and short
#: enough that a wedged loop cannot hold a restart hostage.
SHUTDOWN_GRACE_S = 10.0


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Any ERROR/FATAL record from any logger now also lands in the error log,
    # which is what the dashboard's Diagnostics page reads.
    errorlog.install()
    setup_api.ensure_setup_token()
    # Fail closed and loudly. A process that starts with a configuration its
    # guard rails cannot describe is worse than one that refuses to start.
    problem = startup_problem()
    if problem:
        raise RuntimeError(problem)
    await client.connect()
    log.info(
        "security: auth mode=%s, cors=%s, trusted proxies=%s",
        auth_mode(),
        _CORS_ORIGINS or "same-origin",
        ", ".join(str(n) for n in trusted_proxies()) or "none",
    )

    # A background task that dies silently is invisible: the dashboard simply
    # stops updating and nobody knows why. Wrap each one so the death is logged
    # and the other loops keep running.
    def _supervise(name, coro):
        async def runner():
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("background task %s crashed", name)
                errorlog.capture(
                    source=f"task.{name}", exc=exc, message=f"background task '{name}' crashed"
                )

        # Named, because shutdown has to be able to say *which* loop refused to stop.
        return asyncio.create_task(runner(), name=f"nobi:{name}")

    # Market-wide socket channels are worth having even with no position open:
    # `public:market-stats-all` keeps the board and the closed-market gate
    # current. Live callbacks are registered here, before the socket starts.
    STREAM_EXECUTOR.on_market.append(_apply_stream_stat)
    STREAM_EXECUTOR.want_stats = True
    STREAM_EXECUTOR.ensure_ws()
    # Positions are marked from a fresh socket book when there is one; the REST
    # poll stays as the fallback. Without this, every open position asked the
    # exchange for a book on every tick while the socket had just delivered it.
    paper_trading.hot_mid_hook = lambda sym: _hot_mid(sym)

    options_task = _supervise("options", _options_loop())
    fng_task = _supervise("fear-greed", FA_ENGINE.fng_refresh_loop())
    tasks = [
        _supervise("coin-metadata", coin_metadata.CACHE.run()),
        fng_task,
        _supervise("universe", load_universe()),
        _supervise("rescan", rescan("15m")),
        # ADR-0024: off unless NBX_SCAN_LOOP_S says otherwise, and it never
        # changes a score — it only makes `days` in the shadow ledger fill
        # without somebody leaving a browser tab open.
        _supervise("scan-loop", _scan_loop()),
        _supervise("position-tick", _position_tick_loop()),
        _supervise("price-alerts", _price_alert_loop()),
        _supervise("digest", _digest_loop()),
        _supervise("signal-drift", _drift_schedule_loop()),
        # The exchange publishes its own minimums and tick sizes at /v2/options;
        # reading them once beats shipping a copy that can silently go stale.
        options_task,
        # `auto` mode is a server-side executor, not a chip in the page: the
        # loop reads the same mode the UI writes and places paper orders
        # through the same ten gates as an approved queue row.
        _supervise("auto-exec", _auto_loop()),
        _supervise("auto-approve", _auto_approve_loop()),
        # `public:market-stats-all` keeps the board and the closed-market gate
        # current, and it is worth having with no position open. The socket used
        # to be started only from `tick_once`, which returns early when nothing
        # is open — so the channel that exists for an empty account was never
        # subscribed.
        _supervise("market-stream", streams_start(get_broker(EQUITY, client, risk), client)),
    ]
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        # Await **every** task, not just the three whose clients are closed next.
        # A cancelled task that nobody awaits keeps running until the event loop
        # gives it a turn — after `client.aclose()` (so it logs through a closed
        # client: "code=CLOSED GET /market/stats") and, in a test client whose
        # loop is torn down immediately, after the loop is gone ("RuntimeError:
        # Event loop is closed" at teardown, which is how this was found).
        #
        # Bounded: a loop that swallows CancelledError must delay shutdown by
        # seconds and be named in the log, never hang the service.
        _, stubborn = await asyncio.wait(tasks, timeout=SHUTDOWN_GRACE_S)
        if stubborn:
            log.warning(
                "shutdown: %d background task(s) ignored cancellation: %s",
                len(stubborn), ", ".join(sorted(str(task.get_name()) for task in stubborn)),
            )
        await FA_ENGINE.close()
        await STREAM_EXECUTOR.close()
        await client.aclose()


app = FastAPI(
    title="nobiTrader",
    version="3.3.6",
    lifespan=lifespan,
)

# Same-origin by default: the dashboard is served by this very app, so it needs
# no CORS at all. Add explicit origins only for a separate front-end.
_CORS_ORIGINS = cors_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    # Sessions travel in a cookie. A cross-origin front-end (an explicit
    # NBX_CORS_ORIGINS list, never "*") therefore needs credentials allowed,
    # and it needs the CSRF header to survive the preflight.
    allow_credentials=bool(_CORS_ORIGINS),
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["content-type", "x-api-token", "x-csrf-token", "authorization"],
)

# The dashboard is one ~660 KB HTML file plus a ~113 KB script, both served
# whole; JSON answers are wide (universe, signals, reports). Gzip cuts the
# first load to a fraction of that on any connection. Responses under 1 KB
# are left alone — compressing them costs more than it saves. WebSockets and
# SSE pass through untouched (this middleware only rewrites HTTP responses
# that carry a body).
app.add_middleware(GZipMiddleware, minimum_size=1024)

app.include_router(auth_api.router)
app.include_router(setup_api.router)
app.include_router(install_wizard.router)
app.include_router(install_api.router)
app.include_router(operations_api.router)
app.include_router(live_api.router)

#: Reachable without a session. `/api/health` stays open because uptime
#: monitors cannot log in, and it is the endpoint a deployment is checked with.
#: Everything under `/api/auth/` handles its own permissions (login must be
#: open; the owner area checks the role itself). Static files stay open because
#: the login screen is part of them.
_PUBLIC_PATHS = {"/api/health"}
_PUBLIC_PREFIXES = ("/api/auth/", "/api/setup/")


@app.middleware("http")
async def require_login_for_api(request: Request, call_next):
    """Close every API route once accounts exist.

    `require_client` only guards mutations. Adding accounts and leaving the
    reads open would produce the oddest possible deployment: a login screen in
    front of a dashboard whose positions anyone can fetch with curl. So the gate
    is the middleware, and it is keyed on "has anybody claimed this install?"
    rather than on an address — a laptop with no accounts keeps working exactly
    as before, which is also what keeps the existing tests honest.
    """
    path = request.url.path
    if not (path.startswith("/api/") or path in ("/openapi.json", "/docs", "/redoc")):
        return await call_next(request)
    if path in _PUBLIC_PATHS or path.startswith(_PUBLIC_PREFIXES):
        return await call_next(request)
    if not auth.any_users():
        return await call_next(request)

    session = identity.session_of(request)
    if session is not None:
        request.state.user = session.user
        request.state.auth_method = "session"
        return await call_next(request)
    if security_token_ok(request):
        request.state.auth_method = "token"
        return await call_next(request)
    return JSONResponse(
        {"detail": "برای دیدن این بخش باید وارد شوید", "auth": "login"},
        status_code=401,
        headers={"WWW-Authenticate": "Cookie"},
    )


def security_token_ok(request: Request) -> bool:
    """Read the shared secret lazily so tests can set it after import."""
    from security import token_valid

    return token_valid(request)


@app.middleware("http")
async def budget_api_reads(request: Request, call_next):
    """Give the expensive read-only routes a budget too.

    ``require_client`` only counts mutations. ``/api/signals``,
    ``/api/risk/whatif``, ``/api/portfolio/allocate``, ``/api/benchmark/relative``
    and ``/api/backtest/quick`` do real work (and sometimes upstream calls)
    while changing no state, so they were free to hammer. Loopback is exempt —
    a laptop and ``TestClient`` must not throttle themselves — and
    ``/api/health`` stays free for uptime monitors.
    """
    path = request.url.path
    if not path.startswith("/api/") or path == "/api/health":
        return await call_next(request)
    if not read_rate_ok(client_host(request)):
        return JSONResponse(
            {"detail": f"read rate limit: {READ_RATE_LIMIT} requests/minute"},
            status_code=429,
            headers={"Retry-After": "60"},
        )
    return await call_next(request)


@app.middleware("http")
async def no_cache_queue_clocks(request: Request, call_next):
    response = await call_next(request)
    if request.url.path in {"/api/health", "/api/risk/plan"}:
        response.headers["Cache-Control"] = "private, no-store, max-age=0"
    return response


@app.middleware("http")
async def response_hardening(request: Request, call_next):
    """Apply browser security headers on every response, not only nginx locations.

    The app also runs without nginx (local development and tests), so
    frame/MIME/referrer protection cannot depend on proxy ``add_header``
    inheritance. HSTS is emitted only when the client transport is HTTPS.
    Authenticated/API JSON is private and uncacheable by default.
    """
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    if identity.transport_is_https(request):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    path = request.url.path
    if path.startswith("/api/") or path in {"/openapi.json", "/docs", "/redoc"}:
        cache = response.headers.get("Cache-Control", "")
        if "no-store" not in cache.lower():
            response.headers["Cache-Control"] = "private, no-store, max-age=0"
    return response


TIMEFRAMES = ["15m", "1h", "4h", "D"]
client = NobitexClient()
EQUITY = float(
    os.getenv("NBX_EQUITY_USD", str(DEFAULT_EQUITY_USD))
)  # 1.0.5: one default, from fees.py


def risk_config_from_env() -> RiskConfig:
    """The live risk policy, including the take-profit ladder.

    `NBX_RR_LEVELS` exists so the operator can hand the backtest's winning ladder
    to the live plan on purpose. It is not automatic: the backtester searches
    `tp1_r/tp2_r` and the live engine applies one policy until someone chooses
    another (ADR-0008 §6). A value that cannot be understood keeps the default and
    says so in the log — quietly running a different ladder is worse than running
    the documented one.
    """
    try:
        levels = parse_rr_levels(os.getenv("NBX_RR_LEVELS"))
    except ValueError as exc:
        log.warning("%s — keeping the default take-profit ladder %s", exc, DEFAULT_RR_LEVELS)
        levels = DEFAULT_RR_LEVELS
    try:
        risk_k = parse_risk_k(os.getenv("NBX_RISK_K"))
    except ValueError as exc:
        log.warning("%s — keeping the default stop multiplier %s", exc, DEFAULT_RISK_K)
        risk_k = DEFAULT_RISK_K
    # Kill-switch thresholds. They used to be literals inside RiskEngine,
    # unreachable from config; now each is one RiskConfig field read here.
    # Defaults come from the dataclass so the documented numbers live once.
    defaults = RiskConfig(equity=EQUITY)

    def _threshold(name: str, default: float) -> float:
        raw = os.getenv(name)
        if raw is None or not str(raw).strip():
            return default
        try:
            value = float(raw)
        except ValueError:
            log.warning("%s must be a number, got %r — keeping %s", name, raw, default)
            return default
        if not math.isfinite(value) or value <= 0:
            log.warning("%s must be finite and > 0, got %r — keeping %s", name, raw, default)
            return default
        return value

    daily = _threshold("NBX_DAILY_LOSS_PCT", defaults.daily_loss_pct)
    weekly = _threshold("NBX_WEEKLY_LOSS_PCT", defaults.weekly_loss_pct)
    stops = round(_threshold("NBX_CONSECUTIVE_SL", float(defaults.consecutive_sl)))
    return RiskConfig(equity=EQUITY, rr_levels=levels, risk_k_multiplier=risk_k,
                      daily_loss_pct=daily, weekly_loss_pct=weekly,
                      consecutive_sl=stops)


risk = RiskEngine(risk_config_from_env())

# Freshness budgets (seconds). The dashboard polls every 2 minutes; keeping the
# server cache a little shorter than that is enough to keep it honest without
# hammering Nobitex.
SIGNALS_TTL_S = int(os.getenv("NBX_SIGNALS_TTL_S", "90"))
UNIVERSE_TTL_S = int(os.getenv("NBX_UNIVERSE_TTL_S", "120"))
#: ADR-0023 S1 — how many order books one scan may fetch. Before this, a book was
#: only read when somebody opened `/api/orderbook/{symbol}`, so on a normal scan
#: most rows were `no-book` and the spread/depth gates never had evidence. The
#: ceiling is a rate budget from ADR-0003, not a preference: `gate_prefetch_n()`
#: **raises** above it rather than shrinking N silently.
GATE_PREFETCH_MAX = 20
GATE_PREFETCH_DEFAULT = 10
#: A book younger than this is reused instead of re-fetched: the scan runs every
#: 90 s and the same ten books would otherwise be requested every time.
BOOK_PREFETCH_TTL_S = float(os.getenv("NBX_BOOK_TTL_S", "120"))
#: Total wall-clock budget for one prefetch pass. Whatever has not arrived by
#: then is counted as failed, not silently dropped.
GATE_PREFETCH_BUDGET_S = float(os.getenv("NBX_BOOK_BUDGET_S", "8"))
#: How old a book may be and still count as evidence for a gate. This is not the
#: prefetch TTL: that one decides when to *fetch again*, this one decides whether
#: an old book may still judge a bar. A book from four hours ago is not evidence
#: about the bar that just closed, and a symbol that drops out of the top N keeps
#: its last book in the cache — so without this line the ledger would keep writing
#: "ok" verdicts from stale prices on every bar. Under-counting is the honest
#: failure direction; the card names the skipped books instead of hiding them.
BOOK_GATE_TTL_S = float(os.getenv("NBX_BOOK_GATE_TTL_S", "300"))
#: Books older than this are dropped from the cache at the end of a prefetch pass,
#: so a symbol that leaves the top N does not sit in memory all day.
BOOK_EVICT_TTL_S = float(os.getenv("NBX_BOOK_KEEP_S", "3600"))
#: ADR-0025 — a per-coin Toman premium above this is a data problem (a stale quote
#: on one leg, or a pair that is not what its name says), not a premium. Same
#: ceiling `_premium_pct` already uses, and for the same reason.
PAIR_PREMIUM_LIMIT_PCT = float(os.getenv("NBX_PAIR_PREMIUM_LIMIT_PCT", "5"))
#: ADR-0024 — how often the server scans *by itself*, in seconds. Default 0 = it
#: does not: before 1.1.1 the only trigger after startup was `GET /api/signals`,
#: which only an open dashboard tab calls, so the shadow ledger's `days` count
#: depended on somebody leaving a browser open. Turning this on is an operational
#: decision (it spends the ADR-0003 rate budget), which is why the default is off.
#: The floor is not a preference: a value below it is *refused* rather than
#: quietly rounded up, the same rule ADR-0023 set for the prefetch count.
SCAN_LOOP_MIN_S = 60
#: How many of the cached universe (top 60 by 24h USD turnover) each scan
#: cycle scores. Fixed at 40 since ADR-0007; *membership* is not fixed —
#: the ranking is recomputed every cycle, so a symbol near the cut-off drops
#: in and out. `docs/analysis/universe-churn-2026-11-07.md` measures that:
#: only 17 symbols sat in ≥90 % of cycles over 12 days. Whether to freeze
#: membership is part of the 24 Nov decision; the number itself is not.
SCAN_TOP = 40
UPSTREAM_TTL_S = int(os.getenv("NBX_UPSTREAM_TTL_S", "20"))

#: Read by `paper_trading.market_closed_hook`; kept as its own object so the
#: hook stays valid across the `_cached` resets below.
_CACHE_CLOSED: set = set()


def _hot_mid(symbol: str) -> float | None:
    """The socket's mid for `symbol`, or None when it is not live/fresh."""
    if STREAM_EXECUTOR.transport != "ws":
        return None
    book = STREAM_EXECUTOR.books.get(symbol.upper())
    if book is None or not book.fresh:
        return None
    return book.mid or None


def _apply_stream_stat(symbol: str, st) -> None:
    """Fold one `public:market-stats-all` row into the cached board.

    Two effects, both real: the price on the board/ticket follows the socket
    instead of waiting for the next REST poll, and the `market-closed` gate sees
    a market that closed *between* polls. A paper fill in a market that has just
    closed is a fill that could not have happened.
    """
    try:
        # The full stats list feeds price alerts; the public top-60 list shares
        # these row objects, so one update keeps both views consistent.
        rows = _cached.get("alert_universe") or _cached.get("universe") or []
        for r in rows:
            if r.get("symbol") != symbol:
                continue
            if st.latest > 0:
                r["last"] = st.latest
            r["change24"] = st.day_change
            r["closed"] = bool(st.closed)
            # Provenance travels with the row: the page can say where the price
            # came from instead of implying the REST snapshot is still current.
            r["live"] = "ws"
            r["live_at"] = st.updated
            if symbol == "USDTIRT":
                _cached["premium"] = st.latest
                _cached["premium_pct"] = _premium_pct(rows)
        if st.closed:
            _CACHE_CLOSED.add(symbol)
        else:
            _CACHE_CLOSED.discard(symbol)
        _cached["closed_markets"] = sorted(_CACHE_CLOSED)
    except Exception as e:  # a stats frame must never break the app
        log.debug("stream stats apply failed for %s: %s", symbol, e)


_cached: dict = {
    "universe": [],
    # Full /market/stats rows for enabled price-alert rules. Public ranking is
    # still capped at 60; alert symbols must not disappear below that cutoff.
    "alert_universe": [],
    "universe_ts": 0.0,
    "closed_markets": [],
    "signals": {},
    "signals_by_tf": {},
    "signals_ts": {},
    #: Newest candle open (epoch seconds) **per symbol and timeframe**, as seen by
    #: the scan that produced `signals_by_tf`. The scan throws away 260 rows per
    #: symbol, so these stamps are the only thing left that can answer "how old are
    #: these numbers". Per symbol, not one number for the whole scan: a single dead
    #: symbol behind twenty-three healthy ones is exactly the case a single
    #: `max()` would hide (1.0.23).
    "signals_bars": {},
    "refreshing": {},
    "premium": None,
    "premium_pct": None,
    "last_scan": None,
    #: Last book each symbol was *seen* with, keyed by symbol: `{spread_bps,
    #: depth_usd, mid, at}`. Filled by `/api/orderbook/{symbol}` only — ADR-0022's
    #: shadow layer must not turn the ranking route into a poller.
    "books": {},
    "universe_error": None,
    "scan_skipped": [],
}
_upstream: dict = {"ts": 0.0, "ok": None, "latency_ms": None, "error": None, "probing": False}


def norm(s: str) -> str:
    return (s or "").strip().upper()


#: Weights of the three-layer composite. `/api/settings` reports these, so the
#: page and the engine cannot disagree.
TA_W, FA_W, LIQ_W = 0.55, 0.25, 0.20

#: Ceilings applied when the fundamental engine raises vetoes. Both sit below
#: `ta_engine.LONG_SCORE_MIN` (68) so a flagged symbol cannot be promoted.
VETO_CAP = 67.0
VETO_CAP_SEVERE = 45.0


#: A veto is a hard flag from the fundamental engine. Until now nothing read
#: them: `/api/signals` reported their count and the score behaved as if every
#: symbol were clean, so the panel could show "2 vetoes" beside a LONG.
#:
#: The rule below is deliberately blunt and visible rather than clever: a
#: vetoed symbol is capped below the LONG threshold, and it is demoted to
#: NEUTRAL at most. Severe flags (a broken market, not just an expensive one)
#: cap lower still. The applied caps are returned so the UI can say *why*.
SEVERE_VETOES = {"thin-tvl", "extreme-fear", "unlock-7d>5%"}


def apply_vetoes(composite: float, direction: str, vetoes: list[str]) -> tuple[float, str, dict]:
    """Cap a vetoed symbol below promotion and explain the cap."""
    if not vetoes:
        return composite, direction, {}
    severe = sorted(v for v in vetoes if v in SEVERE_VETOES)
    cap = VETO_CAP_SEVERE if severe else VETO_CAP
    # Below LONG_SCORE_MIN by construction: a veto that still allowed LONG
    # would be decoration.
    capped = round(min(composite, cap), 1)
    new_dir = "EXIT" if severe else ("NEUTRAL" if direction == "LONG" else direction)
    return (
        capped,
        new_dir,
        {
            "veto_cap": cap,
            "veto_severe": severe,
            "uncapped_composite": round(composite, 1),
            "uncapped_direction": direction,
        },
    )


def composite_score(ta: float, liq: float, fa: float | None) -> tuple[float, str]:
    """Composite of TA + liquidity (+ fundamentals when they are available).

    Without fundamentals the remaining weights are renormalised instead of
    leaving a 25 % hole — `composite_basis` says which rule was applied.
    """
    if fa is None:
        w = TA_W + LIQ_W
        return round((TA_W * ta + LIQ_W * liq) / w, 1), "ta+liq"
    return round(TA_W * ta + FA_W * fa + LIQ_W * liq, 1), "ta+fa+liq"


#: Sent to the dashboard whenever a number cannot be fetched. The UI renders it
#: in an error style; it never fills the gap with a fabricated value.
UPSTREAM_MSG_FA = (
    "دسترسی به سرور نوبیتکس امکان‌پذیر نیست؛ دادهٔ زنده دریافت نشد. "
    "اتصال شبکه یا فیلتر را بررسی کن و دوباره تلاش کن."
)
UPSTREAM_MSG_EN = (
    "The Nobitex server is unreachable; no live data was received. "
    "Check the network or filtering and try again."
)


def upstream_error(kind: str, detail: str = "") -> dict:
    """Uniform payload for "we could not reach the exchange"."""
    return {
        "ok": False,
        "unavailable": True,
        "error": "upstream_unavailable",
        "kind": kind,
        "message": UPSTREAM_MSG_FA,
        "message_en": UPSTREAM_MSG_EN,
        "detail": detail[:300],
        "source": "unavailable",
        "as_of": datetime.now(UTC).isoformat(),
    }


def provenance() -> dict:
    """Where the numbers the API is returning actually came from."""
    return {
        "source": "unavailable" if client.degraded_mode else "live",
        "as_of": datetime.now(UTC).isoformat(),
    }


def pair_premium_block(rows: list[dict]) -> dict:
    """Each coin's own Toman premium, implied by its two legs (ADR-0025).

    Nobitex quotes a coin in both `XIRT` and `XUSDT`, so

        premium(X) = (last(XIRT) / last(XUSDT)) / last(USDTIRT) − 1

    is that coin's premium — not the market's. Until 1.1.3 only the market-wide
    number on the three BTC legs existed and every symbol was handed the same one,
    although a small coin's IRT/USDT gap can be entirely different and the
    difference is information.

    Measurement only: nothing here is a weight, a score or a verdict, and `applied`
    is false. A symbol with one leg is counted as `missing_legs`; it is never
    estimated from the other leg, because that would be a number from two
    non-synchronous quotes.
    """
    last = {str(r.get("symbol") or ""): r.get("last") for r in rows}
    usdt_irt = last.get("USDTIRT")
    out: dict = {
        "applied": False,
        "ok": False,
        "usdt_irt": usdt_irt,
        "limit_pct": PAIR_PREMIUM_LIMIT_PCT,
        "per_base": {},
        "counts": {"pairs": 0, "outliers": 0, "missing_legs": 0},
        "median_bp": None,
        "note": (
            "shadow measurement: a coin's own premium is reported, never fed "
            "into a score; adopting it needs evidence first (ADR-0021)"
        ),
    }
    if not usdt_irt:
        out["reason"] = "no USDTIRT quote in this scan"
        return out
    bases: set[str] = set()
    for sym in last:
        for quote in ("USDT", "IRT"):
            if sym.endswith(quote) and len(sym) > len(quote):
                base = sym[: -len(quote)]
                # `USDTIRT` would otherwise invent a "USDT" base and then report a
                # missing leg for it: the quote assets are not coins here.
                if base not in {"USDT", "USDC", "DAI", "BUSD", "IRT", "RLS"}:
                    bases.add(base)
    values: list[float] = []
    for base in sorted(bases):
        irt, usd = last.get(base + "IRT"), last.get(base + "USDT")
        if not irt or not usd:
            out["counts"]["missing_legs"] += 1
            continue
        try:
            implied = float(irt) / float(usd)
            if implied <= 0:
                raise ValueError
            pct = (implied / float(usdt_irt) - 1.0) * 100.0
        except (TypeError, ValueError, ZeroDivisionError):
            out["counts"]["missing_legs"] += 1
            continue
        row = {"bp": round(pct * 100.0, 1), "pct": round(pct, 3), "irt": irt, "usdt": usd}
        if abs(pct) > PAIR_PREMIUM_LIMIT_PCT:
            # Named, kept, and left out of the median: a 40 % "premium" is a bad
            # quote, and letting it in would describe the whole board with it.
            row["outlier"] = True
            out["counts"]["outliers"] += 1
        else:
            values.append(row["bp"])
        out["per_base"][base] = row
        out["counts"]["pairs"] += 1
    if values:
        values.sort()
        mid = len(values) // 2
        median = values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2
        out["median_bp"] = round(median, 1)
    out["ok"] = bool(out["counts"]["pairs"])
    return out


def _premium_pct(rows: list[dict]) -> float | None:
    """Implied USDT/IRT premium: (USDTIRT) vs (BTCIRT / BTCUSDT)."""
    d = {r.get("symbol"): r.get("last") for r in rows}
    btc_irt, btc_usdt, usdt_irt = d.get("BTCIRT"), d.get("BTCUSDT"), d.get("USDTIRT")
    if not btc_irt or not btc_usdt or not usdt_irt:
        return None
    try:
        implied = float(btc_irt) / float(btc_usdt)
        if implied <= 0:
            return None
        pct = (float(usdt_irt) / implied - 1.0) * 100.0
        # A "premium" of ±50 % is not a premium, it is a data error: a stale
        # quote on one leg, or a pair that is not what its name says. Feeding
        # that into the macro veto would silently flip a real signal.
        if abs(pct) > 50.0:
            return None
        return round(pct, 3)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _quote_turnover_usd(row: dict[str, Any], fx_irt: float | None = None) -> float | None:
    """Return comparable 24h turnover without adding tomans to dollars.

    ``vol24`` remains the exchange's native quote amount because the market
    overview divides it by ``fx_usd``. ``vol24_usd`` is the only field used for
    universe ranking and the scan's liquidity score. Unknown quotes and IRT rows
    without a valid USDT/IRT rate have no invented dollar value.
    """
    explicit = row.get("vol24_usd")
    if explicit is not None:
        try:
            value = float(explicit)
            if math.isfinite(value) and value >= 0:
                return value
        except (TypeError, ValueError):
            pass
    raw_value = row.get("vol24")
    if raw_value is None:
        return None
    try:
        raw = float(raw_value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(raw) or raw < 0:
        return None
    symbol = str(row.get("symbol") or "").upper()
    if symbol.endswith("USDT"):
        rate = 1.0
    elif symbol.endswith("IRT"):
        try:
            rate = float(row.get("fx_usd") or fx_irt or 0)
        except (TypeError, ValueError):
            return None
    else:
        return None
    if not math.isfinite(rate) or rate <= 0:
        return None
    return raw / rate


async def _fx(symbol: str = "BTCIRT") -> Rate | None:
    """The rate every money conversion on this request must use.

    Deliberately the **broker's** rate, not a second lookup: the preview
    (`/api/risk/whatif`, `/api/risk/plan`) and the order (`broker.place_limit`)
    used to read the rate from two different places — one fresh, one cached
    forever — so a moving market could produce a preview that promised a fill
    the broker then refused. One source removes the possibility.

    Returns ``None`` when no rate is available. Callers must refuse; they may
    not substitute 1.0 or fall back to the untouched amount.
    """
    if not (symbol or "").upper().endswith("IRT"):
        return Rate(toman_per_usdt=1.0, as_of=time.time(), source="usdt-quote", max_age_s=86_400.0)
    broker = get_broker(EQUITY, client, risk)
    rate = await broker._fx()
    if rate is not None:
        return rate
    # Broker has never seen a rate (fresh process, exchange unreachable at the
    # first attempt). The universe row is a last chance, with the same unit.
    row = next((r for r in _cached["universe"] if r["symbol"] == "USDTIRT"), None)
    px = float(row["last"]) if row and row.get("last") else 0.0
    if px <= 0:
        return None
    # Dated by when the snapshot was taken, not by when it is read. Stamping
    # `time.time()` here made a universe loaded an hour ago look like a rate
    # read a millisecond ago — the same lie as the position row's `as_of=now`.
    rate = Rate(
        toman_per_usdt=px,
        as_of=float(_cached.get("universe_ts") or 0.0),
        source="universe",
        max_age_s=float(UNIVERSE_TTL_S) * 2,
    )
    return None if rate.is_stale else rate


async def _fx_rate(symbol: str) -> float:
    """Toman per USD for this symbol, or 0.0 when there is no rate.

    Kept for callers that only need the number; the named refusal lives in the
    routes that must not proceed (`_fx` returning ``None``).
    """
    rate = await _fx(symbol)
    return rate.toman_per_usdt if rate else 0.0


async def _probe_upstream() -> None:
    """Background probe so /api/health never blocks on the exchange."""
    if _upstream["probing"]:
        return
    _upstream["probing"] = True
    t0 = time.perf_counter()
    ok = False
    err = None
    try:
        r = await asyncio.wait_for(client.get_orderbook("BTCIRT"), timeout=4)
        ok = bool(r and r.get("status") == "ok") and not client.degraded_mode
    except Exception as e:  # health must never raise
        err = str(e) or e.__class__.__name__
    finally:
        _upstream.update(
            ts=time.time(),
            ok=ok,
            latency_ms=round((time.perf_counter() - t0) * 1000, 1),
            error=err,
            probing=False,
        )


#: Fire-and-forget tasks must be held somewhere: asyncio only keeps a weak
#: reference, so a task nobody points at can be collected before it runs.
_BG_TASKS: set[asyncio.Task] = set()


def _spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return task


#: When this process started. A monitor needs "how long has this been up" to
#: tell a restart from a long outage; `NRestarts` lives in systemd, and a machine
#: that is powered off cannot report its own gap.
_PROCESS_STARTED_AT = time.time()

#: Below this, `/api/health` says the disk is a problem. check_deploy uses 1 GB
#: because a deploy needs room to unpack; this is an earlier warning line.
DISK_WARN_GB = float(os.getenv("NBX_DISK_WARN_GB", "3"))


def _process_snapshot() -> dict:
    """Uptime of this process, in seconds and as an ISO instant."""
    started = _PROCESS_STARTED_AT
    return {
        "started_at": datetime.fromtimestamp(started, UTC).isoformat(),
        "uptime_s": round(max(0.0, time.time() - started), 1),
        "started_ts": started,
    }


def _disk_snapshot() -> dict:
    """Free space where the data actually lives.

    An outage on this host was invisible in the API because nothing reported
    free space while the cache grew ~0.18 GB a day. `ok` is the advisory line,
    not a kill switch: the service keeps serving and says so.
    """
    path = Path(os.getenv("NBX_DATA_DIR") or ".").resolve()
    # A data directory the service has not created yet is not a disk fault, and
    # a monitor must not read `ok: null` because of one. Ask the nearest parent
    # that exists — it is the same filesystem, which is the question.
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError as exc:
        return {"ok": None, "error": f"{type(exc).__name__}: {exc}", "path": str(path)}
    free_gb = usage.free / (1024 ** 3)
    total_gb = usage.total / (1024 ** 3)
    return {
        "ok": free_gb >= DISK_WARN_GB,
        "path": str(path),
        "total_gb": round(total_gb, 1),
        "free_gb": round(free_gb, 1),
        "used_pct": round((usage.used / usage.total) * 100, 1) if usage.total else None,
        "warn_below_gb": DISK_WARN_GB,
    }


def _upstream_snapshot() -> dict:
    age = time.time() - _upstream["ts"] if _upstream["ts"] else None
    stale = _upstream["ok"] is None or age is None or age > UPSTREAM_TTL_S
    refresh_scheduled = False
    if stale:
        _spawn(_probe_upstream())
        refresh_scheduled = True
    checked_at = (
        datetime.fromtimestamp(_upstream["ts"], UTC).isoformat()
        if _upstream["ts"] else None
    )
    return {
        # This is the last completed probe, not a synchronous reachability
        # guarantee. Consumers must read `stale` and `age_s` alongside `ok`.
        "ok": _upstream["ok"],
        "latency_ms": _upstream["latency_ms"],
        "age_s": None if age is None else round(age, 1),
        "checked_at": checked_at,
        "stale": stale,
        "refresh_scheduled": refresh_scheduled,
        "error": _upstream["error"],
        "degraded": client.degraded_mode,
    }


@app.get("/api/cache/stats", dependencies=[Depends(install_api.require_owner)])
async def cache_stats():
    from candle_cache import CANDLE_CACHE

    return CANDLE_CACHE.stats() | {"ok": True, "security": {"auth_mode": auth_mode()}}


#: Where the raw market archive lives. Kept here so `/api/health` and the watchdog
#: timer read the same default; both can be overridden with NBX_ARCHIVE_DIR.
ARCHIVE_STALE_S = float(os.getenv("NBX_ARCHIVE_STALE_S", "1800"))


def _archive_snapshot() -> dict[str, Any]:
    """Whether `nobi-market-archive.timer` is actually writing files.

    Installed is not running: the archive died on 24 Nov 2026 and nothing noticed
    for a month, because the only place that knew was a directory nobody looked
    at. This reads the filesystem, so a stopped timer is visible from the
    dashboard without asking systemd anything.
    """
    try:
        return archive_watch.status(stale_after_s=ARCHIVE_STALE_S)
    except Exception as exc:                      # pragma: no cover - defensive
        return {"state": "unreadable", "ok": None, "detail": type(exc).__name__}


def _backup_snapshot() -> dict[str, Any]:
    """Never let a status file break the health endpoint a monitor depends on."""
    try:
        return backup_state.view()
    except Exception as exc:                      # pragma: no cover - defensive
        return {"state": "unreadable", "detail": type(exc).__name__}


@app.get("/api/health")
async def health():
    """Liveness of *this* service, independent of Nobitex availability.

    `ok` describes the backend process; `upstream` describes the exchange.
    The dashboard uses `ok` to decide whether it can talk to the API at all,
    and `upstream` only to label the data as live/synthetic.
    """
    return {
        "ok": True,
        "backend": "python-fastapi-nobi",
        "version": app.version,
        # Which commit this process started from (ADR P2: a version string
        # does not prove the deployed commit). Frozen at import; see build_info.
        "build": build_info.BUILD,
        "ts": datetime.now(UTC).isoformat(),
        "upstream": _upstream_snapshot(),
        "auth": {
            "mode": auth_mode(),
            "token_required": bool(API_TOKEN),
            "cors_origins": _CORS_ORIGINS,
            # Whether the install has accounts decides how the API behaves;
            # a monitor reading this should not have to guess.
            "accounts": auth.any_users(),
        },
        "provenance": provenance(),
        # ADR-0024: whether the evidence window is being filled by the process or
        # by a browser tab. "off" here plus a rising `days` means a tab is doing it.
        "scan_loop": _cached.get("scan_loop"),
        "market_regime": _cached.get("market_regime"),
        # ADR-0049 scheduler: enabled rules, last tick outcome and the durable
        # sent/failed/pending split, so a stuck delivery is visible to a monitor.
        "price_alerts": _cached.get("price_alerts"),
        "stats": {
            "total": client.stats.total,
            "ok": client.stats.ok,
            "fail": client.stats.fail,
            "success_rate": round(client.stats.success_rate(), 1),
            "last_latency_ms": client.stats.last_latency_ms,
        },
        # A one-hour outage left no trace anywhere. There was no field for "how
        # long has this process been up" and none for "is the disk filling" — so
        # the machine could die and every panel still said the exchange was
        # fine. Both blocks are read from the process and the filesystem.
        "process": _process_snapshot(),
        "disk": _disk_snapshot(),
        # WP-1.5: the daily state backup writes backup-state.json on every run,
        # success or failure. Reported here because the job's only other failure
        # channel is Telegram — and a backup whose alerts need a bot nobody has
        # created yet can fail silently. `missing` means no timer ran at all.
        "backup": _backup_snapshot(),
        # WP-2.8: the archive writes every five minutes; `state != "ok"` here means
        # the evidence window is not being filled, which is the failure that took a
        # month to notice last time.
        "archive": _archive_snapshot(),
    }


_universe_lock = asyncio.Lock()


async def load_universe():
    async with _universe_lock:
        return await _load_universe_locked()


async def _load_options() -> int:
    """Apply the exchange's documented minimums and precisions (best effort)."""
    try:
        body = await client.get("/v2/options", attempts=1)
        nobitex_metadata.CACHE.ingest(body)
        n = apply_options(body)
        if n:
            log.info("options: %d precision/minimum override(s) applied", n)
        return n
    except Exception as e:  # defaults stay in force
        nobitex_metadata.CACHE.failed()
        log.warning("options: could not read /v2/options (%s); using documented defaults", e)
        return 0


async def _options_loop():
    # Share the exchange's existing request with metadata; never fetch twice.
    # Good snapshots refresh hourly, failures retry every five minutes.
    while True:
        await _load_options()
        await asyncio.sleep(
            nobitex_metadata.RETRY if nobitex_metadata.CACHE.error else nobitex_metadata.TTL
        )


async def _load_universe_locked():
    try:
        stats = await client.get_market_stats()
        # Mixed str/float/bool per row: `dict[str, Any]` is the honest type, and
        # it is what lets `--check-untyped-defs` see the sort and join below.
        rows: list[dict[str, Any]] = []
        for sym, d in (stats.get("stats") or {}).items():
            # The documented key is `btc-rls`; `market_symbol` turns it into the
            # `BTCIRT` the order book and the chart endpoints require. The old
            # `norm()` (upper-case only) produced "BTC-RLS", which is not a
            # market: every lookup, the premium and the FX conversion failed.
            sym_n = market_symbol(sym) or norm(sym)
            last = float(d.get("latest") or d.get("last") or 0)
            # `volumeDst` is the documented field; `valueDst` is not in the docs
            # and is kept only as a legacy alias for older payloads.
            vol = float(d.get("volumeDst") or d.get("valueDst") or d.get("24h_volume") or 0)
            chg = float(d.get("dayChange") or 0)
            if sym_n and last > 0:
                rows.append(
                    {
                        "symbol": sym_n,
                        "last": last,
                        "vol24": vol,
                        "change24": chg,
                        "closed": bool(d.get("isClosed")),
                    }
                )
        usdtirt = next((r for r in rows if r["symbol"] == "USDTIRT"), None)
        fx_irt = float(usdtirt["last"]) if usdtirt and usdtirt["last"] > 0 else None
        for row in rows:
            symbol = row["symbol"]
            row["fx_usd"] = fx_irt if symbol.endswith("IRT") else (
                1.0 if symbol.endswith("USDT") else None
            )
            row["vol24_usd"] = _quote_turnover_usd(row, fx_irt)
        # Native IRT turnover is routinely 100,000 times its USDT equivalent.
        # Ranking on it directly starved every dollar-quoted market.
        def turnover_rank(item: dict[str, Any]) -> float:
            value = _quote_turnover_usd(item, fx_irt)
            return value if value is not None else -1.0
        rows.sort(key=turnover_rank, reverse=True)
        _cached["alert_universe"] = rows
        _cached["universe"] = rows[:60]
        closed = sorted(r["symbol"] for r in rows if r.get("closed"))
        _cached["closed_markets"] = closed
        _CACHE_CLOSED.clear()
        _CACHE_CLOSED.update(closed)
        try:
            import paper_trading as _pt

            _pt.market_closed_hook = lambda sym: norm(sym) in _CACHE_CLOSED
        except Exception:  # the hook is optional
            pass
        if closed:
            log.info(
                "universe: %d market(s) reporting isClosed: %s", len(closed), ", ".join(closed[:6])
            )
        _cached["universe_ts"] = time.time()
        usdtirt = next((r for r in rows if r["symbol"] == "USDTIRT"), None)
        _cached["premium"] = usdtirt["last"] if usdtirt else None
        _cached["premium_pct"] = _premium_pct(rows)
        log.info(
            "universe: %d rows loaded (premium %s%%)",
            len(_cached["universe"]),
            _cached["premium_pct"],
        )
    except (ClientError, UpstreamUnavailable) as e:
        log.warning("load_universe: %s", e)
        _cached["universe"] = []
        _cached["alert_universe"] = []
        _cached["universe_error"] = str(e)
    return _cached["universe"]


@app.get("/api/universe")
async def universe():
    age = time.time() - _cached["universe_ts"] if _cached["universe_ts"] else None
    if not _cached["universe"] or age is None or age > UNIVERSE_TTL_S:
        await load_universe()
        age = time.time() - _cached["universe_ts"] if _cached["universe_ts"] else 0.0
    if not _cached["universe"]:
        return {
            **upstream_error("universe", _cached.get("universe_error") or ""),
            "ts": datetime.now(UTC).isoformat(),
            "age_s": round(age or 0.0, 1),
            "count": 0,
            "symbols": [],
            "premium_usdtirt": None,
            "premium_pct": None,
        }
    return {
        "ok": True,
        "ts": datetime.now(UTC).isoformat(),
        "age_s": round(age or 0.0, 1),
        "premium_usdtirt": _cached["premium"],
        "premium_pct": _cached["premium_pct"],
        "count": len(_cached["universe"]),
        "symbols": _cached["universe"],
        **provenance(),
    }


#: Markets that exist but cannot be analysed with candles. USDTIRT is the
#: quote asset itself: Nobitex answers `/market/udf/history?symbol=USDTIRT`
#: with 403, so asking spent one request per scan to collect a rejection (and
#: the rejection used to trip the shared breaker — see `nobitex_client`).
NOT_A_TA_SYMBOL = frozenset({"USDTIRT"})


async def rescan(tf: str = "15m", top: int = SCAN_TOP):
    """Score the universe with TA + liquidity, then enrich with fundamentals.

    Fundamentals are attempted for **every** symbol; when they are unavailable
    the composite is recomputed on the remaining weights and `composite_basis`
    says so. The previous code fed a hard-coded `fa_stub = 50` into 25 % of the
    score for 15 of 25 symbols while the UI labelled it "FA score".
    """
    if not _cached["universe"]:
        await load_universe()
    cycle_id = signal_cycles.start(
        timeframe=tf, origin="scan", universe_count=min(top, len(_cached["universe"]))
    )
    sem = asyncio.Semaphore(6)
    out: dict = {}
    skipped: list[str] = []
    #: Newest candle each symbol reported this cycle. Not "now": if the venue hands
    #: back a series that stopped three days ago, the scores describe three days
    #: ago, and `age_bars` is how the card finds out. Kept per symbol so one dead
    #: feed cannot hide behind the others.
    bars_seen: dict[str, float] = {}

    def _composite(ta: float, liq: float, fa: float | None) -> tuple[float, str]:
        return composite_score(ta, liq, fa)

    async def one(u):
        if u["symbol"] in NOT_A_TA_SYMBOL:
            # Not a failure: this market is deliberately outside the scan, so
            # it is not counted as "had no candles" in the empty-scan message.
            return
        vol = _quote_turnover_usd(u, _cached.get("premium"))
        if vol is None:
            # No cross-unit ranking by pretending native IRT is USD. This is a
            # missing conversion input, not a failed candle request.
            skipped.append(u["symbol"])
            return
        try:
            async with sem:
                rows, src = await client.get_candles_ex(u["symbol"], tf, 260)
            try:
                rows = queue_policy.closed_rows(rows, tf)
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise UpstreamUnavailable("scan candle timestamps are unusable") from exc
            if not rows:
                raise UpstreamUnavailable("no finished candles for this scan")
            CANDLE_WARNINGS.recovered("scan", u["symbol"], tf)
            # Unusable stamps are not a failed symbol: the block below answers
            # `no-candles` for it, which is a result the card can print.
            with suppress(KeyError, TypeError, ValueError):
                bars_seen[u["symbol"]] = max(float(r["t"]) for r in rows if r.get("t") is not None)
            df = candles_to_df(rows)
            sig = ta_score(df)
            liq = round(min(100, max(0, 50 + math.log10(vol + 1) * 4)), 0)
            composite, basis = _composite(sig["score"], liq, None)
            out[u["symbol"]] = {
                **u,
                **sig,
                "liquidity_score": liq,
                "liquidity_unit": "USD_24H_TURNOVER",
                "fa_score": None,
                "fa": None,
                "composite": composite,
                "composite_basis": basis,
                "data_source": src,
            }
        except UpstreamUnavailable as e:
            skipped.append(u["symbol"])
            CANDLE_WARNINGS.warning(log, "scan", u["symbol"], tf, e)
        except ClientError as e:
            CANDLE_WARNINGS.warning(log, "scan", u["symbol"], tf, e)

    try:
        await asyncio.gather(*(one(u) for u in _cached["universe"][:top]))
    except Exception as exc:
        signal_cycles.abandon(cycle_id, str(exc))
        raise

    # Fundamentals for the whole scan set, at most 4 in flight (providers
    # rate-limit aggressively). Failures degrade the composite instead of
    # silently substituting a neutral score.
    fa_sem = asyncio.Semaphore(4)
    scored: list[str] = []
    live: list[str] = []
    failed: list[str] = []

    async def enrich(sym: str, snap: dict):
        async with fa_sem:
            try:
                # The premium is measured once per universe load; passing a
                # constant 0 here made the documented premium veto unreachable.
                prem_raw = _cached.get("premium_pct")
                prem_dev = prem_raw / 100.0 if prem_raw is not None else None
                fa: FAResult = await FA_ENGINE.score(
                    sym, usdt_premium_dev=prem_dev, nobil_depth_score=snap["liquidity_score"]
                )
                snap["fa"] = {
                    "score": fa.score,
                    "vetoes": fa.vetoes,
                    "evidence": fa.evidence,
                    "fresh": fa.fresh,
                    "profile": fa.evidence.get("profile"),
                }
                snap["fa_score"] = fa.score
                snap["fa_fresh"] = fa.fresh
                # Only a live-origin, asset-specific CoinGecko profile can
                # contribute FA to ranking. Static, missing or failed profiles
                # remain visible, never a fabricated 25% score. A live-origin
                # cached result is still eligible, with freshness disclosed.
                # Independent measured vetoes continue to apply in every case.
                fa_weighted = fa.evidence.get("profile") == "live"
                snap["fa_weighted"] = fa_weighted
                raw_composite, basis = _composite(
                    snap["score"], snap["liquidity_score"], fa.score if fa_weighted else None
                )

                # Vetoes are not decoration: they cap the score and the verdict,
                # and the caps travel with the row so the UI can explain them.
                capped, new_dir, veto_meta = apply_vetoes(
                    raw_composite, snap.get("direction") or "NEUTRAL", list(fa.vetoes or [])
                )
                snap["composite"], snap["composite_basis"] = capped, basis
                snap["direction_raw"] = snap.get("direction")
                snap["direction"] = new_dir
                snap.update(veto_meta)
                scored.append(sym)
                if (fa.evidence or {}).get("profile") == "live":
                    # A cached read of live provider data is still live-origin;
                    # `fresh` separately says whether this call fetched it.
                    live.append(sym)
            except Exception as e:  # one symbol must not kill the scan
                failed.append(sym)
                log.warning("FA unavailable for %s: %s", sym, e)

    await asyncio.gather(*(enrich(sym, snap) for sym, snap in out.items()))

    # ADR-0050: one market-wide regime per cycle, from the same tickers the
    # overview panel reads. Computed after the per-symbol work so a slow FA
    # provider cannot age it; applied per row below (shadow by default).
    market_regime = regime.assess(_overview_for_regime()) if regime.MODE != "off" else None
    if market_regime is not None:
        for snap in out.values():
            new_dir, new_comp, meta = regime.apply(
                snap.get("direction") or "NEUTRAL", snap.get("composite"), market_regime
            )
            if meta.get("regime_cap") is not None:
                snap.setdefault("direction_raw", snap.get("direction"))
                if snap.get("uncapped_composite") is None and snap.get("composite") is not None:
                    snap["uncapped_composite"] = round(float(snap["composite"]), 1)
                snap["direction"], snap["composite"] = new_dir, new_comp
            snap.update(meta)
        _cached["market_regime"] = {**market_regime, **regime.config(), "tf": tf, "at": time.time()}

    # ADR-0051: fixed alternative arms scored from the same inputs, recorded on
    # the row for a later like-for-like comparison. Never changes the verdict.
    if shadow_arms.enabled():
        regime_state = (market_regime or {}).get("state")
        for snap in out.values():
            arms = shadow_arms.score(snap, regime_state)
            snap["shadow_arms"] = arms
            snap["shadow_any_long"] = shadow_arms.any_long(arms)

    # ADR-0025: three states, not two. `unmapped` is symbols no provider knows;
    # counting them as `fallback` (let alone `live`) is how "39 symbols scored
    # fundamentally" got assembled out of neutral defaults.
    profiles = [((snap.get("fa") or {}).get("profile")) for snap in out.values()]
    unmapped = profiles.count("none")
    unavailable = profiles.count("unavailable")
    fallback = profiles.count("fallback")
    _cached["fa_coverage"] = {
        "scored": len(scored),
        "live": len(live),
        "fallback": fallback,
        "unavailable": unavailable,
        "unmapped": unmapped,
        "failed": len(failed),
        "total": len(out),
        "ratio": round(len(scored) / len(out), 3) if out else 0.0,
    }
    _cached["signals"] = out
    _cached["signals_by_tf"][tf] = out
    _cached["scan_skipped"] = skipped
    _cached["signals_ts"][tf] = time.time()
    _cached["signals_bars"][tf] = dict(bars_seen)
    _cached["last_scan"] = datetime.now(UTC).isoformat()
    log.info("rescan %s: %d symbols, FA %d/%d", tf, len(out), len(scored), len(out))
    if os.getenv("NBX_JOURNAL", "1") != "0":
        try:
            added = await signal_journal.retry_locked(
                lambda: journal_scan(tf, scan_cycle_id=cycle_id), what="journal write")
            if added:
                log.info("journal: %d new prediction(s) on %s", added, tf)
        except Exception as e:  # journalling must not break scans
            log.warning("journal write failed: %s", e)
    # ADR-0023 S1: fill the top books *before* the ledger write, so the verdicts
    # that get recorded have something to judge. The list itself is not touched.
    try:
        ranked_now = sorted(out.values(), key=lambda r: r.get("composite") or 0, reverse=True)
        pre = await gate_prefetch(ranked_now)
        if pre.get("ok"):
            log.info(
                "gates: prefetched %d book(s) (%d failed, %d fresh) on %s",
                pre["ok"],
                pre["failed"],
                pre["fresh"],
                tf,
            )
    except Exception as e:  # a prefetch problem must never break a scan
        log.warning("gate prefetch failed: %s", e)
    try:
        judged = gate_write(tf)
        if judged:
            log.info("gates: %d shadow verdict(s) on %s", judged, tf)
    except Exception as e:  # the ledger must never break a scan
        log.warning("gate ledger write failed: %s", e)
    try:
        ranked_now = sorted(out.values(), key=lambda r: r.get("composite") or 0, reverse=True)
        linked_block = gates_block(ranked_now, tf)
        signal_cycles.complete(
            cycle_id,
            snapshots=out,
            verdicts=linked_block.get("verdicts") or {},
            skipped=skipped,
            source=_scan_source(ranked_now),
        )
    except Exception as e:
        signal_cycles.abandon(cycle_id, str(e))
        log.warning("scan-cycle evidence failed: %s", e)
    return out


async def _bg_rescan(tf: str) -> None:
    try:
        await rescan(tf)
    except Exception as e:
        log.warning("background rescan %s failed: %s", tf, e)
    finally:
        _cached["refreshing"][tf] = False


#: 2.5.2 — the queue's «rescan» button may force a rescan, but not more often
#: than this; the button is for a moved market, not for hammering the exchange.
SIGNALS_FORCE_MIN_AGE_S = max(5.0, float(os.getenv("NBX_SIGNALS_FORCE_MIN_AGE_S", "20")))


@app.get("/api/signals")
async def signals(tf: str = Query("15m", pattern="^(15m|1h|4h|D)$"), refresh: bool = False):
    """Ranked signals for one timeframe.

    `refresh=true` (the queue's «rescan» button) starts a background rescan even
    inside the TTL, provided the cache is at least `SIGNALS_FORCE_MIN_AGE_S` old
    and no rescan is running. The reply is still the current cache, with
    `refreshing: true`; the caller polls until it flips back.

    The cache has a TTL; when it expires the previous answer is still served
    (marked `stale: true`) while a background refresh runs. This keeps the
    dashboard responsive and, critically, stops it from showing an initial
    scan forever.
    """
    have = bool(_cached["signals_by_tf"].get(tf))
    age = (
        time.time() - _cached["signals_ts"].get(tf, 0.0) if _cached["signals_ts"].get(tf) else None
    )
    stale = (not have) or age is None or age > SIGNALS_TTL_S

    if not have:
        await rescan(tf)
        age = time.time() - _cached["signals_ts"].get(tf, time.time())
        stale = False
    elif (stale or (refresh and age is not None and age >= SIGNALS_FORCE_MIN_AGE_S)) \
            and not _cached["refreshing"].get(tf):
        _cached["refreshing"][tf] = True
        _spawn(_bg_rescan(tf))

    tf_signals = _cached["signals_by_tf"].get(tf) or _cached["signals"]
    ranked = sorted(tf_signals.values(), key=lambda x: x["composite"], reverse=True)
    if not ranked:
        # No live candles ⇒ no scores. Returning an empty list alone would look
        # like "nothing is interesting today"; say which wall was hit.
        skipped = _cached.get("scan_skipped") or []
        why = (
            f"{len(skipped)}/{len(_cached['universe'])} symbol(s) had no candles"
            if _cached["universe"]
            else (_cached.get("universe_error") or "no universe")
        )
        return {
            **upstream_error("signals", why),
            "ts": datetime.now(UTC).isoformat(),
            "tf": tf,
            "count": 0,
            "age_s": round(age or 0.0, 1),
            "stale": stale,
            "refreshing": False,
            "scored": [],
            "premium_usdtirt": _cached["premium"],
            "premium_pct": _cached["premium_pct"],
            "fa_coverage": _cached.get("fa_coverage"),
            "market_regime": _cached.get("market_regime"),
            "pair_premium": pair_premium_block([]),
            # No scores is not the same as no candles: the block still says
            # which wall was hit, with a named reason.
            "freshness": scan_freshness_block(_cached.get("signals_bars", {}).get(tf) or {}, tf),
            # ADR-0022 stage 1: with no rows there is nothing to judge, and a
            # block saying so is better than a missing key.
            "gates": gates_block([], tf),
        }
    return {
        "ok": True,
        "ts": datetime.now(UTC).isoformat(),
        "tf": tf,
        "count": len(ranked),
        "age_s": round(age or 0.0, 1),
        "stale": stale,
        "refreshing": bool(_cached["refreshing"].get(tf)),
        "premium_usdtirt": _cached["premium"],
        "premium_pct": _cached["premium_pct"],
        "fa_coverage": _cached.get("fa_coverage"),
        "market_regime": _cached.get("market_regime"),
        # ADR-0025 — each coin's own Toman premium, from its two legs. A
        # measurement beside the ranking, never inside it.
        "pair_premium": pair_premium_block(ranked),
        # 1.0.21/1.0.23 — the ranking is a claim about the candles the scan read.
        # How old those candles were travels with it, in bars of this very
        # timeframe, and the *worst* symbol decides: a stale name in the list makes
        # the list stale.
        "freshness": scan_freshness_block(_cached.get("signals_bars", {}).get(tf) or {}, tf),
        # ADR-0022 stage 1 — verdicts in the open. `ranked` below is unchanged: the
        # gates report, and this route keeps every row it scored.
        "gates": gates_block(ranked, tf),
        "scored": ranked,
        **provenance(),
    }


@app.get("/api/candles/{symbol}")
async def candles(symbol: str, tf: str = Query("15m", pattern="^(15m|1h|4h|D)$"), count: int = 260):
    try:
        # The chart shows the bar the market is in, not the last
        # one it closed. The scan never reads this route.
        rows, src = await client.get_candles_ex(symbol, tf, max(60, min(count, 2000)), forming=True)
    except UpstreamUnavailable as e:
        return {
            **upstream_error("candles", str(e)),
            "symbol": symbol.upper(),
            "tf": tf,
            "count": 0,
            "rows": [],
            "rows_expected": 0,
        }
    # The series ends where the last REST poll left it; the socket publishes the
    # same candle every ~10 s. Refreshing only the last row keeps the chart (and
    # the scan that reads this series) on the market's clock, not the poll's.
    merged = STREAM_EXECUTOR.merge_last_candle(symbol, tf, rows)
    return {
        "ok": True,
        "symbol": symbol.upper(),
        "tf": tf,
        "count": len(merged),
        "rows": merged,
        "source": src,
        "last_candle": "ws" if merged is not rows else "rest",
        # 1.0.22 — the ATR percentile, walked over the bars this response carries,
        # so the chart can draw the rank instead of only naming it.
        "volatility": volatility_block(merged),
        # ...and, as on every card since 1.0.18, how old those bars are.
        "freshness": freshness_block(merged, tf),
        "as_of": datetime.now(UTC).isoformat(),
    }


def _book_levels(raw, limit: int) -> list[dict]:
    """Normalise one side of a Nobitex book: [[price, amount], ...] as floats.

    The exchange sometimes sends strings and sometimes numbers depending on the
    endpoint generation, so both are accepted; anything that is not a finite
    positive pair is dropped rather than turned into a zero.
    """
    out: list[dict] = []
    for row in raw or []:
        try:
            if isinstance(row, dict):
                px = float(row.get("price") or row.get("p") or 0)
                qty = float(row.get("amount") or row.get("quantity") or row.get("q") or 0)
            else:
                px, qty = float(row[0]), float(row[1])
        except (TypeError, ValueError, IndexError):
            continue
        if px > 0 and qty > 0:
            out.append({"p": px, "q": qty})
        if len(out) >= limit:
            break
    return out


def book_stats(raw: dict, limit: int = 8) -> dict:
    """Everything the book route and the prefetch both need, from one place.

    Two copies of this arithmetic is how a panel starts showing a spread that
    disagrees with the gate that read it, so the route and
    `gate_prefetch()` call the same function and cannot drift.

    `depth_usd` converts an IRT book to dollars because a toman figure and a
    dollar figure are not comparable; no rate means `None`, which the gates
    report as `no-book` rather than comparing tomans to dollars.
    """
    bids = _book_levels(raw.get("bids"), limit)
    asks = _book_levels(raw.get("asks"), limit)
    best_bid = bids[0]["p"] if bids else None
    best_ask = asks[0]["p"] if asks else None
    mid = ((best_bid + best_ask) / 2) if (best_bid and best_ask) else (best_bid or best_ask)
    spread = (best_ask - best_bid) if (best_bid and best_ask) else None
    spread_pct = (spread / mid * 100) if (spread is not None and mid) else None

    band = (mid or 0) * 0.01
    bid_depth = sum(lvl["p"] * lvl["q"] for lvl in bids if abs(lvl["p"] - mid) <= band)
    ask_depth = sum(lvl["p"] * lvl["q"] for lvl in asks if abs(lvl["p"] - mid) <= band)
    total = bid_depth + ask_depth
    return {
        "bids": bids,
        "asks": asks,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mid": mid,
        "spread": spread,
        "spread_pct": spread_pct,
        "bid_depth": bid_depth,
        "ask_depth": ask_depth,
        "imbalance": ((bid_depth - ask_depth) / total * 100) if total else None,
        "spread_bps": (spread / mid * 10_000) if (spread is not None and mid) else None,
        "depth_usd": None,
        "total_depth": total,
    }


def book_record(sym: str, stats: dict, *, book_currency_irt: bool) -> dict:
    """The cache row the gates read: spread in bps, depth in dollars, and when."""
    depth = None
    if book_currency_irt:
        rate = _toman_per_usdt()
        depth = (stats["total_depth"] / rate) if rate else None
    else:
        depth = stats["total_depth"]
    return {
        "spread_bps": stats["spread_bps"],
        "depth_usd": depth,
        "mid": stats["mid"],
        "at": time.time(),
    }


def gate_prefetch_n(value: int | str | None = None) -> int:
    """How many books this scan may fetch — or a refusal, never a silent trim.

    ADR-0023 S1 puts a ceiling on N because every extra book is a request against
    the exchange's rate budget (ADR-0003). A caller asking for more than the
    ceiling gets `ValueError`: quietly fetching fewer would make the gates look
    populated while the sample they need is missing.
    """
    raw = os.getenv("NBX_GATE_PREFETCH") if value is None else value
    if raw is None or raw == "":
        return GATE_PREFETCH_DEFAULT
    try:
        n = int(raw)
    except (TypeError, ValueError) as e:
        raise ValueError(f"gate prefetch must be an integer, got {raw!r}") from e
    if n < 0:
        raise ValueError(f"gate prefetch cannot be negative, got {n}")
    if n > GATE_PREFETCH_MAX:
        raise ValueError(f"gate prefetch {n} exceeds the rate ceiling {GATE_PREFETCH_MAX}")
    return n


def scan_loop_seconds(value: int | str | None = None) -> int:
    """How often the server scans on its own — 0 means never (ADR-0024).

    An invalid or too-small value **raises**: a loop silently spinning every ten
    seconds would spend the exchange's rate budget and look, in every log line it
    wrote, exactly like a correct one.
    """
    raw = os.getenv("NBX_SCAN_LOOP_S") if value is None else value
    if raw is None or str(raw).strip() == "":
        return 0
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"NBX_SCAN_LOOP_S={raw!r} is not a whole number of seconds") from None
    if n == 0:
        return 0
    if n < 0:
        raise ValueError(f"NBX_SCAN_LOOP_S={n} is negative")
    if n < SCAN_LOOP_MIN_S:
        raise ValueError(f"NBX_SCAN_LOOP_S={n} is below the floor of {SCAN_LOOP_MIN_S} s")
    return n


async def _scan_loop_tick(tf: str) -> bool:
    """One scheduled scan, with its outcome recorded for `/api/health`.

    A scan that raises must not kill the loop: the next bar still needs judging,
    and a dead loop is indistinguishable from a loop that is off — which is the
    exact confusion ADR-0024 exists to remove.
    """
    started = time.time()
    ok = True
    try:
        # A scan that dies on a lock loses its whole bar of journal rows, and the
        # loop will not come back to that bar: on 2026-12-28 the 15m bar at 13:00
        # is missing from the journal for exactly this reason. Waiting a few
        # seconds is always better than a hole in the measurement corpus.
        await signal_journal.retry_locked(lambda: rescan(tf), what=f"scan {tf}")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        ok = False
        log.warning("scheduled scan failed: %s", e)
        errorlog.capture(source="task.scan-loop", exc=e, message="scheduled scan failed")
    duration_s = round(time.time() - started, 1)
    prev = _cached.get("scan_loop") or {}
    _cached["scan_loop"] = {
        **prev,
        "last_at": started,
        "last_ok": ok,
        "last_duration_s": duration_s,
        "runs": int(prev.get("runs") or 0) + 1,
        "tf": tf,
        "last_completed_at": time.time(),
        "last_scored": len(_cached.get("signals_by_tf", {}).get(tf) or {}),
        "last_freshness": scan_freshness_block(_cached.get("signals_bars", {}).get(tf) or {}, tf),
    }
    # The health endpoint only shows the *last* duration; this line is the
    # baseline record — one greppable entry per scan, so "is the scan getting
    # slower?" has an answer that does not depend on somebody watching /api/health.
    log.info(
        "scan: %s %s in %.1fs (scored=%d, runs=%d)",
        tf,
        "ok" if ok else "FAILED",
        duration_s,
        int(_cached["scan_loop"].get("last_scored") or 0),
        int(_cached["scan_loop"].get("runs") or 0),
    )
    return ok


def scan_loop_timeframes(value: str | None = None) -> list[str]:
    """Timeframes the scheduled scan covers, in the order given.

    `NBX_SCAN_LOOP_TFS` is a comma list; `NBX_SCAN_LOOP_TF` stays supported as the
    single-timeframe form of the same setting.

    Before this the loop took **one** timeframe, so a box that scheduled only `15m`
    wrote `1h`/`4h`/`D` rows exclusively when a browser happened to open those
    boards. The measured journal had four 1h bars in fifty days — and that is the
    entire supply any H3 (seven days of bars) evidence could be built from. The two
    H3 outcomes that did resolve came from rows that old, which is why they could
    resolve at all.

    An unknown name **raises**, exactly like a bad interval: silently dropping it
    would leave an operator convinced the daily board is being scanned while no row
    ever appears for it.
    """
    if value is None:
        raw = os.getenv("NBX_SCAN_LOOP_TFS")
        if raw is None or not str(raw).strip():
            raw = os.getenv("NBX_SCAN_LOOP_TF", "")
    else:
        raw = value
    parts = [part.strip() for part in str(raw or "").replace(";", ",").split(",") if part.strip()]
    if not parts:
        parts = ["15m"]
    unknown = [part for part in parts if part not in TIMEFRAMES]
    if unknown:
        raise ValueError(
            f"unknown scan-loop timeframe(s) {unknown}; known: {', '.join(TIMEFRAMES)}")
    out: list[str] = []
    for part in parts:
        if part not in out:
            out.append(part)
    return out


async def _scan_loop() -> None:
    """ADR-0024 — scan on a timer so evidence does not need an open tab."""
    try:
        every = scan_loop_seconds()
    except ValueError as e:
        # Refuse loudly and stay off. A bad setting must not stop the service:
        # `/api/signals` still scans on demand, exactly as before.
        log.error(
            "scan loop refused: %s (NBX_SCAN_LOOP_S must be 0 or at least %d)", e, SCAN_LOOP_MIN_S
        )
        errorlog.capture(source="task.scan-loop", exc=e, message="scheduled scan refused")
        _cached["scan_loop"] = {
            "enabled": False,
            "interval_s": None,
            "last_at": None,
            "error": str(e),
            "runs": 0,
        }
        return
    try:
        tfs = scan_loop_timeframes()
    except ValueError as e:
        # Same rule as a bad interval: refuse loudly and stay off. A loop that
        # quietly scans a shorter list than the operator configured is a loop
        # whose absence nobody notices until the numbers are wrong.
        log.error("scan loop refused: %s", e)
        errorlog.capture(source="task.scan-loop", exc=e, message="scheduled scan refused")
        _cached["scan_loop"] = {
            "enabled": False,
            "interval_s": None,
            "last_at": None,
            "runs": 0,
            "error": str(e),
            "timeframes": [],
        }
        return
    state: dict = {"enabled": bool(every), "interval_s": every or None,
                   "last_at": None, "runs": 0}
    if every:
        state["timeframes"] = tfs
    _cached["scan_loop"] = state
    if not every:
        return
    grace = scan_loop_grace_seconds()
    log.info(
        "scan loop: on %s, %d s after each bar closes (cap %d s; the ledger no longer needs an open tab)",
        ", ".join(tfs), grace, every,
    )
    # Each timeframe is scheduled against **its own** bar: 15m every fifteen
    # minutes, 1h on the hour, 4h and D rarely. One shared stopwatch would either
    # scan 1h sixteen times too often or D never, which is how the journal ended
    # up with no coarse-timeframe rows at all.
    due: dict[str, float] = {}
    while True:
        now = time.time()
        for frame in tfs:
            due.setdefault(frame, now + scan_loop_delay(frame, every, grace, now=now))
        tf = min(tfs, key=lambda frame: due[frame])
        await asyncio.sleep(max(0.0, due[tf] - time.time()))
        now = time.time()
        for frame in [f for f in tfs if due[f] <= now + SCAN_LOOP_SETTLE_S]:
            await _scan_loop_tick(frame)
            due[frame] = time.time() + scan_loop_delay(
                frame, every, grace, now=time.time())
        # 2.5.6 — the wait is for the *bar*, not for a stopwatch. `sleep(every)`
        # after a 35 s scan drifted the tick ~35 s later every cycle (11:15:27 →
        # 11:31:04 → 11:46:39 …), so for part of each hour the scan ran just
        # *before* a bar closed and judged the previous one — a card up to ~30 min
        # behind the chart. `scan_loop_delay` aligns to the close; the lag stays at
        # `grace` + scan time.


#: Slack allowed between the moment a bar is due and the clock reading after the
#: sleep returns, so a 2 ms overshoot does not postpone the scan by a whole bar.
SCAN_LOOP_SETTLE_S = 1.0

#: Seconds after a bar closes before the scheduled scan asks for it. The venue
#: finalises the candle a few seconds after the boundary; asking too early reads
#: a forming bar as closed. Not a preference: same floor/ceiling rule as the loop.
SCAN_LOOP_GRACE_DEFAULT_S = 20


def scan_loop_grace_seconds(value: str | None = None) -> int:
    raw = os.getenv("NBX_SCAN_LOOP_GRACE_S") if value is None else value
    if raw is None or str(raw).strip() == "":
        return SCAN_LOOP_GRACE_DEFAULT_S
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"NBX_SCAN_LOOP_GRACE_S={raw!r} is not a whole number of seconds") from None
    if n < 5 or n > 300:
        raise ValueError(f"NBX_SCAN_LOOP_GRACE_S={n} must be between 5 and 300")
    return n


def scan_loop_delay(tf: str, every: int, grace: int, *, now: float | None = None) -> float:
    """Seconds to sleep before the next scheduled scan.

    Bar-aligned: the next `tf` boundary plus `grace`. If a scan would land less
    than `SCAN_LOOP_MIN_S` away (e.g. the loop just ran at the boundary), the one
    after that is chosen — never two scans of the same bar. `every` stays the cap
    for timeframes the table does not know, so an unknown `NBX_SCAN_LOOP_TF`
    degrades to the old fixed cadence instead of a tight loop.
    """
    step = signal_journal.TF_SECONDS.get(tf)
    if not step:
        return float(every)
    stamp = time.time() if now is None else now
    nxt = (math.floor(stamp / step) + 1) * step + grace
    if nxt - stamp < SCAN_LOOP_MIN_S:
        nxt += step
    return max(float(SCAN_LOOP_MIN_S), nxt - stamp)


async def gate_prefetch(ranked: list[dict], *, n: int | None = None, concurrency: int = 4) -> dict:
    """ADR-0023 S1 — read the top N books so the gates have something to judge.

    Order of the list is never touched: this fills `_cached["books"]` and returns
    a count. A symbol that fails is counted as failed and left absent, so the
    gates keep saying `no-book` for it — the honest answer — instead of being fed
    a zero that would read as "fine".
    """
    try:
        want = gate_prefetch_n(n)
    except ValueError as e:
        log.warning("gate prefetch refused: %s", e)
        raise
    result = {"asked": 0, "ok": 0, "failed": 0, "fresh": 0, "budget_s": GATE_PREFETCH_BUDGET_S}
    if not want:
        _cached["gate_prefetch"] = {**result, "at": time.time(), "enabled": False}
        return _cached["gate_prefetch"]

    books = _cached.setdefault("books", {})
    now = time.time()
    targets: list[str] = []
    for snap in ranked:
        if len(targets) >= want:
            break
        sym = str(snap.get("symbol") or "")
        if not sym:
            continue
        seen = books.get(sym)
        if seen and (now - float(seen.get("at") or 0)) < BOOK_PREFETCH_TTL_S:
            result["fresh"] += 1
            continue
        targets.append(sym)

    sem = asyncio.Semaphore(max(1, concurrency))

    async def one(sym: str) -> bool:
        async with sem:
            try:
                raw = await asyncio.wait_for(client.get_orderbook(sym), timeout=4)
            except Exception as e:  # one symbol must never fail the pass
                log.debug("gate prefetch %s failed: %s", sym, e)
                return False
            stats = book_stats(raw)
            if not stats["bids"] and not stats["asks"]:
                return False
            books[sym] = book_record(sym, stats, book_currency_irt=sym.endswith("IRT"))
            return True

    result["asked"] = len(targets)
    if targets:
        try:
            done = await asyncio.wait_for(
                asyncio.gather(*(one(s) for s in targets)),
                timeout=GATE_PREFETCH_BUDGET_S,
            )
            result["ok"] = sum(1 for d in done if d)
        except TimeoutError:
            # The budget ran out. Count what actually landed, and say so: a
            # prefetch that reports ten books when four arrived is the kind of
            # number this repository writes ADRs against.
            result["ok"] = sum(
                1 for s in targets if s in books and (now - float(books[s].get("at") or 0)) < 1.0
            )
            result["timed_out"] = True
        result["failed"] = result["asked"] - result["ok"]

    # Evict what can no longer be evidence: a symbol that dropped out of the top
    # N otherwise keeps its last book in memory all day, and `gates_block` would
    # have to defend against it on every bar.
    cutoff = time.time() - BOOK_EVICT_TTL_S
    evicted = [s for s, row in books.items() if float(row.get("at") or 0) < cutoff]
    for sym in evicted:
        books.pop(sym, None)

    payload = {**result, "at": time.time(), "enabled": True, "n": want, "evicted": len(evicted)}
    _cached["gate_prefetch"] = payload
    return payload


@app.get("/api/orderbook/{symbol}")
async def orderbook(symbol: str, limit: int = Query(8, ge=1, le=50)):
    """Depth for one symbol.

    The client could already read the book — it is what the paper broker fills
    against — but no route exposed it, so the depth panel had no way to show
    anything but an apology. This route is the whole gap.

    On failure it returns the uniform `unavailable` payload rather than an
    exception: the UI's three-state contract (ADR-0014) reads that flag, and a
    500 would render as a generic error instead of the sentence.
    """
    sym = symbol.upper()
    try:
        raw = await asyncio.wait_for(client.get_orderbook(sym), timeout=6)
    except (UpstreamUnavailable, ClientError) as e:
        return {
            **upstream_error("orderbook", str(e)),
            "symbol": sym,
            "bids": [],
            "asks": [],
            "levels": 0,
        }
    except TimeoutError:
        return {
            **upstream_error("orderbook", "timeout"),
            "symbol": sym,
            "bids": [],
            "asks": [],
            "levels": 0,
        }

    stats = book_stats(raw, limit)
    bids, asks = stats["bids"], stats["asks"]
    if not bids and not asks:
        return {
            **upstream_error("orderbook", "empty book"),
            "symbol": sym,
            "bids": [],
            "asks": [],
            "levels": 0,
        }
    best_bid, best_ask = stats["best_bid"], stats["best_ask"]
    mid, spread, spread_pct = stats["mid"], stats["spread"], stats["spread_pct"]
    bid_depth, ask_depth, imbalance = (stats["bid_depth"], stats["ask_depth"], stats["imbalance"])

    # ADR-0022: the shadow gate layer reads the spread and the depth this route
    # computes. ADR-0023 S1 makes the same row land here from the scan's prefetch,
    # through `book_record()` — one implementation, so the two can never disagree.
    _cached["books"][sym] = book_record(sym, stats, book_currency_irt=sym.endswith("IRT"))

    return {
        "ok": True,
        "symbol": sym,
        "bids": bids,
        "asks": asks,
        "levels": len(bids) + len(asks),
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mid": mid,
        "spread": spread,
        "spread_pct": spread_pct,
        "bid_depth": bid_depth,
        "ask_depth": ask_depth,
        "imbalance": imbalance,
        "last_update": raw.get("lastUpdate"),
        **provenance(),
    }


#: The timeframes the engine scores. A body may name anything; only these four
#: have a series behind them, and everything else is answered with the default
#: rather than with a chart of `undefined`.
_TFS = ("15m", "1h", "4h", "D")


def _tf_or(value: object, default: str) -> str:
    """A timeframe from a request body, or ``default`` — never an unknown one.

    Three routes used `body.get("tf") if body.get("tf") in (...) else "15m"`
    inline. Besides being untyped (it let `None` reach `get_candles_ex`), the
    three copies could drift apart one at a time.
    """
    return value if isinstance(value, str) and value in _TFS else default


def _signal_lookup(symbol: str, tf: str | None = None):
    """Find a scored symbol without borrowing another timeframe's analysis.

    `_cached["signals"]` is whichever timeframe was scanned last. It is a valid
    answer only when the caller did not name a timeframe; otherwise absence is
    safer than sizing a trade with another horizon's price and ATR.
    """
    sym = symbol.upper()
    if tf:
        return (_cached.get("signals_by_tf", {}).get(tf) or {}).get(sym)
    return _cached["signals"].get(sym)


# ---------------- Prediction journal (ADR-0012) ----------------
@app.get("/api/journal/summary")
async def journal_summary(
    tf: str | None = Query(None, pattern="^(15m|1h|4h|D)$"),
    symbol: str | None = None,
    source: str | None = Query(None, pattern="^(live|cache|synthetic)$"),
    origin: str | None = Query(None, pattern="^(live|backfill)$"),
    days: int = Query(90, ge=1, le=3650),
    limit: int = Query(60, ge=1, le=500),
    window: str = Query("all", pattern="^(all|holdout)$"),
):
    """Everything the Performance page needs, plus its own provenance.

    `origins` separates predictions the engine issued in real time (`live`)
    from rows reconstructed backwards for research (`backfill`); merging them
    silently would let a backfill flatter the hit-rate.

    `window=holdout` (2.5.5) keeps only rows issued at or after the frozen
    holdout cutoff (ADR-0052) — the data nobody looked at while tuning. When no
    cutoff is frozen the answer is the full window and says so
    (`holdout.applied=false`), rather than pretending a clean split exists.
    """
    conn = signal_journal.connect()
    try:
        since = int(time.time()) - days * 86400
        frozen = signal_journal.holdout(conn)
        cutoff = int(frozen["cutoff_ts"]) if frozen and frozen.get("cutoff_ts") else None
        applied = window == "holdout" and cutoff is not None
        if cutoff is not None and applied:
            since = max(since, cutoff)
        payload = signal_journal.summary(
            conn,
            tf=tf,
            since=since,
            source=source,
            origin=origin,
            limit=limit,
        )
        payload["holdout"] = {
            "cutoff_ts": cutoff,
            "frozen_at": frozen.get("frozen_at") if frozen else None,
            "requested": window,
            "applied": applied,
        }
        payload["origins"] = {
            r["origin"]: r["n"]
            for r in conn.execute("SELECT origin, COUNT(*) AS n FROM signal_log GROUP BY origin")
        }
        payload["outcomes"] = conn.execute("SELECT COUNT(*) AS n FROM signal_outcomes").fetchone()[
            "n"
        ]
        payload["stage_read_only"] = True  # paired capability: old servers mutate Stage GET
        payload["db"] = str(signal_journal.DB_PATH)
        payload["generated_at"] = datetime.now(UTC).isoformat()
        return {**payload, **provenance()}
    finally:
        conn.close()


@app.get("/api/journal/stage")
async def journal_stage():
    """Read persisted advisory state; never evaluate/promote/demote on GET.

    Missing metadata is unknown, not an implicit healthy/train decision. The
    legacy evaluator remains separate; scheduling/deduplicating evaluations is
    not the job of a report refresh. This is not live-order authorization.
    """
    conn = None
    try:
        conn = signal_journal.connect_readonly()
        return {"ok": True, **signal_journal.stage_snapshot(conn)}
    except Exception:  # absent DB/schema is unknown; do not create/migrate it
        return {
            "ok": False,
            "unavailable": True,
            "error": "journal_unavailable",
            "stage": None,
            "read_only": True,
            "evaluated": False,
        }
    finally:
        if conn is not None:
            conn.close()


@app.get("/api/journal/signals")
async def journal_signals(
    tf: str | None = None,
    symbol: str | None = None,
    direction: str | None = None,
    source: str | None = None,
    origin: str | None = None,
    days: int = Query(90, ge=1, le=3650),
    limit: int = Query(200, ge=1, le=2000),
    offset: int = Query(0, ge=0),
):
    conn = signal_journal.connect()
    try:
        rows = signal_journal.fetch_signals(
            conn,
            tf=tf,
            symbol=symbol,
            direction=direction,
            source=source,
            origin=origin,
            since=int(time.time()) - days * 86400,
            limit=limit,
            offset=offset,
        )
        return {
            "count": len(rows),
            "signals": [{**dict(r), "features": json.loads(r["features"] or "{}")} for r in rows],
            **provenance(),
        }
    finally:
        conn.close()


@app.get("/api/journal/msi")
async def journal_msi(
    window_days: int = Query(30, ge=7, le=365),
    baseline_days: int = Query(180, ge=30, le=3650),
    min_samples: int = Query(20, ge=5, le=500),
):
    """Model Signal Integrity — realized IC vs the reference (ADR-0012 §2.5)."""
    conn = signal_journal.connect()
    try:
        out = signal_journal.msi(
            conn, window_days=window_days, baseline_days=baseline_days, min_samples=min_samples
        )
        return {**out, **provenance()}
    finally:
        conn.close()


@app.post("/api/journal/msi/baseline", dependencies=[Depends(require_client)])
async def journal_msi_baseline(
    request: Request,
    tf: str = Query("15m", pattern="^(15m|1h|4h|D)$"),
    symbols: int = Query(10, ge=1, le=40),
    bars: int = Query(1200, ge=200, le=3000),
):
    """Measure the score's own IC on history and store it as the reference.

    Deliberately a separate, explicit action: a baseline that silently follows
    the live data would make drift undetectable by construction.
    """
    if not _cached["universe"]:
        await load_universe()
    universe = sorted(
        _cached["universe"],
        key=lambda r: _quote_turnover_usd(r, _cached.get("premium")) or 0,
        reverse=True,
    )
    frames = []
    sources: dict[str, int] = {}
    for u in universe[:symbols]:
        try:
            rows, src = await client.get_candles_ex(u["symbol"], tf, bars)
            CANDLE_WARNINGS.recovered("baseline", u["symbol"], tf)
        except Exception as e:  # one symbol must not kill the baseline
            if isinstance(e, ClientError):
                CANDLE_WARNINGS.warning(log, "baseline", u["symbol"], tf, e)
            else:
                log.warning("baseline: %s unavailable: %s", u["symbol"], e)
            continue
        if not rows:
            continue
        sources[src] = sources.get(src, 0) + 1
        frames.append((u["symbol"], candles_to_df(rows)))

    horizon = signal_journal.bars_for(tf, signal_journal.HORIZONS["H2"])
    result = signal_journal.backtest_ic(frames, horizon)
    payload = {
        **result,
        "symbols_requested": len(universe[:symbols]),
        "symbols_used": len(frames),
        "tf": tf,
        "sources": sources,
        "config_hash": signal_journal.CONFIG_HASH,
        "computed_at": datetime.now(UTC).isoformat(),
        "source": "backtest",
    }
    conn = signal_journal.connect()
    try:
        if result["ic"] is not None:
            signal_journal.set_meta(conn, "msi_baseline", payload)
        audit_id = audit(
            "journal.msi_baseline",
            detail={"tf": tf, "ic": result["ic"], "n": result["n"], "sources": sources},
            request=request,
        )
        return {"stored": result["ic"] is not None, "audit_id": audit_id, **payload, **provenance()}
    finally:
        conn.close()


@app.get("/api/journal/signal/{signal_id}")
async def journal_signal_detail(
    signal_id: int,
    context_bars: int = Query(30, ge=0, le=200),
    horizon: str = Query("H2", pattern="^(H1|H2|H3)$"),
):
    """Everything behind one row of the performance table (ADR-0012).

    The UI opens a row to answer "why did this one resolve like that?" — the
    price path from the signal bar to the horizon, with the entry/stop/TP
    levels drawn on it, plus the score components that produced the call.
    """
    conn = signal_journal.connect()
    try:
        row = conn.execute("SELECT * FROM signal_log WHERE id=?", (int(signal_id),)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="signal not found")
        outcomes = {
            o["horizon_key"]: dict(o)
            for o in conn.execute(
                "SELECT * FROM signal_outcomes WHERE signal_id=?", (int(signal_id),)
            )
        }
    finally:
        conn.close()

    try:
        features = json.loads(row["features"] or "{}")
    except (ValueError, TypeError):
        features = {}

    candles: list[dict] = []
    candle_source = "unavailable"
    try:
        candles, candle_source = await client.get_candles_ex(row["symbol"], row["timeframe"], 1200)
    except Exception as e:  # the detail view must still render
        log.warning("detail: candles for %s unavailable: %s", row["symbol"], e)

    path = signal_journal.signal_path(
        row, candles, row["timeframe"], context_bars=context_bars, horizon_key=horizon
    )
    return {
        "id": row["id"],
        "signal": {
            "ts": row["ts"],
            "symbol": row["symbol"],
            "timeframe": row["timeframe"],
            "direction": row["direction"],
            "composite": row["composite"],
            "ta_score": row["ta_score"],
            "fa_score": row["fa_score"],
            "liquidity_score": row["liquidity_score"],
            "rank_in_cycle": row["rank_in_cycle"],
            "regime": row["regime"],
            "entry": row["entry"],
            "stop": row["stop"],
            "tp1": row["tp1"],
            "tp2": row["tp2"],
            "atr": row["atr"],
            "source": row["source"],
            "origin": row["origin"],
            "config_hash": row["config_hash"],
            "voided_at": row["voided_at"],
            "void_reason": row["void_reason"],
            "components": features.get("components") or {},
            "composite_basis": features.get("composite_basis"),
        },
        "outcomes": outcomes,
        "path": path["bars"],
        "path_reason": path["reason"],
        # The simulator rebuilds its series on every request, anchored to "now",
        # so a re-fetch is not the path that produced the stored outcome.
        # Say so in the payload instead of letting the UI guess.
        "path_usable": candle_source not in ("synthetic", "unavailable"),
        "entry_index": path.get("entry_index"),
        "candle_source": candle_source,
        "horizon": horizon,
        **provenance(),
    }


@app.get("/api/journal/export")
async def journal_export(
    format: str = Query("csv", pattern="^(csv|json)$"),
    tf: str | None = Query(None, pattern="^(15m|1h|4h|D)$"),
    days: int = Query(0, ge=0, le=3650),
    origin: str | None = Query(None, pattern="^(live|backfill)$"),
    source: str | None = None,
):
    """Full journal export (ADR-0012 §2.6). Never paginated.

    One row per prediction with all three horizons joined in, so the file can
    be analysed without re-deriving anything from the database.
    """
    since = int(time.time()) - days * 86400 if days else None
    conn = signal_journal.connect()
    try:
        rows = signal_journal.export_rows(conn, tf=tf, since=since, source=source, origin=origin)
    finally:
        conn.close()

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%MZ")
    if format == "json":
        body = json.dumps(
            {
                "generated_at": int(time.time()),
                "filters": {"tf": tf, "days": days or None, "origin": origin, "source": source},
                "rows": len(rows),
                "config_hash": signal_journal.CONFIG_HASH,
                "data": rows,
            },
            ensure_ascii=False,
            indent=1,
        )
        media, ext = "application/json; charset=utf-8", "json"
    else:
        body = signal_journal.export_csv(rows)
        media, ext = "text/csv; charset=utf-8", "csv"

    return Response(
        content=body,
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="nobi-journal-{stamp}.{ext}"',
            "X-Rows": str(len(rows)),
            "Cache-Control": "no-store",
        },
    )


def _innermost(exc: BaseException) -> BaseException:
    """The exception a human wrote, out of any ExceptionGroup around it.

    Middleware run in a task group re-raise the original error wrapped in an
    `ExceptionGroup`. Logging the group buries the one line that matters
    ("deliberate failure ...") under ~4 KB of wrapper frames and the 4000-char
    truncation then cuts it off — the error log would show a 500 with no reason.
    """
    seen = 0
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions and seen < 10:
        exc = exc.exceptions[0]
        seen += 1
    return exc


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    """Record every unhandled exception, then answer with a JSON error.

    Without this the browser gets a generic 500 and the traceback exists only
    in the server's stdout — unreachable from the dashboard, which is exactly
    where someone notices the problem.
    """
    leaf = _innermost(exc)
    row = errorlog.capture(
        level="critical",
        source="http.unhandled",
        exc=leaf,
        # The message carries the cause, because the traceback is truncated and
        # the list view shows the message first.
        message=f"{request.method} {request.url.path} failed: {type(leaf).__name__}: {leaf}",
        context={
            "path": request.url.path,
            "method": request.method,
            "query": str(request.url.query)[:300],
        },
        client=(request.client.host if request.client else None),
    )
    # The message is stored (scrubbed) for the owner in /api/errors. Returning
    # it here leaked internal paths, SQL and exception text to every caller.
    # The log_id is enough to find the row without describing the internals.
    return JSONResponse(
        status_code=500, content={"ok": False, "error": "internal", "log_id": row.get("id")}
    )


@app.get("/api/errors", dependencies=[Depends(install_api.require_owner)])
async def errors_index(
    limit: int = Query(100, ge=1, le=500),
    level: str | None = Query(None, pattern="^(debug|info|warning|error|critical)$"),
    source: str | None = None,
    hours: int = Query(0, ge=0, le=8760),
    q: str | None = Query(None, max_length=120),
):
    """Newest first. `hours=0` means no time filter."""
    since = int(time.time()) - hours * 3600 if hours else None
    payload = errorlog.snapshot(limit=limit, level=level, source=source, since=since, q=q)
    payload["filters"]["hours"] = hours
    return payload


@app.post("/api/errors", dependencies=[Depends(require_client)])
async def errors_report(payload: dict, request: Request):
    """Errors raised in the browser: uncaught exceptions and failed fetches.

    The dashboard is the only thing that sees a broken chart or a rejected
    order; without this channel those failures never leave the user's tab.
    """
    msg = str(payload.get("message") or "")[:500]
    if not msg:
        raise HTTPException(status_code=422, detail="message required")
    src = str(payload.get("source") or "js")[:40]
    # The browser already tags its own sources; don't double-prefix them.
    src = src if src.startswith("client") else "client." + src
    row = errorlog.capture(
        level=str(payload.get("level") or "error"),
        source=src,
        message=msg,
        detail=str(payload.get("stack") or "")[:3000] or None,
        context=payload.get("context"),
        client=(request.client.host if request.client else None),
    )
    return {"ok": True, "id": row["id"]}


@app.post("/api/errors/clear", dependencies=[Depends(install_api.require_owner_mutation)])
async def errors_clear(request: Request):
    """Wipe the log. Clearing evidence is itself a control action, so it is
    audited — otherwise "there were no errors" would be unfalsifiable."""
    try:
        removed = errorlog.clear()
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="error log clear failed; evidence retained"
        ) from exc
    audit_id = audit("errors.clear", actor="api", detail={"removed": removed}, request=request)
    return {"ok": True, "removed": removed, "audit_id": audit_id}


@app.post("/api/errors/selftest", dependencies=[Depends(install_api.require_owner_mutation)])
async def errors_selftest(request: Request):
    """Prove the log can write and read back — a log that is silently dead is
    worse than none, because its emptiness looks like health."""
    result = errorlog.self_test()
    audit(
        "errors.selftest",
        actor="owner",
        detail={
            "readable": result.get("readable"),
            "writable": result.get("writable"),
        },
        request=request,
    )
    return result


# ---------------- Diagnostics: "is this process healthy right now?" --------
def _diag_ctx() -> diagnostics.Ctx:
    """Hand the checks the same objects the routes use.

    Built per request rather than cached: the whole point is to observe the
    state *now*, and a snapshot taken at import time would answer a question
    nobody asked.
    """
    broker = get_broker(EQUITY, client, risk)

    def paper_state() -> dict:
        return {"equity": broker.equity, "cash": broker.cash, "positions": dict(broker.positions)}

    def risk_state() -> dict:
        eq, _start = _live_equity()
        return {
            "equity": eq,
            "halted": risk.halted,
            "openHeat": risk.open_heat,
            "caps": {
                "riskPct": risk.effective_risk_pct,
                "baseRiskPct": risk.cfg.risk_pct,
                "riskTier": risk.risk_tier,
                "maxConcurrent": risk.cfg.max_concurrent,
                "maxSingleAssetPct": risk.cfg.max_single_asset_pct,
                "maxHeatPct": risk.cfg.max_heat_pct,
                "minCashPct": risk.cfg.min_cash_pct,
            },
        }

    def ws_state() -> dict:
        st = dict(STREAM_EXECUTOR.status())
        st.setdefault("connected", st.get("transport") == "ws")
        return st

    import settings_view

    return diagnostics.Ctx(
        client=client,
        cached=_cached,
        paper_state=paper_state,
        risk_state=risk_state,
        fx=lambda: _fx("BTCIRT"),
        ws_status=ws_state,
        secrets={s["name"]: bool(s.get("present")) for s in settings_view.secrets()},
    )


@app.get("/api/diagnostics", dependencies=[Depends(install_api.require_owner)])
async def diagnostics_catalogue():
    """What can be checked, before anything has been checked."""
    ok, why = devsuite.available()
    return {"checks": diagnostics.catalogue(), "devsuite": {"available": ok, "reason": why}}


@app.post("/api/diagnostics/run", dependencies=[Depends(install_api.require_owner_mutation)])
async def diagnostics_run(request: Request, body: dict | None = None):
    """Run every check (or the named ones) and return what was observed.

    Synchronous on purpose: the slow checks are three HTTP calls to the
    exchange with a 20s ceiling each, and a run that returned an id would only
    add polling to hide a two-second wait.
    """
    only = (body or {}).get("only") or None
    kinds = (body or {}).get("kinds") or None
    if only is not None and not isinstance(only, list):
        raise HTTPException(status_code=400, detail="`only` must be a list of check ids")
    try:
        result = await diagnostics.run(_diag_ctx(), only=only, kinds=kinds)
        audit(
            "diagnostics.run",
            actor="owner",
            detail={
                "overall": result.get("overall"),
                "checks": len(result.get("results", [])),
            },
            request=request,
        )
        return result
    except KeyError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


# ---------------- Signal intelligence: quality, pipeline, cohorts, reviews --
class SignalReviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tag: str = Field(min_length=1, max_length=32)
    note: str = Field(default="", max_length=1000)


@app.get("/api/signal-intelligence/summary")
async def signal_intelligence_summary(
    days: int = Query(30, ge=1, le=3650),
    symbol: str | None = None,
    timeframe: str | None = None,
    horizon: str = Query("H1", pattern="^H[123]$"),
):
    return signal_intelligence.summary(
        days=days, symbol=symbol, timeframe=timeframe, horizon=horizon
    )


@app.get("/api/signal-intelligence/funnel")
async def signal_intelligence_funnel(days: int = Query(30, ge=1, le=3650)):
    return signal_intelligence.funnel(days=days)


@app.get("/api/signal-intelligence/cohorts")
async def signal_intelligence_cohorts(
    days: int = Query(30, ge=1, le=3650), horizon: str = Query("H1", pattern="^H[123]$")
):
    return {"rows": signal_intelligence.cohorts(days=days, horizon=horizon)}


@app.get("/api/signal-intelligence/signals")
async def signal_intelligence_signals(
    days: int = Query(30, ge=1, le=3650),
    limit: int = Query(100, ge=1, le=500),
    symbol: str | None = None,
    timeframe: str | None = None,
    horizon: str = Query("H1", pattern="^H[123]$"),
):
    return {
        "rows": signal_intelligence.signals(
            days=days, limit=limit, symbol=symbol, timeframe=timeframe, horizon=horizon
        )
    }


@app.get("/api/signal-intelligence/signals/{signal_id}")
async def signal_intelligence_detail(signal_id: int):
    result = signal_intelligence.detail(signal_id)
    if result is None:
        raise HTTPException(status_code=404, detail="signal not found")
    return result


@app.post("/api/signal-intelligence/signals/{signal_id}/review")
async def signal_intelligence_review(signal_id: int, payload: SignalReviewBody, request: Request):
    user = install_api.require_operator_mutation(request)
    try:
        result = signal_intelligence.review(
            signal_id,
            user_id=user.id,
            username=user.username,
            tag=payload.tag,
            note=payload.note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    audit(
        "signal.review",
        actor=user.username,
        detail={"signal_id": signal_id, "tag": result["tag"]},
        request=request,
    )
    return {"ok": True, "review": result}


# ---------------- Signal Intelligence v1.1 linked evidence ------------------
def _signal_evidence_read(**kwargs):
    try:
        return signal_evidence_view.read(**kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(
            status_code=503, detail="Signal evidence unavailable; schema/data not ready"
        ) from exc


@app.get("/api/v1/signal-intelligence/evidence")
async def signal_intelligence_evidence(
    days: int = Query(30, ge=1, le=3650),
    horizon: str = Query("H1", pattern="^H[123]$"),
    symbol: str | None = None,
    timeframe: str | None = None,
    as_of: int | None = Query(None, gt=0),
    limit: int = Query(100, ge=1, le=500),
    cohort_limit: int = Query(50, ge=1, le=500),
):
    return JSONResponse(
        _signal_evidence_read(
            days=days,
            horizon=horizon,
            symbol=symbol,
            timeframe=timeframe,
            as_of=as_of,
            limit=limit,
            cohort_limit=cohort_limit,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/v1/signal-intelligence/summary")
async def signal_intelligence_v1_summary(
    days: int = Query(30, ge=1, le=3650), horizon: str = Query("H1", pattern="^H[123]$")
):
    return signal_intelligence.linked_summary(days=days, horizon=horizon)


@app.get("/api/v1/signal-intelligence/pipeline")
async def signal_intelligence_v1_pipeline(days: int = Query(30, ge=1, le=3650)):
    return signal_intelligence.linked_pipeline(days=days)


@app.get("/api/v1/signal-intelligence/gate-reasons")
async def signal_intelligence_v1_gate_reasons(
    days: int = Query(30, ge=1, le=3650), mode: str = Query("primary", pattern="^(primary|all)$")
):
    return {"rows": signal_intelligence.gate_reason_counts(days=days, mode=mode)}


@app.get("/api/v1/signal-intelligence/signals")
async def signal_intelligence_v1_signals(
    days: int = Query(30, ge=1, le=3650),
    limit: int = Query(100, ge=1, le=500),
    cursor: str | None = None,
):
    try:
        return signal_intelligence.paged_signals(days=days, limit=limit, cursor=cursor)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/v1/signal-intelligence/export")
async def signal_intelligence_v1_export(
    request: Request,
    days: int = Query(30, ge=1, le=3650),
    format: str = Query("csv", pattern="^(csv|json)$"),
    view: str = Query("legacy", pattern="^(legacy|evidence)$"),
    horizon: str = Query("H1", pattern="^H[123]$"),
    symbol: str | None = None,
    timeframe: str | None = None,
    as_of: int | None = Query(None, gt=0),
):
    session = identity.session_of(request)
    actor = session.user.username if session else "machine-token"
    audit(
        "signal_intelligence.export",
        actor=actor,
        detail=(
            {"days": days, "format": format}
            if view == "legacy"
            else {
                "days": days,
                "format": format,
                "view": view,
                "horizon": horizon,
                "symbol": symbol,
                "timeframe": timeframe,
                "as_of": as_of,
            }
        ),
        request=request,
    )
    if view == "evidence":
        result = _signal_evidence_read(
            days=days,
            horizon=horizon,
            symbol=symbol,
            timeframe=timeframe,
            as_of=as_of,
            export=True,
            limit=signal_evidence_view.EXPORT_LIMIT,
        )
        meta = json.dumps(
            signal_evidence_view.metadata(result), separators=(",", ":"), allow_nan=False
        )
        headers = {
            "Cache-Control": "no-store",
            "X-NBX-Evidence": base64.b64encode(meta.encode()).decode(),
            "Content-Disposition": f"attachment; filename=signal-evidence.{format}",
        }
        if format == "json":
            return JSONResponse(result, headers=headers)
        return Response(
            signal_evidence_view.to_csv(result),
            media_type="text/csv; charset=utf-8",
            headers=headers,
        )
    if format == "json":
        return JSONResponse(
            {"rows": signal_intelligence.export_linked_rows(days=days), "limit": 10_000},
            headers={"Content-Disposition": "attachment; filename=signal-intelligence.json"},
        )
    return Response(
        signal_intelligence.export_linked_csv(days=days),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=signal-intelligence.csv"},
    )


class DriftRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    days: int = Field(default=30, ge=7, le=365)
    horizon: str = Field(default="H1", pattern="^H[123]$")
    config_hash: str | None = Field(default=None, max_length=128)
    cohort_mode: str = Field(
        default="global",
        pattern=r"^(global|config|symbol|timeframe|regime|symbol\+timeframe|timeframe\+regime)$",
    )


class DriftScheduleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    interval_s: int = Field(default=86400)
    window_days: int = Field(default=30, ge=7, le=365)
    horizon: str = Field(default="H1", pattern="^H[123]$")
    cohort_mode: str = Field(
        default="global",
        pattern=r"^(global|config|symbol|timeframe|regime|symbol\+timeframe|timeframe\+regime)$",
    )


class DriftReviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tag: str = Field(min_length=1, max_length=32)
    note: str = Field(default="", max_length=1000)


@app.get("/api/v1/signal-intelligence/drift/latest")
async def signal_drift_latest():
    result = signal_drift.latest()
    if result is None:
        raise HTTPException(status_code=404, detail="no drift run exists")
    return result


@app.get("/api/v1/signal-intelligence/drift/schedule")
async def signal_drift_schedule_get():
    return signal_drift.schedule()


@app.put("/api/v1/signal-intelligence/drift/schedule")
async def signal_drift_schedule_put(payload: DriftScheduleBody, request: Request):
    user = install_api.require_owner_mutation(request)
    try:
        result = signal_drift.update_schedule(
            enabled=payload.enabled,
            interval_s=payload.interval_s,
            window_days=payload.window_days,
            horizon=payload.horizon,
            cohort_mode=payload.cohort_mode,
            actor=user.username,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    audit(
        "signal_intelligence.drift.schedule",
        actor=user.username,
        detail={"enabled": payload.enabled, "interval_s": payload.interval_s},
        request=request,
    )
    return result


@app.get("/api/v1/signal-intelligence/drift/config-inventory")
async def signal_drift_config_inventory(days: int = Query(30, ge=7, le=365)):
    return {"rows": signal_drift.config_inventory(days=days)}


@app.get("/api/v1/signal-intelligence/drift/cohorts")
async def signal_drift_cohorts(
    mode: str = Query("global"),
    days: int = Query(30, ge=7, le=365),
    limit: int = Query(100, ge=1, le=100),
):
    try:
        return signal_drift.cohort_inventory(mode=mode, days=days, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/v1/signal-intelligence/drift/runs")
async def signal_drift_runs(limit: int = Query(50, ge=1, le=200)):
    return {"rows": signal_drift.list_runs(limit=limit)}


@app.get("/api/v1/signal-intelligence/drift/export")
async def signal_drift_export(request: Request, run_id: int = Query(..., ge=1)):
    try:
        body = signal_drift.export_csv(run_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    session = identity.session_of(request)
    actor = session.user.username if session else "machine-token"
    audit(
        "signal_intelligence.drift.export", actor=actor, detail={"run_id": run_id}, request=request
    )
    return Response(
        body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=signal-drift.csv"},
    )


@app.get("/api/v1/signal-intelligence/drift/runs/{run_id}")
async def signal_drift_detail(
    run_id: int, cohort_key: str | None = Query(default=None, max_length=256)
):
    result = signal_drift.detail(run_id, cohort_key=cohort_key)
    if result is None:
        raise HTTPException(status_code=404, detail="drift run not found")
    return result


@app.post("/api/v1/signal-intelligence/drift/run")
async def signal_drift_run(payload: DriftRunBody, request: Request):
    user = install_api.require_operator_mutation(request)
    try:
        result = signal_drift.run(
            days=payload.days,
            horizon=payload.horizon,
            config_hash=payload.config_hash,
            cohort_mode=payload.cohort_mode,
            actor=user.username,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    audit(
        "signal_intelligence.drift.run",
        actor=user.username,
        detail={"days": payload.days, "horizon": payload.horizon},
        request=request,
    )
    return result


@app.post("/api/v1/signal-intelligence/drift/findings/{finding_id}/review")
async def signal_drift_review(finding_id: int, payload: DriftReviewBody, request: Request):
    user = install_api.require_operator_mutation(request)
    try:
        result = signal_drift.review(
            finding_id, user_id=user.id, username=user.username, tag=payload.tag, note=payload.note
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    audit(
        "signal_intelligence.drift.review",
        actor=user.username,
        detail={"finding_id": finding_id, "tag": payload.tag},
        request=request,
    )
    return {"ok": True, "review": result}


# ---------------- Dev suite: "is this checkout correct?" -------------------
@app.get("/api/devsuite", dependencies=[Depends(install_api.require_owner)])
async def devsuite_status():
    return devsuite.status()


@app.post("/api/devsuite/run", dependencies=[Depends(install_api.require_owner_mutation)])
async def devsuite_run(request: Request, body: dict | None = None):
    gates = (body or {}).get("gates") or None
    try:
        run = await devsuite.start(gates)
    except devsuite.Busy as e:
        raise HTTPException(status_code=409, detail={"message": str(e), "run_id": e.run_id}) from e
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    except KeyError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    audit(
        "devsuite.run",
        actor="owner",
        detail={
            "run_id": run.id,
            "gates": list(run.gates),
        },
        request=request,
    )
    return {"run_id": run.id, "state": run.state}


@app.get("/api/devsuite/{run_id}", dependencies=[Depends(install_api.require_owner)])
async def devsuite_get(run_id: str):
    run = devsuite.get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="no such run (the last 10 are kept)")
    return run.as_dict()


@app.get("/api/settings", dependencies=[Depends(install_api.require_owner)])
async def settings_snapshot():
    """Read-only view of what the engine is actually configured to do.

    Every value is read from the module that uses it (see `settings_view`), and
    secrets are reported as presence only. There is no write counterpart on
    purpose: changing weights at runtime would make backtests and live signals
    incomparable, and `config_hash` would stop meaning anything.
    """
    import settings_view

    return {**settings_view.snapshot(upstream=_upstream_snapshot()), **provenance()}


@app.post("/api/settings/telegram/test", dependencies=[Depends(install_api.require_owner_mutation)])
async def settings_telegram_test():
    """Ask Telegram whether the configured bot token is real.

    The token never crosses the wire to the browser: the dashboard asks a
    yes/no question and the server answers it. Nothing is posted to any chat.
    """
    token = os.getenv("NBX_TELEGRAM_TOKEN", "").strip()
    chat = os.getenv("NBX_TELEGRAM_CHAT_ID", "").strip()
    if not token:
        return {
            "has_token": False,
            "token_valid": None,
            "chat_configured": bool(chat),
            "reason": "no-token",
            "sent_message": False,
        }
    import httpx

    from logsafe import quiet_httpx

    try:
        with quiet_httpx():  # getMe URL contains the bot token
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.get(f"https://api.telegram.org/bot{token}/getMe")
        try:
            body = r.json()
        except ValueError:
            body = {}
        ok = r.status_code == 200 and bool(body.get("ok"))
        out: dict = {
            "has_token": True,
            "token_valid": ok,
            "chat_configured": bool(chat),
            "sent_message": False,  # getMe never sends anything
            "http_status": r.status_code,
        }
        if ok:
            bot = body.get("result") or {}
            out["bot_username"] = bot.get("username")
            out["bot_id"] = bot.get("id")
        else:
            # Telegram's own description ("Unauthorized" etc). Never build an
            # error string from the request URL: it contains the token.
            out["error"] = str(body.get("description") or "rejected")[:120]
        return out
    except Exception as exc:  # network / DNS / TLS
        return {
            "has_token": True,
            "token_valid": None,
            "chat_configured": bool(chat),
            "sent_message": False,
            "error": type(exc).__name__,
        }


@app.get("/api/audit", dependencies=[Depends(install_api.require_operator)])
async def audit_events(
    limit: int = Query(50, ge=1, le=500),
    action: str | None = None,
    scope: str | None = None,
    days: int = Query(0, ge=0, le=3650),
):
    """Control actions recorded server-side. Newest first."""
    if scope is None:
        since = int(time.time()) - days * 86400 if days else None
        conn = signal_journal.connect()
        try:
            events = signal_journal.audit_list(conn, limit=limit, action=action, since=since)
            counts = signal_journal.audit_counts(conn)
        finally:
            conn.close()
        return {"events": events, "counts": counts, "n": len(events)}
    clean_action = action.strip() if isinstance(action, str) and action.strip() else None
    if scope is not None and scope not in ("all", "control", "preview"):
        raise HTTPException(status_code=422, detail="invalid audit scope")
    clean_scope = (
        scope.strip().lower()
        if isinstance(scope, str) and scope.strip().lower() in ("all", "control", "preview")
        else None
    )
    if clean_scope == "all":
        clean_scope = None
    since = int(time.time()) - days * 86400 if days else None
    readonly_conn: sqlite3.Connection | None = None
    try:
        readonly_conn = signal_journal.connect_readonly()
        readonly_conn.execute("BEGIN")
        events = signal_journal.audit_list(
            readonly_conn, limit=limit, action=clean_action, scope=clean_scope, since=since
        )
        total = signal_journal.audit_total(
            readonly_conn, action=clean_action, scope=clean_scope, since=since
        )
        counts = signal_journal.audit_counts(readonly_conn)
    except Exception:
        return {
            "ok": False,
            "unavailable": True,
            "error": "audit_unavailable",
            "events": None,
            "counts": None,
            "n": None,
            "total": None,
            "limit": limit,
            "action": clean_action,
            "scope": clean_scope or "all",
            "days": days,
        }
    finally:
        if readonly_conn is not None:
            readonly_conn.close()
    return {
        "ok": True,
        "events": events,
        "counts": counts,
        "n": len(events),
        "total": total,
        "limit": limit,
        "action": clean_action,
        "scope": clean_scope or "all",
        "days": days,
    }


@app.get("/api/notify/status", dependencies=[Depends(install_api.require_operator)])
async def notify_status():
    """Whether Telegram can actually receive anything right now."""
    return {"ok": True, **notify.status()}


class PriceAlertRuleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(min_length=2, max_length=24)
    metric: str = Field(pattern="^(last|premium_pct)$")
    operator: str = Field(pattern="^(above|below)$")
    threshold: float = Field(allow_inf_nan=False)


class PriceAlertStateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


@app.get("/api/alerts/rules", dependencies=[Depends(install_api.require_operator)])
def alert_rules(limit: int = Query(200, ge=1, le=200)):
    conn = price_alerts.connect()
    try:
        rules = price_alerts.list_rules(conn, limit=limit)
        return {"ok": True, "rules": rules, "n": len(rules), "limit": limit}
    finally:
        conn.close()


@app.get("/api/alerts/events", dependencies=[Depends(install_api.require_operator)])
def alert_events(
    limit: int = Query(50, ge=1, le=200),
    rule_id: int | None = Query(default=None, ge=1),
):
    conn = price_alerts.connect()
    try:
        events = price_alerts.list_events(conn, limit=limit, rule_id=rule_id)
        return {"ok": True, "events": events, "n": len(events), "limit": limit,
                "rule_id": rule_id}
    finally:
        conn.close()


@app.post("/api/alerts/rules", status_code=201)
def create_alert_rule(body: PriceAlertRuleBody, request: Request):
    user = install_api.require_operator_mutation(request)
    conn = price_alerts.connect()
    try:
        try:
            rule = price_alerts.create_rule(
                conn, symbol=body.symbol, metric=body.metric, operator=body.operator,
                threshold=body.threshold, actor_user_id=user.id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        conn.close()
    audit_id = audit(
        "price_alert.create", actor=user.username, request=request,
        detail={"rule_id": rule["id"], "symbol": rule["symbol"],
                "metric": rule["metric"], "operator": rule["operator"],
                "threshold": rule["threshold"]},
    )
    return {"ok": True, "rule": rule, "audit_id": audit_id}


@app.patch("/api/alerts/rules/{rule_id}")
def set_alert_rule_state(rule_id: int, body: PriceAlertStateBody, request: Request):
    user = install_api.require_operator_mutation(request)
    conn = price_alerts.connect()
    try:
        rule = price_alerts.set_enabled(conn, rule_id, body.enabled)
    finally:
        conn.close()
    if rule is None:
        raise HTTPException(status_code=404, detail="alert rule not found")
    audit_id = audit(
        "price_alert.enable" if body.enabled else "price_alert.disable",
        actor=user.username, request=request,
        detail={"rule_id": rule_id, "enabled": body.enabled},
    )
    return {"ok": True, "rule": rule, "audit_id": audit_id}


@app.delete("/api/alerts/rules/{rule_id}")
def delete_alert_rule(rule_id: int, request: Request):
    user = install_api.require_operator_mutation(request)
    conn = price_alerts.connect()
    try:
        deleted = price_alerts.delete_rule(conn, rule_id)
    finally:
        conn.close()
    if not deleted:
        raise HTTPException(status_code=404, detail="alert rule not found")
    audit_id = audit(
        "price_alert.delete", actor=user.username, request=request,
        detail={"rule_id": rule_id, "history_retained": True},
    )
    return {"ok": True, "deleted": True, "rule_id": rule_id,
            "history_retained": True, "audit_id": audit_id}


# NOTE: declared before /api/journal/void for readability only — the paths are
# distinct literals, so route order does not matter here.
@app.post("/api/journal/digest", dependencies=[Depends(require_client)])
async def journal_digest_now(
    request: Request, days: int = Query(1, ge=1, le=90), push: bool = Query(True)
):
    """Run the scheduled export immediately (same code path as the timer)."""
    info = await asyncio.to_thread(write_digest_files, days=days)
    audit_id = audit(
        "journal.digest",
        actor="api:manual",
        detail={"rows": info["rows"], "path": info["path"], "days": days},
        request=request,
    )
    tg = await notify.send(signal_journal.digest_text(info)) if push else None
    return {"digest": info, "audit_id": audit_id, "telegram": tg}


@app.post("/api/journal/void", dependencies=[Depends(require_client)])
async def journal_void_now(request: Request, grace_hours: int = Query(12, ge=0, le=720)):
    """Apply the VOID law now (the tick loop also does this every 5 minutes)."""
    universe = [u["symbol"] for u in _cached["universe"]]
    if not universe:
        await load_universe()
        universe = [u["symbol"] for u in _cached["universe"]]
    conn = signal_journal.connect()
    try:
        n = signal_journal.mark_void(conn, universe, grace_s=grace_hours * 3600)
        audit_id = audit(
            "journal.void", detail={"voided": n, "grace_hours": grace_hours}, request=request
        )
        return {"voided": n, "active_symbols": len(universe), "audit_id": audit_id, **provenance()}
    finally:
        conn.close()


@app.post("/api/journal/resolve", dependencies=[Depends(require_client)])
async def journal_resolve_now(
    tf: str = Query("15m", pattern="^(15m|1h|4h|D)$"), symbol: str | None = None
):
    """Resolve horizons on demand (the tick loop also does this every 5 min)."""
    filled = await journal_resolve(tf, [symbol.upper()] if symbol else None)
    return {"resolved": filled, "tf": tf, **provenance()}


@app.post("/api/journal/backfill", dependencies=[Depends(require_client)])
async def journal_backfill(
    request: Request,
    tf: str = Query("15m", pattern="^(15m|1h|4h|D)$"),
    symbols: int = Query(10, ge=1, le=40),
    bars: int = Query(800, ge=200, le=2000),
):
    """Reconstruct historical predictions so the report is not empty on day 1.

    `ta_score_series` is causal, so every row carries exactly the score the
    engine would have produced at that bar. The rows are still tagged
    `origin="backfill"` and are never presented as live history.
    """
    if not _cached["universe"]:
        await load_universe()
    universe = sorted(
        _cached["universe"],
        key=lambda r: _quote_turnover_usd(r, _cached.get("premium")) or 0,
        reverse=True,
    )
    picked = [u["symbol"] for u in universe[:symbols]]
    conn = signal_journal.connect()
    written = resolved = 0
    try:
        for sym in picked:
            try:
                rows, src = await client.get_candles_ex(sym, tf, bars)
            except UpstreamUnavailable as e:
                log.warning("backfill %s skipped: %s", sym, e)
                continue
            if not rows or len(rows) < 120:
                continue
            df = candles_to_df(rows)
            series = ta_score_series(df)
            stamps = signal_journal.epoch_seconds(df["t"])
            batch = []
            for i, snap in enumerate(series):
                if snap is None:
                    continue
                batch.append(
                    signal_journal.make_row(
                        {
                            **snap,
                            "symbol": sym,
                            "tf": tf,
                            "composite": snap["score"],
                            "config_hash": signal_journal.CONFIG_HASH,
                        },
                        int(stamps[i]) + signal_journal.TF_SECONDS.get(tf, 900),
                        origin="backfill",
                        source=src,
                    )
                )
                if len(batch) >= 50:
                    written += signal_journal.insert_rows(conn, batch)
                    batch = []
            written += signal_journal.insert_rows(conn, batch)
            resolved += signal_journal.resolve_symbol(conn, sym, tf, df)
        audit_id = audit(
            "journal.backfill",
            detail={
                "tf": tf,
                "symbols": len(picked),
                "bars": bars,
                "rows_written": written,
                "resolved": resolved,
            },
            request=request,
        )
        return {
            "symbols": len(picked),
            "rows_written": written,
            "outcomes_resolved": resolved,
            "tf": tf,
            "audit_id": audit_id,
            **provenance(),
        }
    finally:
        conn.close()


@app.get("/api/fa/{symbol}")
async def fa(symbol: str):
    """Fundamentals for one symbol.

    `source` here describes the *fundamental* providers, not the exchange. It
    used to be `provenance()`, which reports Nobitex reachability — so this
    endpoint answered `source: "unavailable"` while `fresh: true` and
    `profile: live`, which reads as a contradiction to any API consumer.
    """
    s = _cached["signals"].get(symbol.upper())
    liq = s["liquidity_score"] if s else 50
    prem_raw = _cached.get("premium_pct")
    prem_dev = prem_raw / 100.0 if prem_raw is not None else None
    res = await FA_ENGINE.score(symbol.upper(), usdt_premium_dev=prem_dev, nobil_depth_score=liq)
    # Three states, not two: fetched now, served from the cache, or built from a
    # hard-coded profile. `fresh` alone cannot tell cache from fallback.
    profile = (res.evidence or {}).get("profile")
    if profile == "none":
        # No provider is mapped for this symbol: the score is the neutral default,
        # and calling it `live` made an unmapped coin look measured (ADR-0025).
        source = "no-provider"
    elif profile == "fallback":
        source = "fallback"
    elif profile == "unavailable":
        source = "unavailable"
    elif res.cached:
        source = "cached"
    else:
        source = "live"
    return {
        "symbol": symbol.upper(),
        **res.__dict__,
        "ts": datetime.now(UTC).isoformat(),
        "source": source,
        "profile": profile,
    }


#: 3.3.1 — how old the scan behind an approvable plan may be.
#:
#: The old value was a flat 300 s, justified by "the dashboard polls every two
#: minutes and that poll triggers the rescan". That premise is true for the
#: *human* path only: `/api/signals` refreshes the cache, so an open tab keeps
#: the age under ~150 s. The unattended auto-approval loop that ADR-0024 exists
#: for has no tab, so its only refresher is `NBX_SCAN_LOOP_S`, and that loop is
#: **bar-aligned** (`scan_loop_delay`): with the documented `300` on a `15m`
#: scan the effective cadence is 900 s. A 300 s ceiling against a 900 s cadence
#: refuses every candidate for the last two thirds of every cycle — measured on
#: capoy.ir: 3 996 of 6 344 refusals in 24 h (63 %) were `scan-too-old`, and the
#: 34 % that were `kill-switch-armed` are exactly the fresh third.
#:
#: So the ceiling is now derived from the cadence it actually has to cover:
#: one full scan period + the post-close grace + slack for the scan itself.
#: `NBX_QUEUE_SCAN_MAX_AGE_S` can still raise it by hand; it can never lower it
#: below `SIGNALS_TTL_S` or below the cadence, because a ceiling smaller than
#: the refresh interval is a refusal generator, not a guard.
#
#: The *substance* of the guard is unchanged and does not depend on this number:
#: the candle window (`queue-signal-expired`), the live-mid drift gate
#: (`queue-price-moved`) and the book walk in `place_limit` all still run at
#: submission time. Scan age says "how old is the score", not "how far has the
#: price moved" — the latter is measured live and was never derived from here.
SCAN_AGE_SLACK_S = max(0, int(os.getenv("NBX_SCAN_AGE_SLACK_S", "120")))


def scan_age_ceiling() -> float:
    """Scan-age ceiling in seconds, derived from the configured scan cadence.

    A scan loop that is off (`NBX_SCAN_LOOP_S=0`) contributes no cadence: the
    human path is then refreshed by `/api/signals` itself, which is what the
    flat 300 s was calibrated for, so that stays the floor.
    """
    explicit = 300.0
    raw = os.getenv("NBX_QUEUE_SCAN_MAX_AGE_S")
    if raw is not None and str(raw).strip():
        try:
            value = float(str(raw).strip())
        except ValueError:
            value = 300.0
        if math.isfinite(value) and value > 0:
            explicit = value
    cadence = 0.0
    try:
        every = scan_loop_seconds()
        grace = scan_loop_grace_seconds()
    except ValueError:
        every, grace = 0, SCAN_LOOP_GRACE_DEFAULT_S
    if every:
        step = queue_policy.TF_SECONDS.get(os.getenv("NBX_SCAN_LOOP_TF", "15m") or "15m") or 0
        cadence = float(max(every, step) + grace + SCAN_AGE_SLACK_S)
    return max(float(SIGNALS_TTL_S), explicit, cadence)


QUEUE_SCAN_MAX_AGE_S = scan_age_ceiling()
#: 2.5.2 — how far the market may sit from the plan's entry before the row is
#: locked: 1.5 % or 0.5×ATR, whichever trips first.
QUEUE_DRIFT_PCT = max(0.1, float(os.getenv("NBX_QUEUE_DRIFT_PCT", "1.5")))
QUEUE_DRIFT_ATR = max(0.05, float(os.getenv("NBX_QUEUE_DRIFT_ATR", "0.5")))


async def _queue_drift(symbol: str, signal: dict, broker: Any, mid: Any = None) -> dict:
    """Drift of the current mid from the plan entry (`lastClose`), in % and ATR."""
    if mid is None:
        try:
            mid = await broker._mid_price(symbol)
        except Exception as e:  # unknown mid locks; it never invents a price
            log.info("queue drift: no mid for %s (%s)", symbol, e)
            mid = None
    return queue_policy.price_drift(
        signal.get("lastClose"), mid, (signal.get("risk") or {}).get("atr"),
        pct_limit=QUEUE_DRIFT_PCT, atr_limit=QUEUE_DRIFT_ATR,
    )


def _queue_context(symbol: str, tf: str, side: str = "buy") -> dict:
    """Strict TF and scan provenance, never the chart cache or last-scanned TF."""
    if side != "buy" or EXEC_MODE.mode_for(symbol) != "semi":
        return {"ok": False, "blocked": True, "error": "queue-mode-or-side-changed"}
    snap = (_cached.get("signals_by_tf", {}).get(tf) or {}).get(symbol)
    bar = (_cached.get("signals_bars", {}).get(tf) or {}).get(symbol)
    scanned_at = (_cached.get("signals_ts", {}) or {}).get(tf)
    return queue_policy.describe(symbol, tf, snap, bar, scanned_at=scanned_at, max_scan_age=QUEUE_SCAN_MAX_AGE_S)


def _queue_order_context(body: dict) -> dict:
    proposal = body.get("approval")
    if not isinstance(proposal, dict):
        return {"ok": False, "error": "queue-metadata-required"}
    sym = str(body.get("symbol") or "").upper()
    tf = proposal.get("tf")
    if not isinstance(tf, str):
        return {"ok": False, "error": "queue-timeframe-required"}
    current = _queue_context(sym, tf, str(body.get("side") or "buy").lower())
    if not current.get("ok"):
        return current
    if proposal.get("signal_key") != current["signal_key"]:
        return {"ok": False, "error": "queue-signal-changed"}
    if current.get("stale"):
        # The preview still shows this plan (with its age) so the operator sees
        # why the button is locked; placing on it is refused here and again by
        # the guard just before the fill.
        return {"ok": False, "blocked": True, "error": "queue-signal-stale",
                "scan_age_s": current.get("scan_age_s"), "max_scan_age_s": current.get("max_scan_age_s")}
    # An explicit limit price could turn an old preview into a fabricated fill.
    # `price`/`qty` from a caller are still refused; `limit_price` is a
    # server-generated field (the plan entry the auto-approve loop computed in
    # this tick), so it is not a replay vector — the `signal_key` check above
    # already binds the plan to the current signal.
    if body.get("price") is not None or body.get("qty"):
        return {"ok": False, "error": "queue-quote-sizing-required"}
    if any(body.get(field) is None for field in ("stop", "tp1", "tp2")):
        return {"ok": False, "error": "queue-plan-levels-required"}
    return current


@app.get("/api/risk/plan")
async def risk_plan(
    symbol: str,
    side: str = "buy",
    tf: str = Query("15m", pattern="^(15m|1h|4h|D)$"),
    approval: bool = False,
):
    symbol = symbol.upper()
    s = (
        (_cached.get("signals_by_tf", {}).get(tf) or {}).get(symbol)
        if approval
        else _signal_lookup(symbol, tf)
    )
    if not s:
        await rescan(tf, top=60)
        s = (
            (_cached.get("signals_by_tf", {}).get(tf) or {}).get(symbol)
            if approval
            else _signal_lookup(symbol, tf)
        )
    if not s:
        return {"error": "symbol not loaded"}
    rate = await _fx(symbol)
    if rate is None:
        # `equity_quote = eq * fx if fx else eq` used to answer this by leaving
        # the amount untouched: 100,000 USD of equity read as 100,000 Toman,
        # i.e. ~10,000 USD, and every plan came back ~10× too small with no
        # indication that anything was missing.
        return {
            **upstream_error("risk-plan", "no USDT/IRT rate to size an IRT trade"),
            "symbol": symbol.upper(),
            "side": side,
            "ok": False,
            "error": "no-fx-rate",
            "message": (
                "a Toman order cannot be sized against a dollar balance without the USDT/IRT rate"
            ),
        }
    context = None
    if approval:
        context = _queue_context(symbol, tf, side)
        if not context.get("ok"):
            return context
        # _fx awaited: read the exact signal again before sizing, not a stale
        # local reference from a scan that another request has since replaced.
        s = _cached["signals_by_tf"][tf][symbol]
    eq, _start = _live_equity()
    equity_quote = usd(eq).to_irt(rate).amount
    # Preview: report the plan without reserving heat (a concurrent order must
    # not observe a phantom reservation).
    plan = risk.evaluate(
        symbol.upper(),
        side,
        s["lastClose"],
        s["risk"]["atr"],
        tf,
        equity_quote=equity_quote,
        preview=True,
    )
    execution = None
    if approval and not plan.blocked and plan.size_quote > 0 and s["lastClose"] > 0:
        broker = get_broker(EQUITY, client, risk)
        execution = await broker.execution_preview(
            symbol, side, plan.size_quote / float(s["lastClose"]),
            stop=plan.stop, tp1=plan.tp1, tp2=plan.tp2,
        )
        execution["plan_entry"] = float(s["lastClose"])
    drift = None
    if approval and execution is not None:
        drift = await _queue_drift(symbol, s, broker, mid=execution.get("mid_at_submit"))
    return {
        "symbol": symbol.upper(),
        "side": side,
        **plan.__dict__,
        **({"drift": drift} if drift is not None else {}),
        "quote": "IRT" if symbol.upper().endswith("IRT") else "USDT",
        "fx_rate": rate.toman_per_usdt,
        "fx": rate.to_dict(),
        "equity_quote": round(equity_quote, 2),
        "healthHeat": risk.open_heat,
        **({"approval": context, "execution": execution} if approval else {}),
        **provenance(),
    }


@app.post("/api/risk/whatif")
async def risk_whatif(payload: dict, request: Request):
    """Project one candidate order onto the account, without placing it.

    Answers the question A2 was written for: *if I take this, what happens to
    heat, cash and the caps?* Every gate comes from `risk_engine.preflight`,
    the same function `PaperBroker.place_limit` uses, so the projection cannot
    promise something the broker would reject.

    Nothing here mutates state. If a price or ATR is unavailable the answer is
    `unavailable` — a projection built on a filled-in number would be worse
    than no projection at all.
    """
    body = payload or {}
    sym = (body.get("symbol") or "").upper()
    if not sym:
        return {"ok": False, "error": "symbol required"}
    # Strict side parse: anything that is not buy/long/sell/short used to be
    # silently projected as a *sell* — a wrong answer delivered with confidence.
    raw_side = str(body.get("side") or "buy").lower()
    if raw_side in ("buy", "long"):
        side = "buy"
    elif raw_side in ("sell", "short"):
        side = "sell"
    else:
        return {"ok": False, "symbol": sym,
                "error": f"invalid side {raw_side!r}: expected 'buy' or 'sell'"}
    tf = _tf_or(body.get("tf"), "15m")

    snap = _signal_lookup(sym, tf)
    entry = float(body.get("entry") or 0.0) or float((snap or {}).get("lastClose") or 0.0)
    if entry <= 0:
        return {**upstream_error("whatif", f"no price for {sym}"), "symbol": sym, "ok": False}

    atr = float(((snap or {}).get("risk") or {}).get("atr") or 0.0)
    stop = float(body.get("stop") or 0.0)
    if stop <= 0:
        if atr <= 0:
            return {
                **upstream_error("whatif", f"no ATR for {sym} on {tf}"),
                "symbol": sym,
                "ok": False,
            }
        stop = entry - RISK_K * atr if side == "buy" else entry + RISK_K * atr
    if abs(entry - stop) <= 0:
        return {
            **upstream_error("whatif", "entry equals stop; risk is zero"),
            "symbol": sym,
            "ok": False,
        }

    br = get_broker(EQUITY, client, risk)
    rate = await _fx(sym)
    if rate is None:
        # `or 1.0` here read a 300,000-Toman minimum as 300,000 USD, so the
        # single-asset gate vetoed orders that were perfectly sound.
        return {
            "ok": False,
            "symbol": sym,
            "side": side,
            "blocked": True,
            "blocked_by": "no-fx-rate",
            "error": "no-fx-rate",
            "message": (
                "no USDT/IRT rate: a Toman order cannot be valued against a dollar balance"
            ),
            **provenance(),
        }
    fx = rate.toman_per_usdt
    equity_quote = usd(br.equity).to_irt(rate).amount

    # Size: caller's, else what the risk engine would put on this trade.
    size_quote = float(body.get("size_quote") or 0.0)
    sized_by = "caller"
    if size_quote <= 0:
        plan = risk.evaluate(
            sym,
            side,
            entry,
            abs(entry - stop) / RISK_K,
            tf,
            equity_quote=equity_quote,
            preview=True,
        )
        if plan.blocked:
            # Name the actual gate. Reporting "sizing" for an armed kill switch
            # sends the reader looking at ATR and position maths.
            why = "halted" if "kill-switch-armed" in plan.warnings else "sizing"
            return {
                "ok": False,
                "symbol": sym,
                "side": side,
                "blocked": True,
                "blocked_by": why,
                "detail": plan.warnings,
                "message": (
                    "the kill switch is armed"
                    if why == "halted"
                    else "the risk engine would not size this trade"
                ),
                **provenance(),
            }
        size_quote = plan.size_quote
        sized_by = "risk-engine"
    qty = size_quote / entry
    notional_quote = qty * entry
    fee_quote = notional_quote * PAPER_FEE_PCT

    notional_usd = notional_quote / fx
    fee_usd = fee_quote / fx
    risk_usd = abs(entry - stop) * qty / fx

    open_positions = len([p for p in br.positions.values() if p.state != "CLOSED"])
    pf = preflight(
        equity=br.equity,
        cash=br.cash,
        open_heat=getattr(risk, "open_heat", 0.0),
        open_positions=open_positions,
        concurrent_limit=br.concurrent_limit,
        max_heat_pct=risk.cfg.max_heat_pct,
        min_cash_pct=risk.cfg.min_cash_pct,
        max_single_asset_pct=risk.cfg.max_single_asset_pct,
        risk_pct_cap=risk.effective_risk_pct,
        halted=bool(br.halted or risk.halted),
        notional_usd=notional_usd,
        fee_usd=fee_usd,
        risk_usd=risk_usd,
        # The same two documented exchange rules the broker applies, or the
        # preview promises an order the exchange would refuse.
        min_notional_usd=min_notional_usd(sym, fx),
        market_closed=sym in _cached["closed_markets"],
    )
    out = pf.summary()
    execution = None
    if body.get("execution_preview"):
        execution = await br.execution_preview(
            sym, side, qty,
            stop=stop,
            tp1=float(body["tp1"]) if body.get("tp1") is not None else None,
            tp2=float(body["tp2"]) if body.get("tp2") is not None else None,
        )
        execution["plan_entry"] = entry
    audit(
        "risk.whatif",
        actor="ui",
        detail={"symbol": sym, "side": side, "blocked_by": out["blocked_by"]},
        request=request,
    )
    return {
        "ok": True,
        "symbol": sym,
        "side": side,
        "tf": tf,
        "entry": round(entry, 8),
        "stop": round(stop, 8),
        "stop_pct": round(abs(entry - stop) / entry * 100, 3),
        "size_quote": round(notional_quote, 2),
        "notional_usdt": round(notional_usd, 8),
        "qty": qty,
        "quote": "IRT" if sym.endswith("IRT") else "USDT",
        "sized_by": sized_by,
        "atr_source": "signal" if atr > 0 else "none",
        "projection": out,
        **({"execution": execution} if execution is not None else {}),
        **provenance(),
    }


async def _live_preflight(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    """One risk implementation for what-if and the private dry-run route."""
    return await risk_whatif(payload, request)


# Dry-run may deliberately project onto Paper. Real placement needs a distinct
# exchange-account provider; leaving it unconfigured keeps live fail-closed.
live_api.configure(preflight=_live_preflight, live_preflight=None, audit=audit)


@app.post("/api/portfolio/allocate")
async def portfolio_allocate(payload: dict, request: Request):
    """Split the heat budget across the board's LONG candidates.

    The board can offer eight longs at once. Sizing each as if it were alone
    spends the whole heat budget on what may be one bet, because alts move
    together. This route prices that correlation instead of ignoring it, then
    runs the *same* `preflight` the broker runs on each survivor, so what it
    prints is what the desk can actually place.

    Read-only, like the what-if route: no order, no journal row, no heat.
    """
    body = payload or {}
    tf = _tf_or(body.get("tf"), "15m")
    try:
        lookback = max(60, min(int(body.get("lookback") or 200), 400))
        limit = max(1, min(int(body.get("limit") or 5), 8))
    except (TypeError, ValueError):
        return {"ok": False, "error": "lookback and limit must be integers"}

    br = get_broker(EQUITY, client, risk)
    if br.halted or risk.halted:
        return {
            "ok": False,
            "blocked": True,
            "blocked_by": "halted",
            "message": "the kill switch is armed",
            **provenance(),
        }

    board = _cached.get("signals_by_tf", {}).get(tf) or _cached.get("signals") or {}
    if not board:
        return {
            **upstream_error("portfolio", "no scan has run yet"),
            "ok": False,
            "allocations": [],
        }

    explicit = body.get("symbols")
    if explicit:
        if not isinstance(explicit, list):
            return {"ok": False, "error": "symbols must be a list"}
        selected = [str(x).upper() for x in explicit][:8]
        why_absent = [s for s in selected if s not in board]
        if why_absent:
            return {"ok": False, "error": f"not in the scanned universe: {', '.join(why_absent)}"}
    else:
        longs = [
            (sym, row.get("composite") or 0.0)
            for sym, row in board.items()
            if row.get("direction") == "LONG"
        ]
        selected = [sym for sym, _ in sorted(longs, key=lambda kv: -kv[1])[:limit]]

    if not selected:
        return {
            "ok": False,
            "error": "the board has no LONG candidate to allocate",
            "message": "nothing to allocate; a NEUTRAL board is not a reason to invent trades",
            **provenance(),
        }

    candidates: list[Candidate] = []
    series: dict[str, list[tuple[int, float]]] = {}
    notes: list[dict] = []
    srcs: dict[str, str] = {}
    for sym in selected:
        snap = board.get(sym) or {}
        entry = float(snap.get("lastClose") or 0.0)
        atr = float((snap.get("risk") or {}).get("atr") or 0.0)
        if entry <= 0 or atr <= 0:
            notes.append({"symbol": sym, "reason": "no price or ATR on this timeframe"})
            continue
        stop = entry - RISK_K * atr
        if stop <= 0:
            notes.append({"symbol": sym, "reason": "ATR stop is below zero"})
            continue
        try:
            rows, src = await client.get_candles_ex(sym, tf, lookback)
        except UpstreamUnavailable as e:
            notes.append({"symbol": sym, "reason": f"no candles: {e}"})
            continue
        series[sym] = [
            (int(r["t"]), float(r["c"]))
            for r in rows
            if r.get("c") is not None and float(r["c"]) > 0
        ]
        srcs[sym] = src
        candidates.append(Candidate(sym, entry, stop, float(snap.get("composite") or 0.0)))

    if not candidates:
        return {
            "ok": False,
            "allocations": [],
            "dropped": notes,
            "error": "no candidate had a price, a stop and candles",
            **provenance(),
        }

    returns = symbol_returns(series)

    lim = Limits(
        equity=br.equity,
        cash=br.cash,
        open_heat_pct=float(getattr(risk, "open_heat", 0.0) or 0.0),
        open_positions=len([p for p in br.positions.values() if p.state != "CLOSED"]),
        concurrent_limit=br.concurrent_limit,
        max_heat_pct=risk.cfg.max_heat_pct,
        min_cash_pct=risk.cfg.min_cash_pct,
        max_single_asset_pct=risk.cfg.max_single_asset_pct,
        per_trade_risk_pct=risk.effective_risk_pct,
        fee_pct=PAPER_FEE_PCT,
        halted=bool(br.halted or risk.halted),
        shrinkage=(float(body["shrinkage"]) if body.get("shrinkage") is not None else 0.30),
    )
    pairwise = pairwise_corr_matrix(series, lim.shrinkage)
    res = allocate_portfolio(candidates, returns, lim, pairwise=pairwise)
    res["dropped"] = notes + list(res.get("dropped") or [])

    # USD notional → the pair's own quote currency. A quantity printed in USD
    # on an IRT ticket is off by the exchange rate, which is how an allocator
    # becomes a way to lose money politely.
    for row in res.get("allocations", []):
        rate = await _fx(row["symbol"])
        if rate is None:
            row["quote"] = None
            row["notional_quote"] = None
            row["qty"] = None
            row["error"] = "no-fx-rate"
            continue
        fx = rate.toman_per_usdt
        row["fx"] = round(fx, 4)
        row["quote"] = "IRT" if row["symbol"].endswith("IRT") else "USDT"
        row["notional_quote"] = round(row["notional_usd"] * fx, 2)
        row["qty"] = round(row["notional_usd"] * fx / row["entry"], 10)
        row["stop_pct"] = round(row["stop_pct"] * 100, 3)
    res["totals"]["invested_quote"] = round(
        sum(r["notional_quote"] for r in res.get("allocations", [])), 2
    )

    # `provenance()["source"]` is the exchange status (live/unavailable); the
    # candle origins travel under their own key so the two cannot overwrite
    # each other — the first version of this line did, and the page crashed on
    # a string where it expected a list.
    res.update(
        {
            "tf": tf,
            "lookback": lookback,
            "candles_from": sorted(set(srcs.values())) or ["none"],
            **provenance(),
        }
    )
    audit(
        "portfolio.allocate",
        actor="ui",
        detail={
            "tf": tf,
            "n": len(res.get("allocations", [])),
            "invested_usd": res["totals"]["invested_usd"],
        },
        request=request,
    )
    return res


@app.post("/api/benchmark/relative")
async def benchmark_relative(payload: dict, request: Request):
    """Return, beta, alpha and capture for each symbol against a benchmark.

    Absolute return flatters a desk in a bull market and punishes it in a bear
    one; neither answers "did the signal pick better than the market". This is
    descriptive statistics over the candles both series share — not a forecast,
    and not a portfolio number (weights live in the allocator).

    Read-only. A symbol without enough overlap is dropped with the reason
    instead of being given a beta from twelve bars.
    """
    body = payload or {}
    tf = _tf_or(body.get("tf"), "1h")
    bench = str(body.get("bench") or "BTCIRT").upper()
    try:
        lookback = max(60, min(int(body.get("lookback") or 240), 400))
    except (TypeError, ValueError):
        return {"ok": False, "error": "lookback must be an integer"}

    board = _cached.get("signals_by_tf", {}).get(tf) or _cached.get("signals") or {}
    explicit = body.get("symbols")
    if explicit is not None and not isinstance(explicit, list):
        return {"ok": False, "error": "symbols must be a list"}

    # Two exclusions, both about not comparing things that are the same thing:
    #   * USDT/IRT is a currency pair, not an asset — "alpha vs BTC" for a
    #     stablecoin is noise dressed as performance;
    #   * BTC/USDT against a BTC/IRT benchmark measures the toman/BTC basis, not
    #     BTC's performance.
    # Either stays available when the caller names it explicitly.
    def _base(sym: str) -> str:
        for q in ("IRT", "USDT"):
            if sym.endswith(q):
                return sym[: -len(q)]
        return sym

    STABLE = {"USDTIRT"}

    def _default_ok(sym: str) -> bool:
        return sym != bench and sym not in STABLE and _base(sym) != _base(bench)

    symbols = (
        [str(x).upper() for x in explicit][:12]
        if explicit
        else [sym for sym in (board or {}) if _default_ok(sym)][:12]
    )
    symbols = [sym for sym in symbols if sym != bench]
    if not symbols:
        return {
            "ok": False,
            "error": "no symbol to measure",
            "message": "run a scan first; an empty board has nothing to compare",
        }

    series: dict[str, list[tuple[int, float]]] = {}
    dropped: list[dict] = []
    sources: set[str] = set()
    for sym in [bench, *symbols]:
        try:
            rows, src = await client.get_candles_ex(sym, tf, lookback)
        except UpstreamUnavailable as e:
            dropped.append({"symbol": sym, "reason": f"no candles: {e}"})
            continue
        clean = [
            (int(r["t"]), float(r["c"]))
            for r in rows
            if r.get("c") is not None and float(r["c"]) > 0
        ]
        if len(clean) < BENCH_MIN_OBS + 1:
            dropped.append({"symbol": sym, "reason": f"fewer than {BENCH_MIN_OBS} usable bars"})
            continue
        series[sym] = clean
        sources.add(src)

    if bench not in series:
        return {
            "ok": False,
            "bench": bench,
            "error": f"no usable candles for the benchmark {bench}",
            "dropped": dropped,
            **provenance(),
        }

    _stamps, closes = aligned_closes(series)
    try:
        bench_returns = log_returns(closes[bench])
    except (KeyError, ValueError):
        return {
            "ok": False,
            "bench": bench,
            "error": "the benchmark series is unusable",
            "dropped": dropped,
            **provenance(),
        }

    ppy = PERIODS_PER_YEAR[tf]
    out_rows: list[dict] = []
    for sym in symbols:
        if sym not in closes:
            continue
        try:
            asset_returns = log_returns(closes[sym])
        except ValueError:
            dropped.append({"symbol": sym, "reason": "non-positive close in the series"})
            continue
        stat = relative_to(asset_returns, bench_returns, ppy)
        if stat is None:
            dropped.append({"symbol": sym, "reason": f"fewer than {BENCH_MIN_OBS} shared bars"})
            continue
        snap = (board or {}).get(sym) or {}
        out_rows.append(
            {
                "symbol": sym,
                **{k: (round(v, 4) if isinstance(v, float) else v) for k, v in stat.items()},
                "direction": snap.get("direction"),
                "composite": snap.get("composite"),
            }
        )

    if not out_rows:
        return {
            "ok": False,
            "bench": bench,
            "rows": [],
            "dropped": dropped,
            "error": "no symbol had enough overlapping history",
            "min_obs": BENCH_MIN_OBS,
            **provenance(),
        }

    out_rows.sort(key=lambda r: -(r.get("alpha_annual_pct") or 0))
    return {
        "ok": True,
        "bench": bench,
        "tf": tf,
        "lookback": lookback,
        "periods_per_year": ppy,
        "min_obs": BENCH_MIN_OBS,
        "rows": out_rows,
        "summary": summarise_relative(out_rows),
        "dropped": dropped,
        "candles_from": sorted(sources),
        "note": "descriptive statistics over past bars, not a forecast",
        **provenance(),
    }


def _finite_pos(v: Any) -> float | None:
    try:
        if v is None or isinstance(v, bool):
            return None
        f = float(v)
        return f if math.isfinite(f) and f > 0 else None
    except (TypeError, ValueError):
        return None


def _market_overview_freshness(tf: str, signals_for_tf: dict) -> dict[str, Any]:
    now = time.time()
    uni_ts = _finite_pos(_cached.get("universe_ts"))
    uni_age = round(now - uni_ts, 1) if uni_ts is not None and now >= uni_ts else None
    sig_ts_map = _cached.get("signals_ts")
    sig_ts = _finite_pos(sig_ts_map.get(tf)) if isinstance(sig_ts_map, dict) else None
    sig_age = round(now - sig_ts, 1) if sig_ts is not None and now >= sig_ts else None
    return {
        "universe": {
            "as_of": datetime.fromtimestamp(uni_ts, UTC).isoformat() if uni_ts else None,
            "age_s": uni_age,
            "ttl_s": UNIVERSE_TTL_S,
            "stale": True if uni_age is None else uni_age > UNIVERSE_TTL_S,
        },
        "signals": {
            "tf": tf,
            "available": bool(signals_for_tf),
            "as_of": datetime.fromtimestamp(sig_ts, UTC).isoformat() if sig_ts else None,
            "age_s": sig_age,
            "ttl_s": SIGNALS_TTL_S,
            "stale": (True if sig_age is None else sig_age > SIGNALS_TTL_S)
            if signals_for_tf
            else None,
        },
        "response_generated_at": datetime.now(UTC).isoformat(),
    }


@app.get("/api/market/overview")
async def market_overview_route(tf: str = Query("15m", pattern="^(15m|1h|4h|D)$")):
    """Breadth, dispersion, concentration and the signal mix in one shot.

    Computed from the tickers the scan already holds. Volumes are converted to
    USD first: a toman volume and a dollar volume are not addable, and the IRT
    numbers are ~100,000× larger, so an unconverted sum is wrong by exactly the
    exchange rate.
    """
    rows = [r for r in list(_cached.get("universe") or []) if isinstance(r, dict)]
    by_tf = _cached.get("signals_by_tf")
    tf_Map = by_tf.get(tf) if isinstance(by_tf, dict) else None
    signals_for_tf = tf_Map if isinstance(tf_Map, dict) else {}
    fresh = _market_overview_freshness(tf, signals_for_tf)
    if not rows:
        return {
            **upstream_error("market-overview", "the universe has not loaded"),
            "ok": False,
            "tf": tf,
            "universe_size": 0,
            "reason": "no exchange tickers yet",
            "freshness": fresh,
        }

    usdt_irt = next(
        (
            px
            for r in rows
            if r.get("symbol") == "USDTIRT" and (px := _finite_pos(r.get("last"))) is not None
        ),
        0.0,
    )
    if usdt_irt <= 0:
        return {
            **upstream_error("market-overview", "no USDTIRT rate to convert turnover"),
            "ok": False,
            "tf": tf,
            "universe_size": len(rows),
            "reason": "turnover cannot be mixed without a toman rate",
            "freshness": fresh,
        }

    enriched = []
    for r in rows:
        sym = str(r.get("symbol") or "").upper()
        fx = 1.0 if sym.endswith("USDT") else (usdt_irt if sym.endswith("IRT") else None)
        enriched.append({**r, "fx_usd": fx})

    out = market_overview(
        enriched, signals=signals_for_tf or None, premium_pct=_cached.get("premium_pct")
    )
    uni_as_of = fresh["universe"]["as_of"]
    out["regime"] = {**regime.assess(out), **regime.config()}
    out.update(
        {
            **provenance(),
            "tf": tf,
            "as_of": uni_as_of or fresh["response_generated_at"],
            "as_of_basis": "universe_snapshot"
            if uni_as_of
            else "response_generated_unverified_universe_ts",
            "freshness": fresh,
        }
    )
    return out


def _overview_for_regime() -> dict | None:
    """Plain `market_overview()` of the cached tickers, for the regime gate.

    The same rows and the same FX conversion as `/api/market/overview`, minus
    the freshness/provenance wrapper; returns None when the universe or the
    toman rate is missing, which `regime.assess` reports as `unknown`.
    """
    rows = [r for r in list(_cached.get("universe") or []) if isinstance(r, dict)]
    if not rows:
        return None
    usdt_irt = next(
        (px for r in rows if r.get("symbol") == "USDTIRT" and (px := _finite_pos(r.get("last"))) is not None),
        0.0,
    )
    if usdt_irt <= 0:
        return None
    enriched = []
    for r in rows:
        sym = str(r.get("symbol") or "").upper()
        fx = 1.0 if sym.endswith("USDT") else (usdt_irt if sym.endswith("IRT") else None)
        enriched.append({**r, "fx_usd": fx})
    try:
        ov = market_overview(enriched, premium_pct=_cached.get("premium_pct"))
        # fx-shock input: the toman rate's own 24h move, straight from the
        # USDTIRT ticker. Not part of market_overview() because the panel
        # deliberately excludes the FX pair from breadth.
        fx_row = next((r for r in rows if str(r.get("symbol") or "").upper() == "USDTIRT"), None)
        if isinstance(ov, dict):
            ov["usdt_irt_change_24h"] = regime._num(fx_row.get("change24")) if fx_row else None
        return ov
    except Exception as e:  # the gate must never break a scan
        log.warning("regime overview failed: %s", e)
        return None


def _live_equity() -> tuple[float, float]:
    """(current, starting) equity of the account the gates actually use.

    Sizing a plan from `risk.cfg.equity` — a constant — while every gate runs
    against `broker.equity` meant the two numbers drifted apart with every
    trade: after seven of them the risk page said 100,000 and the account said
    99,976.71, and a plan was sized for money that was no longer there.
    """
    try:
        # The same accessor the order routes use, so a broker injected for a test
        # (or created on first boot) is the one whose money is reported.
        br = get_broker(risk.cfg.equity, client, risk)
        eq = float(getattr(br, "equity", 0) or 0) if br is not None else 0.0
        if eq > 0:
            return eq, float(getattr(br, "start_equity", eq) or eq)
    except Exception:  # no broker yet (first boot, tests)
        pass
    return float(risk.cfg.equity), float(risk.cfg.equity)


@app.get("/api/risk/state")
async def risk_state():
    eq, start = _live_equity()
    rate = await _fx("BTCIRT")
    broker = get_broker(EQUITY, client, risk)
    trigger_state = broker.refresh_risk_triggers()
    return {
        # The same number the preflight compares against, not the constant it
        # started from.
        "equity": eq,
        "start_equity": start,
        "equity_source": "paper-broker" if eq != risk.cfg.equity else "config",
        "equity_quote": "USD",
        # The conversion, done once on the server: the page used to read the
        # premium out of a different object and fall back to 1, which made its
        # own risk percentage wrong by ~100,000×.
        "equity_irt": round(usd(eq).to_irt(rate).amount, 2) if rate else None,
        "fx": rate.to_dict() if rate else None,
        "openHeat": risk.open_heat,
        "heat_basis": "reserved-entry-risk-of-remaining-legs",
        "dailyPnl": risk.daily_pnl,
        "weeklyPnl": risk.weekly_pnl,
        "consecutiveSL": risk.consecutive_sl,
        "halted": risk.halted,
        "triggerReasons": list(risk.trigger_reasons),
        "dailyHaltUntil": risk.daily_halt_until,
        "weeklyHalt": risk.weekly_halt,
        "weeklyHaltAt": risk.weekly_halt_at,
        "consecutiveCooldownUntil": risk.consecutive_cooldown_until,
        "consecutiveFloor": risk.consecutive_floor,
        "riskTier": risk.risk_tier,
        "riskTierMultiplier": risk.risk_tier_multiplier,
        "lastRiskTierDropAt": risk.last_risk_tier_drop_at,
        "effectiveRiskPct": risk.effective_risk_pct,
        "resumedAt": risk.resumed_at,
        "resumeBaselineAt": float(getattr(broker, "risk_resume_baseline_at", 0.0) or 0.0),
        "resumeBaselineMigrated": bool(getattr(broker, "risk_resume_baseline_migrated", False)),
        "riskPolicyVersion": RISK_POLICY_VERSION,
        "reviewNoteRecorded": bool(risk.review_note),
        "reviewedAt": risk.reviewed_at,
        "triggerBasis": trigger_state,
        "caps": {
            "riskPct": risk.effective_risk_pct,
            "baseRiskPct": risk.cfg.risk_pct,
            "riskTier": risk.risk_tier,
            "maxConcurrent": risk.cfg.max_concurrent,
            "maxSingleAssetPct": risk.cfg.max_single_asset_pct,
            "maxHeatPct": risk.cfg.max_heat_pct,
            "minCashPct": risk.cfg.min_cash_pct,
            # Policy, not an account setting: the ticket's R:R warning reads it
            # from here instead of carrying a copy of 1.5.
            "minRR": MIN_RR,
            # The ladder the live plan actually applies. Published for the same
            # reason as `minRR`: a page (or an operator) that wants to compare it
            # with the backtest's best must not keep a private copy.
            "rrLevels": list(risk.cfg.rr_levels),
        },
        **provenance(),
    }


# ---------------- Paper Trading (ADR-0009/0012/0013) ----------------
async def _paper_order_impl(body: dict) -> dict:
    queue_context = None
    if str(body.get("source") or "").upper() == "QUEUE":
        queue_context = _queue_order_context(body)
        if not queue_context.get("ok"):
            # 2.5.2 — leave the refusal in the paper book too (item 7: how many
            # approvals never became orders, by reason). Never raises.
            with contextlib.suppress(Exception):
                get_broker(EQUITY, client, risk).record_refusal(
                    str(body.get("symbol") or "").upper(), str(body.get("side") or "buy").lower(),
                    str(queue_context.get("error") or "queue-refused"),
                    extra={k: queue_context.get(k) for k in ("scan_age_s", "max_scan_age_s") if k in queue_context})
            return queue_context
    side = (body.get("side") or "buy").lower()
    if side not in ("buy", "sell"):
        # Fail closed before any sizing: an unknown side used to fall through
        # to `_execution_price`, which treats anything that is not "buy" as a
        # sell and walks the wrong side of the book before the plan check
        # finally rejects it with an unrelated `execution-plan-invalid`.
        return {"error": f"invalid side {side!r}: expected 'buy' or 'sell'"}
    symbol = (body.get("symbol") or "").upper()
    qty = float(body.get("qty") or 0)
    size = (body.get("size_quote") and float(body["size_quote"])) or None
    if not symbol or (not qty and not size):
        return {"error": "symbol and either qty or size_quote required"}
    if not qty and size:
        # Quote-denominated sizing was documented but silently ignored: callers
        # sending only `size_quote` got an error about `qty`.
        px = (body.get("price") and float(body["price"])) or None
        if px is None:
            cached = (
                (_cached["signals_by_tf"].get(queue_context["tf"]) or {}).get(symbol)
                if queue_context
                else _cached["signals"].get(symbol)
            )
            px = cached["lastClose"] if cached else None
        if not px or px <= 0:
            return {"error": "price required to convert size_quote into qty"}
        qty = size / px
    plan = body.get("risk_plan")
    broker = get_broker(EQUITY, client, risk)
    try:
        if plan:
            # Reserved for the full RiskPlan hand-off (Sprint 2); the broker
            # already enforces the hard guards (halt, concurrency, notional cap).
            log.debug("risk_plan supplied: %s", plan)
        src = (body.get("source") or "SEMI").upper()
        # `limit_price` is the server-generated plan entry the auto-approve loop
        # computed in this tick; it makes the order a *limit* at the plan price
        # rather than a market walk. A caller-supplied `price` is still refused
        # by `_queue_order_context` above — only the server may set this.
        price = (body.get("price") and float(body["price"])) or None
        if price is None and body.get("limit_price") is not None:
            try:
                price = float(body["limit_price"])
            except (TypeError, ValueError):
                price = None
        queue_options: dict[str, Any] = {}
        if queue_context:
            # 2.5.2 — the market must still be where the plan was built. The
            # preview showed this number; placing on a moved price is refused
            # here with the same yardsticks, not silently re-priced.
            sig = (_cached["signals_by_tf"].get(queue_context["tf"]) or {}).get(symbol) or {}
            drift = await _queue_drift(symbol, sig, broker)
            if drift.get("exceeded"):
                with contextlib.suppress(Exception):
                    broker.record_refusal(symbol, side, "queue-price-moved", qty=qty, price=float(drift.get("mid") or 0.0),
                                          extra={"drift_pct": drift.get("drift_pct"), "drift_atr": drift.get("drift_atr"),
                                                 "drift_reason": drift.get("reason")})
                return {"ok": False, "blocked": True, "error": "queue-price-moved", "drift": drift}

            def guard() -> str | None:
                latest = _queue_order_context(body)
                return None if latest.get("ok") else latest["error"]

            queue_options = {
                "approval_guard": guard,
                "client_order_id": queue_policy.order_id(queue_context),
            }
        levels = {
            key: float(body[key]) if body.get(key) is not None else None
            for key in ("stop", "tp1", "tp2")
        }
        pos = await broker.place_limit(
            symbol,
            side,
            qty,
            price,
            levels["stop"],
            levels["tp1"],
            levels["tp2"],
            src,
            **queue_options,
        )
        return {
            "ok": bool(pos),
            "position": pos.__dict__ if pos else None,
            "error": None if pos else (broker.last_error or "rejected"),
            "metrics": broker.metrics(),
            **provenance(),
        }
    except Exception as e:
        log.exception("paper order failed")
        return {"ok": False, "error": str(e), **provenance()}


@app.post("/api/paper/order", dependencies=[Depends(require_client)])
async def paper_order(payload: dict):
    return await _paper_order_impl(payload or {})


def _position_payload(pos) -> dict:
    s = _cached["signals"].get(pos.symbol)
    last = None
    if s and s.get("lastClose"):
        last = float(s["lastClose"])
    if last is None:
        last = float(pos.entry_price)
    pnl_pct = round((last / pos.entry_price - 1) * 100, 2) if pos.entry_price else 0.0
    value_quote = pos.filled_qty * last
    # Same rate the account is marked with, so the position row and the equity
    # KPI cannot disagree about what a position is worth — including about
    # *when* they read it. This used to wrap the cached number in
    # `Rate(as_of=time.time())`, which relabelled a 30-minute-old price as a
    # current one; the dollar figure now disappears with the rate instead.
    _broker = get_broker(EQUITY, client, risk)
    rate = _broker.usdt_irt
    if rate > 0 and (time.time() - float(_broker.usdt_irt_at or 0.0)) > paper_trading.RATE_TTL_S:
        rate = 0.0
    if pos.symbol.endswith("IRT"):
        if rate > 0:
            # `value_quote` is already Toman: the positions were priced at the
            # API boundary. Wrapping it in `from_api` would read Toman as Rial
            # and divide the result by ten again — the same mistake as the
            # original bug, arriving through the helper meant to prevent it.
            value_usd = (
                toman(value_quote)
                .to_usd(
                    Rate(
                        toman_per_usdt=rate,
                        as_of=_broker.usdt_irt_at,
                        source="paper-broker",
                        max_age_s=paper_trading.RATE_TTL_S,
                    )
                )
                .amount
            )
            fx_used = rate
        else:
            # No rate: report the quote-currency value and say the USD figure is
            # unknown, rather than dividing by a missing number.
            value_usd = None
            fx_used = None
    else:
        value_usd = value_quote
        fx_used = 1.0
    return {
        **pos.__dict__,
        "last_price": last,
        "pnl_pct": pnl_pct,
        "value_usd": None if value_usd is None else round(value_usd, 2),
        "value_quote": round(value_quote, 2),
        "fx": fx_used,
    }


def _order_rows(broker, limit: int = 100) -> list[dict]:
    """Read-only projection of retained events; never repair positions/history.

    Entry fill, retained exits and model-reported remaining quantity are distinct.
    Missing entry events stay unknown, even when a position snapshot is available.
    An exit rejection is its own attempt, not the state of its related position.
    """
    pos_by_coid = {
        p.client_order_id: p for p in broker.positions.values() if getattr(p, "client_order_id", "")
    }
    rows: dict[str, dict] = {}
    dangling: dict[tuple[str, str], list[str]] = {}
    for index, ev in enumerate(broker.orders):
        coid = ev.extra.get("clientOrderId") or ""
        if ev.kind == "reject":
            key = f"rej-{index}-{ev.ts:.6f}-{ev.symbol}"
        elif coid:
            key = coid
        elif ev.kind == "submit":
            key = f"ev-{index}-{ev.ts:.6f}-{ev.symbol}"
            dangling.setdefault((ev.symbol, ev.side), []).append(key)
        else:
            waiting = dangling.get((ev.symbol, ev.side))
            key = waiting.pop(0) if waiting else f"ev-{index}-{ev.ts:.6f}-{ev.symbol}"
        row = rows.get(key)
        if row is None:
            row = rows[key] = {
                "clientOrderId": coid or None,
                "symbol": ev.symbol,
                "side": ev.side,
                "type": ev.extra.get("execution") or "unknown",
                "price": float(ev.price) if ev.price else None,
                "amount": float(ev.qty or 0),
                "requested": None,
                "filled": None,
                "entry_filled": None,
                "retained_exit_qty": 0.0,
                "remaining_open": None,
                "fee": None,
                "retained_exit_fees_quote": 0.0,
                "pnl_usd": None,
                "pnl_usd_basis": "retained-exit-events",
                "slip_bps": None,
                "adverse_slip_bps": None,
                "state": "SUBMITTED",
                "position_state": None,
                "reason": None,
                "source": ev.extra.get("source"),
                "opened_at": ev.ts,
                "closed_at": None,
                "close_reason": None,
                "events": [],
                "event_details": [],
                "position_link": "unavailable",
            }
        row["events"].append(ev.kind)
        row["event_details"].append(
            {
                "kind": ev.kind,
                "ts": ev.ts,
                "qty": ev.qty,
                "price": ev.price,
                "fee_quote": ev.extra.get("fee"),
                "pnl_usd": ev.extra.get("pnl"),
                "reason": ev.extra.get("reason"),
            }
        )
        if ev.kind == "submit":
            row["price"] = float(ev.price) if ev.price else None
            row["amount"] = float(ev.qty or 0)
            row["requested"] = (
                float(ev.extra["requested"]) if ev.extra.get("requested") is not None else None
            )
            row["state"] = "SUBMITTED"
            row["mid"] = float(ev.extra.get("mid") or 0)
            row["type"] = ev.extra.get("execution") or row["type"]
        elif ev.kind == "fill":
            row["entry_filled"] = float(row["entry_filled"] or 0) + float(ev.qty or 0)
            row["price"] = float(ev.price) if ev.price else None
            row["fee"] = float(ev.extra["fee"]) if ev.extra.get("fee") is not None else None
            row["state"] = "FILLED"
            mid = float(row.get("mid") or 0)
            if mid > 0 and ev.price:
                row["slip_bps"] = round((float(ev.price) - mid) / mid * 10_000, 2)
                row["adverse_slip_bps"] = row["slip_bps"] * (-1 if ev.side == "sell" else 1)
        elif ev.kind in ("tp1", "partial", "close"):
            row["retained_exit_qty"] += float(ev.qty or 0)
            row["retained_exit_fees_quote"] += float(ev.extra.get("fee") or 0)
            if ev.extra.get("pnl") is not None:
                row["pnl_usd"] = float(row["pnl_usd"] or 0) + float(ev.extra["pnl"])
            row["state"] = "CLOSED" if ev.kind == "close" else "PARTIAL"
            if ev.kind == "close":
                row["closed_at"] = ev.ts
                row["close_reason"] = ev.extra.get("reason")
        elif ev.kind == "reject":
            row["state"] = "REJECTED"
            row["reason"] = ev.extra.get("reason")
            row["rejection"] = {
                k: ev.extra.get(k)
                for k in (
                    "detail",
                    "gate_value",
                    "gate_limit",
                    "stop",
                    "tp1",
                    "tp2",
                    "rr",
                    "min_rr",
                    "risk_pct",
                    "equity_usd",
                    "quote_rate",
                )
            }

    for row in rows.values():
        pos = pos_by_coid.get(row["clientOrderId"] or "")
        if pos is not None:
            row["position_link"] = "clientOrderId"
            row["position_state"] = pos.state
            # Never promote a failed attempt to its associated position's state.
            if row["state"] != "REJECTED":
                row["state"] = pos.state
                row["remaining_open"] = 0.0 if pos.state == "CLOSED" else float(pos.filled_qty)
                row["price"] = float(pos.entry_price)
                row["pnl_usd"] = float(pos.realized_pnl)
                row["pnl_usd_basis"] = "position-snapshot"
                row["closed_at"] = pos.closed_at
                row["close_reason"] = pos.close_reason
                row["type"] = getattr(pos, "execution", None) or row["type"]
                if getattr(pos, "requested_qty", 0) > 0:
                    row["requested"] = float(pos.requested_qty)
        # No arbitrary newest-position match for unlinked legacy rows.
        row["filled"] = row["entry_filled"]
        row["pnl_usd"] = round(row["pnl_usd"], 4) if row["pnl_usd"] is not None else None
        row["record_kind"] = (
            "rejected-attempt"
            if row["state"] == "REJECTED"
            else "entry"
            if "fill" in row["events"] or "submit" in row["events"]
            else "retained-events-only"
        )
        row["opened_at_basis"] = "first-retained-event"
        row["execution"] = row["type"]
        row["opened_at_iso"] = datetime.fromtimestamp(row["opened_at"], UTC).isoformat()
        row["closed_at_iso"] = (
            datetime.fromtimestamp(row["closed_at"], UTC).isoformat() if row["closed_at"] else None
        )
        denom = row["requested"]
        row["filled_pct"] = (
            round(min(100.0, row["entry_filled"] / denom * 100), 1)
            if row["entry_filled"] is not None and denom and denom > 0
            else None
        )
    return sorted(rows.values(), key=lambda row: row["opened_at"], reverse=True)[:limit]


@app.get("/api/paper/orders")
async def paper_orders(limit: int = Query(100, ge=1, le=500)):
    """The order log the Orders page renders: what was asked, what filled."""
    broker = get_broker(EQUITY, client, risk)
    rows = _order_rows(broker, limit)
    counts = {
        "total": len(rows),
        "open": sum(1 for r in rows if r["state"] in ("OPEN", "PARTIAL", "FILLED", "SUBMITTED")),
        "closed": sum(1 for r in rows if r["state"] == "CLOSED"),
        "rejected": sum(1 for r in rows if r["state"] == "REJECTED"),
    }
    return {
        "ok": True,
        "rows": rows,
        "counts": counts,
        "source": "paper-broker",
        "as_of": datetime.now(UTC).isoformat(),
        "coverage": {
            "complete_history": False,
            "persisted_event_limit": 400,
            "row_limit": limit,
            "counts_scope": "returned-rows",
        },
    }


@app.get("/api/paper/positions")
async def paper_positions():
    broker = get_broker(EQUITY, client, risk)
    # Reads must not trade. The background position loop evaluates stops and
    # targets; a Viewer GET only observes the latest persisted state.
    return {
        "positions": [_position_payload(p) for p in broker.positions.values()],
        "metrics": broker.metrics(),
        **provenance(),
    }


@app.get("/api/ws/status")
async def ws_status():
    """Describe the *actual* price feed.

    `transport` is ``ws`` only when a WebSocket handshake succeeded and ticks
    arrived; otherwise it is ``rest-poll`` with its cadence. The legacy field
    names are kept so the existing dashboard keeps working.
    """
    st = STREAM_EXECUTOR.status()
    return {
        **st,
        "market_stats": {
            sym: {
                "latest": st.latest,
                "day_change": st.day_change,
                "closed": st.closed,
                "age_s": round(max(0.0, time.time() - st.updated), 1) if st.updated else None,
                "fresh": st.fresh,
            }
            for sym, st in STREAM_EXECUTOR.markets.items()
        },
        "books": {
            sym: {
                "best_bid": b.best_bid,
                "best_ask": b.best_ask,
                "mid": b.mid,
                "last_update": b.last_update,
                "latency": b.latency_ms,
                "fresh": b.fresh,
            }
            for sym, b in STREAM_EXECUTOR.books.items()
        },
    }


@app.get("/api/paper/metrics")
async def paper_metrics():
    broker = get_broker(EQUITY, client, risk)
    # Pure read: evaluation belongs to tick_once(), not to a read-only role.
    return {
        "metrics": broker.metrics(),
        "curve": [list(x) for x in broker.equity_curve[-200:]],
        "equity_quote": "USD",
        # Non-null only when `load()` had to restore a backup or quarantine a
        # damaged state file. Silence here would mean the account quietly
        # restarted from the configured equity.
        "state_recovery": broker.state_recovery,
        **provenance(),
    }


@app.post("/api/paper/halt", dependencies=[Depends(require_client)])
async def paper_halt(request: Request, flat: bool = Query(False)):
    """Arm the kill switch. Deliberately has no automatic counterpart.

    Every invocation is written to `audit_log` and, when configured, pushed to
    Telegram. The response says which of those actually happened — the UI used
    to claim both unconditionally.
    """
    broker = get_broker(EQUITY, client, risk)
    # Order matters: arm the switch *first*, then close. If the flat came first,
    # a scan landing between the two steps could open a new position into a
    # book that was supposed to be empty.
    broker.halted = True
    risk.halted = True
    risk.manual_halt = True
    risk.trigger_reasons = sorted(set(getattr(risk, "trigger_reasons", []) or []) | {"manual-halt"})
    broker.save()  # the latch must outlive the process

    # `flat` used to be reported and audited but never acted on: an operator was
    # told the book had been flattened while every position stayed open.
    flat_result = await broker.flatten(reason="manual-flat") if flat else None
    opened = sum(1 for p in broker.positions.values() if p.state != "CLOSED")
    log.warning("paper trading halted by API request (flat=%s, closed=%s)",
                flat, (flat_result or {}).get("closed", 0))
    audit_id = audit(
        "paper.halt",
        detail={"flat": flat, "flat_result": flat_result, "open_after": opened},
        request=request,
    )
    if flat_result is None:
        summary = f"open positions {opened}"
    elif flat_result["failed"]:
        summary = (f"flat: closed {flat_result['closed']}/{flat_result['requested']}, "
                   f"{flat_result['failed']} still open")
    else:
        summary = f"flat: closed {flat_result['closed']}/{flat_result['requested']}"
    tg = await notify.send(
        f"🛑 Nobi: kill switch armed\n{summary}\nflat request {flat}\naudit #{audit_id}"
    )
    return {
        "halted": broker.halted,
        "resumed": False,
        "open_positions": opened,
        "flat_requested": bool(flat),
        "flat_result": flat_result,
        "audit_id": audit_id,
        "telegram": tg,
    }


@app.post("/api/paper/resume", dependencies=[Depends(require_client)])
async def paper_resume(request: Request):
    """Explicit, audited reset of the kill switch.

    The UI used to toast "restart required" without offering any way to do it
    from the dashboard; resuming is its own deliberate action.
    """
    broker = get_broker(EQUITY, client, risk)
    was = broker.halted or risk.halted
    try:
        payload = await request.json()
    except (ValueError, json.JSONDecodeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    note = str(payload.get("review_note") or payload.get("reviewNote") or "").strip()
    restore_tier = payload.get("restore_risk_tier", False) is True
    try:
        resumed = risk.resume(note, restore_risk_tier=restore_tier)
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
    broker.halted = False
    broker.last_error = None
    # Snapshot open-leg marks in the same reviewed resume transaction.  Without
    # this baseline the next refresh would count the old unrealized loss again.
    broker.capture_resume_baseline(now_ts=risk.resumed_at)
    broker.save()
    log.warning("paper trading resumed by API request (was halted=%s)", was)
    audit_id = audit("paper.resume", detail={
        "was_halted": was,
        "review_note_recorded": resumed["review_note_recorded"],
        "restore_risk_tier": resumed["risk_tier_restored"],
        "risk_tier": resumed["risk_tier"],
    }, request=request)
    tg = await notify.send(
        f"✅ Nobi: kill switch cleared (was halted={was})\n"
        f"risk windows restart from {datetime.fromtimestamp(risk.resumed_at, UTC).isoformat()}\n"
        f"audit #{audit_id}"
    )
    return {
        "halted": False,
        "resumed": was,
        "resumed_at": datetime.fromtimestamp(risk.resumed_at, UTC).isoformat(),
        "review_note_recorded": resumed["review_note_recorded"],
        "risk_tier": resumed["risk_tier"],
        "effective_risk_pct": resumed["effective_risk_pct"],
        "risk_tier_restored": resumed["risk_tier_restored"],
        "audit_id": audit_id,
        "telegram": tg,
    }


# ---------------- Execution mode: auto / semi / manual ----------------
#: The mode is server state (`exec_mode.EXEC_MODE`), persisted in the journal's
#: KV table. The page reads it back and the executor reads the same object; a
#: chip that only changed a browser variable was a control with no effect, and
#: a hard-coded per-symbol table made the promised per-symbol choice impossible.
_EXEC_LOADED = [False]


def _exec_mode_load() -> None:
    if _EXEC_LOADED[0]:
        return
    if os.getenv("NBX_JOURNAL", "1") == "0":
        _EXEC_LOADED[0] = True
        return
    try:
        conn = signal_journal.connect()
        try:
            EXEC_MODE.load(signal_journal.get_meta(conn, "exec_mode", None))
            _EXEC_LOADED[0] = True
        finally:
            conn.close()
    except Exception as e:  # defaults are a safe fallback
        log.warning("exec mode load failed: %s", e)


def _exec_mode_save() -> None:
    if os.getenv("NBX_JOURNAL", "1") == "0":
        return
    try:
        conn = signal_journal.connect()
        try:
            signal_journal.set_meta(conn, "exec_mode", EXEC_MODE.to_json())
        finally:
            conn.close()
    except Exception as e:  # the in-memory value is still right
        log.warning("exec mode save failed: %s", e)

def _auto_approve_load() -> None:
    if _AUTO_APPROVE_LOADED[0]:
        return
    if os.getenv("NBX_JOURNAL", "1") == "0":
        _AUTO_APPROVE_LOADED[0] = True
        return
    try:
        conn = signal_journal.connect()
        try:
            AUTO_APPROVE.load(signal_journal.get_meta(conn, "auto_approve", None))
            _AUTO_APPROVE_LOADED[0] = True
        finally:
            conn.close()
    except Exception as e:  # defaults are a safe fallback
        log.warning("auto approve load failed: %s", e)


def _auto_approve_save() -> None:
    if os.getenv("NBX_JOURNAL", "1") == "0":
        return
    try:
        conn = signal_journal.connect()
        try:
            signal_journal.set_meta(conn, "auto_approve", AUTO_APPROVE.to_json())
        finally:
            conn.close()
    except Exception as e:  # the in-memory value is still right
        log.warning("auto approve save failed: %s", e)


_AUTO_APPROVE_LOADED = [False]
AUTO_APPROVE_INTERVAL_S = max(5.0, float(os.getenv("NBX_AUTO_APPROVE_INTERVAL_S", "60")))
AUTO_APPROVE_TF = (os.getenv("NBX_AUTO_APPROVE_TF", "15m") or "15m").strip()
AUTO_APPROVE_COOLDOWN_S = max(0.0, float(os.getenv("NBX_AUTO_APPROVE_COOLDOWN_S", "1800")))
# A failed refresh must not become a new exchange request on every 60-second
# tick.  Successful refreshes are driven by cache age; this is only a retry
# throttle for failures/in-flight work.
AUTO_APPROVE_REFRESH_RETRY_S = max(30.0, AUTO_APPROVE_INTERVAL_S)
_AUTO_APPROVE_REFRESH_INFLIGHT: dict[str, asyncio.Task] = {}
_AUTO_APPROVE_REFRESH_ATTEMPTED: dict[str, float] = {}
_AUTO_APPROVE_LAST: dict[str, float] = {}
#: 3.3.1 — while a kill switch is armed the loop cannot place anything, so it
#: records **one** row per this many seconds instead of up to five rows a
#: minute. Production evidence: 2 173 identical `kill-switch-armed` rows in one
#: day, each naming one symbol, for a single global condition.
AUTO_APPROVE_HALT_AUDIT_S = max(0.0, float(os.getenv("NBX_AUTO_APPROVE_HALT_AUDIT_S", "600")))
_AUTO_APPROVE_HALT_AUDIT_AT: dict[str, float] = {}
_AUTO_APPROVE_STATE: dict[str, Any] = {
    "last_tick_at": None,
    "considered": 0,
    "placed": 0,
    "refused": 0,
    "last_error": None,
    "last_symbol": None,
    "last_action": "off",
    #: 3.3.1 — ``last_error`` keeps only the final refusal of the final tick, so a
    #: code that dominated a whole session was invisible while one unlucky symbol
    #: wrote the last sentence (production: 63 % ``scan-too-old`` read as a single
    #: ``queue-signal-expired`` line). Count every code instead. These counters are
    #: process-local and reset on restart, so ``counters_since`` ships with them.
    "refused_by_reason": {},
    "counters_since": None,
}

#: 3.3.5 — one refusal row per (symbol, tf, code, candle), not one per tick.
#: Production evidence (2026-12-29): a single stale candidate wrote 82
#: `queue-signal-expired` rows across 82 minutes, and the 19-minute armed window
#: turned 8 real decisions into 119 journal rows. Counting attempts is not
#: counting signals, and the orders page could not tell the two apart.
REFUSAL_AUDIT_REPEAT_S = max(0.0, float(os.getenv("NBX_REFUSAL_AUDIT_REPEAT_S", "1800")))
#: key → [last audit ts, suppressed repeats]. Process-local, like the counters.
_REFUSAL_AUDIT_SEEN: dict[tuple[str, str, str, int], list[float]] = {}


def _refusal_candle(symbol: str, tf: str) -> int:
    """The candle a refusal belongs to; 0 when the scan has not marked one."""
    try:
        bar = float((_cached.get("signals_bars", {}).get(tf) or {}).get(symbol) or 0.0)
    except (TypeError, ValueError):
        return 0
    return int(bar)


def _audit_refusal_once(action: str, actor: str, symbol: str, tf: str, reason: str,
                        **detail: Any) -> bool:
    """Write a blocked row at most once per candle per code. Returns wrote-or-not.

    The reason string carries live prices, so rows are bucketed on the code that
    precedes ``:`` — the same bucketing `refused_by_reason` uses. Suppression
    loses nothing: how many ticks agreed travels as `suppressed_repeats` on the
    next row that is written.
    """
    code = str(reason or "unknown").split(":", 1)[0][:60]
    key = (symbol.upper(), tf, code, _refusal_candle(symbol, tf))
    now = time.time()
    entry = _REFUSAL_AUDIT_SEEN.get(key)
    if entry is not None and now - entry[0] < REFUSAL_AUDIT_REPEAT_S:
        entry[1] += 1
        return False
    suppressed = 0 if entry is None else int(entry[1])
    _REFUSAL_AUDIT_SEEN[key] = [now, 0]
    if len(_REFUSAL_AUDIT_SEEN) > 512:
        for stale in [k for k, v in _REFUSAL_AUDIT_SEEN.items()
                      if now - v[0] > 2 * REFUSAL_AUDIT_REPEAT_S]:
            _REFUSAL_AUDIT_SEEN.pop(stale, None)
    audit(action, actor=actor, result="blocked",
          detail={"symbol": symbol, "tf": tf, "reason": reason,
                  **({"suppressed_repeats": suppressed} if suppressed else {}), **detail})
    return True


AUTO_INTERVAL_S = max(5.0, float(os.getenv("NBX_AUTO_INTERVAL_S", "60")))
#: After any attempt (placed or refused) a symbol is left alone for this long.
#: Without it a rejected plan is retried every tick, filling the audit with the
#: same sentence and the log with the same warning.
AUTO_COOLDOWN_S = max(0.0, float(os.getenv("NBX_AUTO_COOLDOWN_S", "1800")))
_AUTO_LAST: dict[str, float] = {}
# Counters plus the last rejection: the values are mixed types, so the dict is
# annotated rather than left to be inferred as `dict[str, int | None]`.
_AUTO_STATE: dict[str, Any] = {
    "last_tick_at": None,
    "placed": 0,
    "skipped": 0,
    "rejected": 0,
    "last_error": None,
    "last_symbol": None,
    "last_action": None,
}


def _auto_signal_refusal(symbol: str, tf: str, now: float) -> str | None:
    """Why an automatic order must not use this cached signal, if any.

    A current scan timestamp alone does not make an old candle actionable, and
    a current candle does not make a long-abandoned score current. Both pieces
    of provenance therefore belong to the automatic execution boundary.
    """
    raw_scanned_at = (_cached.get("signals_ts", {}) or {}).get(tf)
    if raw_scanned_at is None:
        return "stale-signals"
    try:
        scanned_at = float(raw_scanned_at)
    except (TypeError, ValueError):
        return "stale-signals"
    scan_age = now - scanned_at
    if not math.isfinite(scan_age) or scan_age < 0 or scan_age > SIGNALS_TTL_S:
        return "stale-signals"
    bar_at = (_cached.get("signals_bars", {}).get(tf) or {}).get(symbol)
    assessment = freshness_block_at(bar_at, tf)
    if assessment.get("stale"):
        return f"stale-candles:{assessment.get('reason') or 'unknown'}"
    return None


def _composite_admissible(snap: Any) -> bool:
    """Queue/auto admission floor (`queue_policy.MIN_COMPOSITE`) on every path.

    The dashboard colors <60 as not-a-candidate and the auto picker already
    preferred >=60, but the server would still approve any finite LONG.
    Fail-closed: a missing or unparsable composite is not admissible.
    """
    raw = (snap or {}).get("composite")
    if raw is None:
        return False
    try:
        score = float(raw)
    except (TypeError, ValueError):
        return False
    return math.isfinite(score) and score >= queue_policy.MIN_COMPOSITE


def _atr_admissible(snap: Any) -> bool:
    """Volatility admission floor (`queue_policy.MIN_ATR_PCT`) on every path.

    The same cost-of-entry filter the queue describe applies, so an automatic
    path cannot admit a LONG the human queue would refuse. Off (0.0) by
    default; when on, a missing/unusable ATR is not admissible — the same
    fail-closed rule as the composite floor.
    """
    floor = queue_policy.MIN_ATR_PCT
    if floor <= 0.0:
        return True
    atr_pct = queue_policy.atr_pct_of(snap)
    return atr_pct is not None and atr_pct >= floor


def _auto_approve_refresh_needed(tf: str, candidates: list[dict]) -> bool:
    """Should a stale cache be refreshed for this auto-approve pass?

    3.3.1 — decided **per candidate**. The old rule was all-or-nothing: one
    candidate whose bar had already expired (or whose provenance read failed)
    returned ``False`` for the whole pass, so the candidates that were merely
    stale never got their refresh either and the tick refused all five. One bad
    symbol could starve the queue.

    The design boundary is unchanged, and is now enforced per candidate:
    an expired bar by itself is **not** a reason to rescan (a rescan must never
    move an expired approval back into the eligible window; the next bar comes
    from the scan loop), an unreadable provenance is skipped rather than
    treated as permission, and an expired candidate is ignored *here* — the
    order loop still refuses it with its own fail-closed reason.
    """
    if not candidates:
        return False
    bars = (_cached.get("signals_bars", {}) or {}).get(tf) or {}
    if not isinstance(bars, dict) or not bars:
        return False
    for snap in candidates:
        sym = str((snap or {}).get("symbol") or "").upper()
        if not sym or sym not in bars or bars.get(sym) is None:
            continue
        try:
            current = _queue_context(sym, tf, "buy")
        except Exception:
            # A broken provenance read is not a reason to go to the exchange.
            continue
        if not current.get("ok"):
            # queue-signal-expired and friends stay fail-closed and do not
            # argue for a refresh on their own; see the docstring.
            continue
        age = current.get("scan_age_s")
        if current.get("stale"):
            return True
        if not isinstance(age, (int, float)) or not math.isfinite(age):
            return True
        if age < 0 or age > QUEUE_SCAN_MAX_AGE_S:
            return True
    return False


async def _refresh_auto_approve_signals(
    tf: str, candidates: list[dict], now: float,
) -> str:
    """Refresh stale auto-approve input, coalescing concurrent callers.

    The returned status is diagnostic only.  The caller always re-reads the
    cache and runs the ordinary queue/risk gates afterwards; a refresh never
    bypasses those gates.  Failed refreshes are throttled so a broken upstream
    cannot turn every automatic tick into another exchange request.
    """
    if not _auto_approve_refresh_needed(tf, candidates):
        return "not-needed"

    existing = _AUTO_APPROVE_REFRESH_INFLIGHT.get(tf)
    if existing is not None and not existing.done():
        # Do not cancel a shared refresh when one caller goes away.
        await asyncio.shield(existing)
        return "coalesced"

    last = _AUTO_APPROVE_REFRESH_ATTEMPTED.get(tf)
    if last is not None and 0 <= now - last < AUTO_APPROVE_REFRESH_RETRY_S:
        return "throttled"
    _AUTO_APPROVE_REFRESH_ATTEMPTED[tf] = now

    async def run() -> bool:
        try:
            await rescan(tf)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("auto-approve scan refresh failed for %s: %s", tf, exc)
            return False
        return True

    task = asyncio.create_task(run())
    _AUTO_APPROVE_REFRESH_INFLIGHT[tf] = task

    def finished(done_task: asyncio.Task) -> None:
        if _AUTO_APPROVE_REFRESH_INFLIGHT.get(tf) is done_task:
            _AUTO_APPROVE_REFRESH_INFLIGHT.pop(tf, None)

    task.add_done_callback(finished)
    ok = await asyncio.shield(task)
    return "refreshed" if ok else "failed"


async def auto_tick(tf: str = "15m") -> dict:
    """One pass of `auto`: size, gate and place one paper order per symbol.

    Everything here is the path an approved queue row takes — `risk.evaluate`
    for the sizing, `broker.place_limit` for the ten gates — because an
    "automatic" mode with its own private rules would be a second broker with
    weaker checks. `source="AUTO"` is written into the order events, so the
    orders page says who pulled the trigger.
    """
    _exec_mode_load()
    broker = get_broker(EQUITY, client, risk)
    now = time.time()
    trigger_state = broker.refresh_risk_triggers(now)
    if EXEC_MODE.is_auto_default():
        # Automatic execution may only consider the requested horizon. The
        # latest-scan alias can belong to another timeframe entirely.
        pool = _cached.get("signals_by_tf", {}).get(tf) or {}
        targets = list(pool.keys())
    else:
        targets = EXEC_MODE.auto_symbols()
    out: dict[str, Any] = {
        "considered": 0, "placed": 0, "skipped": 0, "rejected": [],
        "risk_triggers": trigger_state,
    }
    for sym in sorted(set(targets)):
        snap = _signal_lookup(sym, tf)
        out["considered"] += 1
        if not snap:
            out["skipped"] += 1
            out["rejected"].append({"symbol": sym, "reason": "timeframe-unavailable"})
            _audit_refusal_once("paper.order.auto", "auto", sym, tf, "timeframe-unavailable")
            continue
        refusal = _auto_signal_refusal(sym, tf, now)
        if refusal:
            out["skipped"] += 1
            out["rejected"].append({"symbol": sym, "reason": refusal})
            _audit_refusal_once("paper.order.auto", "auto", sym, tf, refusal)
            continue
        if (snap.get("direction") or "").upper() != "LONG":
            out["skipped"] += 1
            continue
        if not _composite_admissible(snap):
            # Below the admission floor: never a candidate. Not audited every
            # tick (a static property would fill the log), but visible in the
            # response and in the journal's `score-low` reason.
            out["skipped"] += 1
            out["rejected"].append({"symbol": sym, "reason": "score-low"})
            continue
        if not _atr_admissible(snap):
            # Volatility admission floor: the stop distance cannot carry the
            # round-trip cost. Same treatment as the composite floor — a
            # structural property, not a per-tick event.
            out["skipped"] += 1
            out["rejected"].append({"symbol": sym, "reason": "atr-low"})
            continue
        if any(
            p.symbol == sym and getattr(p, "state", "OPEN") != "CLOSED"
            for p in broker.positions.values()
        ):
            out["skipped"] += 1  # one position per market
            continue
        if now - _AUTO_LAST.get(sym, 0.0) < AUTO_COOLDOWN_S:
            out["skipped"] += 1
            continue
        entry = float(snap.get("lastClose") or 0.0)
        atr = float((snap.get("risk") or {}).get("atr") or 0.0)
        eq, _start = _live_equity()
        rate = await _fx(sym)
        if rate is None:
            # Same refusal as the plan route: an auto pass without a rate would
            # size the order against a number in the wrong currency.
            out["skipped"] += 1
            out["rejected"].append({"symbol": sym, "reason": "no-fx-rate"})
            _audit_refusal_once("paper.order.auto", "auto", sym, tf, "no-fx-rate")
            continue
        equity_quote = usd(eq).to_irt(rate).amount
        plan = risk.evaluate(sym, "buy", entry, atr, tf, equity_quote=equity_quote, preview=True)
        _AUTO_LAST[sym] = now
        if plan.blocked or not plan.size_quote or not plan.entry:
            reason = ",".join(plan.warnings or []) or "no-size"
            out["skipped"] += 1
            out["rejected"].append({"symbol": sym, "reason": reason})
            audit(
                "paper.order.auto",
                actor="auto",
                result="blocked",
                detail={"symbol": sym, "reason": reason},
            )
            continue
        qty = plan.size_quote / plan.entry
        pos = await broker.place_limit(
            sym, "buy", qty, plan.entry, plan.stop, plan.tp1, plan.tp2, source="AUTO"
        )
        if pos is None:
            out["rejected"].append({"symbol": sym, "reason": broker.last_error or "rejected"})
            audit(
                "paper.order.auto",
                actor="auto",
                result="rejected",
                detail={"symbol": sym, "reason": broker.last_error or "rejected"},
            )
        else:
            out["placed"] += 1
            audit(
                "paper.order.auto",
                actor="auto",
                result="ok",
                detail={
                    "symbol": sym,
                    "qty": round(qty, 8),
                    "entry": plan.entry,
                    "stop": plan.stop,
                    "size_quote": plan.size_quote,
                },
            )
    _AUTO_STATE.update(
        {
            "last_tick_at": now,
            "placed": _AUTO_STATE["placed"] + out["placed"],
            "skipped": _AUTO_STATE["skipped"] + out["skipped"],
            "rejected": _AUTO_STATE["rejected"] + len(out["rejected"]),
            "last_error": (out["rejected"][-1]["reason"] if out["rejected"] else None),
            "last_symbol": (out["rejected"][-1]["symbol"] if out["rejected"] else None),
            "last_action": (
                "placed" if out["placed"] else ("rejected" if out["rejected"] else "idle")
            ),
        }
    )
    return out


async def _auto_loop() -> None:
    """Watch the mode; run a pass when `auto` is on and the interval elapsed.

    The loop is always alive so that switching a symbol to `auto` takes effect
    without a restart, but it does nothing at all while every symbol is
    semi/manual.
    """
    _exec_mode_load()
    while True:
        try:
            active = EXEC_MODE.is_auto_default() or bool(EXEC_MODE.auto_symbols())
            last = _AUTO_STATE.get("last_tick_at") or 0.0
            if active and time.time() - last >= AUTO_INTERVAL_S:
                res = await auto_tick()
                if res["placed"] or res["rejected"]:
                    log.info("auto: placed %d, rejected %d", res["placed"], len(res["rejected"]))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # one bad pass must not kill the loop
            log.warning("auto tick failed: %s", e)
            errorlog.capture(
                source="task.auto-exec", exc=e, message="automatic execution tick failed"
            )
        await asyncio.sleep(min(15.0, AUTO_INTERVAL_S))


async def auto_approve_tick(tf: str = "15m") -> dict:
    """One pass over the approval queue, placing paper orders itself.

    Selection mirrors the desk page: LONG signals for ``tf``, top 5 by
    composite, per-symbol execution mode must still be ``semi`` (the queue
    only ever showed those), and the auto switch must be ON for the symbol.
    Every decision then goes through the exact path the Approve button
    takes — ``_paper_order_impl`` with ``source="QUEUE"`` — so the drift
    guard, the execution-plan guards and the per-candle idempotency key
    apply unchanged. Nothing here bypasses a gate; it only presses the
    button.
    """
    _auto_approve_load()
    broker = get_broker(EQUITY, client, risk)
    now = time.time()
    trigger_state = broker.refresh_risk_triggers(now)
    out: dict[str, Any] = {
        "considered": 0, "placed": 0, "refused": [], "risk_triggers": trigger_state,
        "armed": AUTO_APPROVE.armed(), "tf": tf, "scan_refresh": "off",
    }
    if not AUTO_APPROVE.armed():
        _AUTO_APPROVE_STATE.update({"last_tick_at": now, "last_action": "off"})
        return out
    def select_candidates() -> list[dict]:
        pool = _cached.get("signals_by_tf", {}).get(tf) or {}
        ranked = sorted(
            (r for r in pool.values() if r and str(r.get("direction") or "").upper() == "LONG"),
            key=lambda r: float(r.get("composite") or 0),
            reverse=True,
        )
        return [
            r for r in ranked
            if AUTO_APPROVE.mode_for(str(r.get("symbol") or "")) == "paper"
            and EXEC_MODE.mode_for(str(r.get("symbol") or "")) == "semi"
            and _composite_admissible(r)
            and _atr_admissible(r)
        ][:5]

    candidates = select_candidates()
    broker_risk = getattr(broker, "risk", risk)
    risk_halted = bool(
        getattr(broker, "halted", False)
        or getattr(broker_risk, "halted", False)
        or getattr(risk, "halted", False)
    )
    if risk_halted:
        # A kill switch is not a reason to spend exchange rate budget refreshing
        # prices that cannot be used for an order.
        refresh_status = "risk-halted"
        out["scan_refresh"] = refresh_status
        # 3.3.1 — a kill switch is a *global* condition: no candidate can be
        # placed, so walking the top five and writing one blocked row each is
        # noise, not evidence (2 173 identical rows in one day on capoy.ir).
        # Answer once, throttled, and say what would clear it.
        reasons = list(getattr(risk, "trigger_reasons", []) or [])
        if not reasons:
            reasons = list(getattr(broker_risk, "trigger_reasons", []) or [])
        reason = ",".join(["kill-switch-armed", *reasons])
        top = candidates[0].get("symbol") if candidates else None
        out["refused"].append({"symbol": top, "reason": reason, "global": True})
        last_audit = _AUTO_APPROVE_HALT_AUDIT_AT.get(reason, 0.0)
        if now - last_audit >= AUTO_APPROVE_HALT_AUDIT_S:
            _AUTO_APPROVE_HALT_AUDIT_AT[reason] = now
            cooldown_until = float(getattr(risk, "consecutive_cooldown_until", 0.0) or 0.0)
            audit(
                "paper.order.auto-approve",
                actor="auto-approve",
                result="blocked",
                detail={
                    "tf": tf,
                    "reason": reason,
                    "global": True,
                    "candidates": [str((c or {}).get("symbol") or "") for c in candidates],
                    "cooldown_until": cooldown_until or None,
                    "clears_by": (
                        "cooldown" if cooldown_until and cooldown_until > now else "operator-resume"
                    ),
                    "next_audit_in_s": AUTO_APPROVE_HALT_AUDIT_S,
                },
            )
        _AUTO_APPROVE_STATE.update({
            "last_tick_at": now,
            "last_error": reason,
            "last_symbol": top,
            "last_action": "halted",
        })
        return out
    else:
        try:
            refresh_status = await _refresh_auto_approve_signals(tf, candidates, now)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Refresh is an optimization, never permission to bypass a gate.
            log.warning("auto-approve refresh failed closed for %s: %s", tf, exc)
            refresh_status = "failed"
    out["scan_refresh"] = refresh_status
    if refresh_status in {"refreshed", "coalesced", "failed", "throttled"}:
        # The scan may have taken long enough to cross a bar/scan boundary.
        # Re-read both risk and the cache; never reuse a pre-refresh signal key.
        now = time.time()
        trigger_state = broker.refresh_risk_triggers(now)
        out["risk_triggers"] = trigger_state
        candidates = select_candidates()

    #: 3.3.1 — a stale scan is one global fact about this tick, not five facts
    #: about five symbols. Collected here and written as one audit row after
    #: the loop; the per-symbol reasons still appear in the tick payload.
    stale_blocked: list[dict] = []

    for snap in candidates:
        sym = str(snap.get("symbol") or "").upper()
        out["considered"] += 1

        def refuse(reason: str, _sym: str = sym, write_audit: bool = True,
                   **extra: Any) -> None:
            out["refused"].append({"symbol": _sym, "reason": reason, **extra})
            if not write_audit:
                return
            # 3.3.5 — the tick payload still carries every refusal, the journal
            # carries each one once per candle. One stale candidate used to write
            # a row every 60 s for as long as it stayed in the top five.
            _audit_refusal_once("paper.order.auto-approve", "auto-approve", _sym, tf, reason,
                                **extra)

        # Same gates the row shows, read before touching the order path.
        current = _queue_context(sym, tf, "buy")
        if not current.get("ok"):
            refuse(str(current.get("error") or "queue-context-invalid"))
            continue
        scan_age = current.get("scan_age_s")
        if isinstance(scan_age, (int, float)) and math.isfinite(scan_age):
            scan_age_value = float(scan_age)
        else:
            scan_age_value = None
        if current.get("stale") or (
            scan_age_value is None
            or scan_age_value < 0
            or scan_age_value > QUEUE_SCAN_MAX_AGE_S
        ):
            # Missing/future clocks are stale too; never let a missing age fall
            # through to sizing or the order path. The reason is still in the
            # tick payload; the journal gets one aggregated row below.
            reason = (
                str(current.get("stale_reason") or "scan-too-old")
                if current.get("stale") else "scan-too-old"
            )
            entry = {
                "symbol": sym,
                "reason": reason,
                "scan_age_s": round(scan_age_value, 1) if scan_age_value is not None else None,
            }
            refuse(reason, write_audit=False,
                   scan_age_s=entry["scan_age_s"])
            stale_blocked.append(entry)
            continue
        if now - _AUTO_APPROVE_LAST.get(sym, 0.0) < AUTO_APPROVE_COOLDOWN_S:
            # Same candle, already attempted: the per-candle idempotency key
            # would refuse anyway; stay quiet instead of filling the audit.
            continue
        try:
            has_open = any(
                getattr(p, "symbol", None) == sym and getattr(p, "state", "OPEN") != "CLOSED"
                for p in getattr(broker, "positions", {}).values()
            )
        except Exception:
            has_open = False
        if has_open:
            # One position per market; the broker would refuse too, but the
            # Approve button would have refused silently the same way.
            continue
        entry = _finite_pos_or_none(snap.get("lastClose"))
        atr = _finite_pos_or_none((snap.get("risk") or {}).get("atr"))
        if entry is None or atr is None:
            refuse("queue-signal-values-invalid")
            continue
        active_risk = getattr(broker, "risk", risk)
        active_halted = bool(
            getattr(broker, "halted", False)
            or getattr(active_risk, "halted", False)
            or getattr(risk, "halted", False)
        )
        if active_halted:
            # This is the same latch read by RiskEngine.evaluate, but it is
            # checked before FX/order I/O as well.  Queue freshness/expiry was
            # deliberately evaluated above, so their fail-closed reasons win.
            reasons = list(getattr(active_risk, "trigger_reasons", []) or [])
            if not reasons:
                reasons = list(getattr(risk, "trigger_reasons", []) or [])
            refuse(",".join(["kill-switch-armed", *reasons]))
            continue
        eq, _start = _live_equity()
        rate = await _fx(sym)
        if rate is None:
            refuse("no-fx-rate")
            continue
        equity_quote = usd(eq).to_irt(rate).amount
        plan = risk.evaluate(sym, "buy", entry, atr, tf, equity_quote=equity_quote, preview=True)
        if plan.blocked or not plan.size_quote or not plan.entry:
            refuse(",".join(plan.warnings or []) or "no-size")
            continue
        _AUTO_APPROVE_LAST[sym] = now
        body = {
            "symbol": sym,
            "side": "buy",
            "size_quote": plan.size_quote,
            "stop": plan.stop,
            "tp1": plan.tp1,
            "tp2": plan.tp2,
            # Limit at the plan entry, not a market walk: 61% of the measured
            # round-trip cost is book impact, and a limit at the plan price
            # pays the spread only when the book actually crosses it. The
            # non-fill risk is the trade this decision accepts, and it is
            # measured in the order audit (no-cross / partial fill).
            "limit_price": plan.entry,
            "source": "QUEUE",
            "approval": {"tf": tf, "signal_key": current["signal_key"]},
        }
        resp = await _paper_order_impl(body)
        if resp.get("ok") is True:
            out["placed"] += 1
            audit(
                "paper.order.auto-approve",
                actor="auto-approve",
                result="ok",
                detail={
                    "symbol": sym,
                    "tf": tf,
                    "size_quote": plan.size_quote,
                    "entry": plan.entry,
                    "stop": plan.stop,
                    "tp1": plan.tp1,
                    "tp2": plan.tp2,
                },
            )
        elif resp.get("outcome_unknown") or resp.get("network_error"):
            # Never auto-retry an ambiguous submission — the human path locks
            # the same way. The order may exist; inspect Orders.
            refuse("submission-outcome-unknown")
        else:
            refuse(str(resp.get("error") or "rejected"))
    if stale_blocked:
        # One row for the whole tick: same number of facts, 1/5th of the noise.
        # `ceiling_s` and `scan_refresh` are here because "why was every row
        # stale" is answered by the cadence and by what the refresh attempt
        # returned, not by the symbol name.
        ages = [b["scan_age_s"] for b in stale_blocked if isinstance(b.get("scan_age_s"), (int, float))]
        audit(
            "paper.order.auto-approve",
            actor="auto-approve",
            result="blocked",
            detail={
                "tf": tf,
                "reason": "scan-too-old",
                "global": True,
                "count": len(stale_blocked),
                "symbols": [b["symbol"] for b in stale_blocked],
                "max_scan_age_s": max(ages) if ages else None,
                "ceiling_s": QUEUE_SCAN_MAX_AGE_S,
                "scan_refresh": out["scan_refresh"],
            },
        )
    by_reason = _AUTO_APPROVE_STATE.get("refused_by_reason")
    if not isinstance(by_reason, dict):
        by_reason = {}
    for item in out["refused"]:
        code = item.get("reason") if isinstance(item, dict) else None
        if not isinstance(code, str):
            continue
        code = code.strip()[:120]
        if not code:
            continue
        by_reason[code] = int(by_reason.get(code) or 0) + 1
    # Bounded like every other projection here: a new failure mode must not grow
    # the payload without limit. The heaviest codes survive, which is the question
    # the reader asks.
    if len(by_reason) > 24:
        by_reason = dict(sorted(by_reason.items(), key=lambda kv: kv[1], reverse=True)[:24])
    _AUTO_APPROVE_STATE.update({
        "last_tick_at": now,
        "considered": _AUTO_APPROVE_STATE["considered"] + out["considered"],
        "placed": _AUTO_APPROVE_STATE["placed"] + out["placed"],
        "refused": _AUTO_APPROVE_STATE["refused"] + len(out["refused"]),
        "last_error": (out["refused"][-1]["reason"] if out["refused"] else None),
        "last_symbol": (out["refused"][-1]["symbol"] if out["refused"] else (candidates[0].get("symbol") if out["placed"] else None)),
        "last_action": ("placed" if out["placed"] else ("refused" if out["refused"] else "idle")),
        "refused_by_reason": by_reason,
        "counters_since": _AUTO_APPROVE_STATE.get("counters_since") or now,
    })
    return out


async def _auto_approve_loop() -> None:
    """Keep a pulse; act only while the switch is on.

    The loop is supervised like the mode executor so flipping the toggle takes
    effect without a restart, and it does nothing at all while everything is
    off.
    """
    _auto_approve_load()
    while True:
        try:
            tf = AUTO_APPROVE_TF if AUTO_APPROVE_TF in queue_policy.TF_SECONDS else "15m"
            armed = AUTO_APPROVE.armed()
            last = _AUTO_APPROVE_STATE.get("last_tick_at") or 0.0
            if armed and time.time() - last >= AUTO_APPROVE_INTERVAL_S:
                res = await auto_approve_tick(tf)
                if res["placed"] or res["refused"]:
                    log.info("auto-approve: placed %d, refused %d", res["placed"], len(res["refused"]))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # one bad pass must not kill the loop
            log.warning("auto approve tick failed: %s", e)
            errorlog.capture(
                source="task.auto-approve", exc=e, message="automatic queue approval tick failed"
            )
        await asyncio.sleep(min(15.0, AUTO_APPROVE_INTERVAL_S))


def _finite_pos_or_none(v):
    try:
        x = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return x if math.isfinite(x) and x > 0 else None


def _auto_approve_payload() -> dict:
    tf = AUTO_APPROVE_TF if AUTO_APPROVE_TF in queue_policy.TF_SECONDS else "15m"
    return {
        "default": AUTO_APPROVE.default,
        "symbols": dict(AUTO_APPROVE.symbols),
        "enabled": AUTO_APPROVE.armed(),
        "enabled_at": AUTO_APPROVE.enabled_at,
        "disabled_at": AUTO_APPROVE.disabled_at,
        "tf": tf,
        "interval_s": AUTO_APPROVE_INTERVAL_S,
        "cooldown_s": AUTO_APPROVE_COOLDOWN_S,
        "max_scan_age_s": QUEUE_SCAN_MAX_AGE_S,
        "stats": dict(_AUTO_APPROVE_STATE),
    }


@app.get("/api/auto/approve")
async def auto_approve_get():
    """Is the queue auto-approval armed? Read from the switch it acts on."""
    _auto_approve_load()
    return {"ok": True, **_auto_approve_payload(), **provenance()}


@app.post("/api/auto/approve", dependencies=[Depends(require_client)])
async def auto_approve_set(payload: dict, request: Request):
    """Flip the switch. This is a control with consequences, so it is audited."""
    body = payload or {}
    _auto_approve_load()
    now = time.time()
    try:
        if "symbol" in body and body.get("symbol"):
            sym = str(body["symbol"]).upper()
            m = AUTO_APPROVE.set_symbol(sym, body.get("mode"), now=now)
            _auto_approve_save()
            audit("auto.approve.symbol", detail={"symbol": sym, "mode": m or "inherit"}, request=request)
        elif "mode" in body:
            m = AUTO_APPROVE.set_default(str(body["mode"]), now=now)
            _auto_approve_save()
            audit("auto.approve.default", detail={"default": m}, request=request)
        else:
            return {"ok": False, "error": "mode or symbol required"}
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, **_auto_approve_payload(), **provenance()}


def _exec_mode_payload() -> dict:
    """The mode *and* what the executor has done with it, in one shape.

    Both the GET and the POST answer this payload: after a change the page must
    be able to show the executor's counters without a second request — and the
    counters must be the ones the loop is writing, not a placeholder.
    """
    return {
        **EXEC_MODE.snapshot(),
        "auto": {
            "enabled": EXEC_MODE.is_auto_default() or bool(EXEC_MODE.auto_symbols()),
            "interval_s": AUTO_INTERVAL_S,
            "cooldown_s": AUTO_COOLDOWN_S,
            **_AUTO_STATE,
        },
    }


@app.get("/api/exec/mode")
async def exec_mode_get():
    """What the executor will do, read from the object it acts on."""
    _exec_mode_load()
    return {"ok": True, **_exec_mode_payload(), **provenance()}


@app.post("/api/exec/mode", dependencies=[Depends(require_client)])
async def exec_mode_set(payload: dict, request: Request):
    """Change the mode. This is a control with consequences, so it is audited."""
    body = payload or {}
    _exec_mode_load()
    try:
        if body.get("symbol"):
            sym = str(body["symbol"]).upper()
            mode = EXEC_MODE.set_symbol(sym, body.get("mode"))
            action, detail = "exec.mode.symbol", {"symbol": sym, "mode": mode or "inherit"}
        elif body.get("mode"):
            mode = EXEC_MODE.set_default(str(body["mode"]))
            action, detail = "exec.mode.default", {"default": mode}
        else:
            return {"ok": False, "error": "mode or symbol required"}
    except InvalidMode as e:
        return {"ok": False, "error": str(e)}
    _exec_mode_save()
    audit(action, detail=detail, request=request)
    return {"ok": True, **_exec_mode_payload(), **provenance()}


# ---------------- Reference feed (ADR-0014, 1.0.20) ----------------
# A second venue, for developing outside Iran and for sanity-checking the
# numbers. Read-only, clearly labelled, and never a stand-in for the exchange:
# `/api/backtest/run` turns it into a REFERENCE_DATA verdict that cannot pass.
@app.get("/api/reference/status")
async def reference_status():
    """Is the fallback feed alive, and what does it say BTCUSDT is worth?"""
    try:
        return {"ok": True, **(await reference_feed.status())}
    except Exception as e:  # a status probe must never 500
        log.warning("reference status failed: %s", e)
        return {"ok": False, "reachable": False, "error": str(e)}


@app.get("/api/reference/candles/{symbol}")
async def reference_candles(
    symbol: str, tf: str = "4h", limit: int = 500, toman_per_usdt: float | None = None
):
    """Candles from the reference venue, shaped exactly like the exchange's."""
    try:
        rows, meta = await reference_feed.fetch_candles(
            symbol.upper(),
            tf,
            limit=max(10, min(int(limit), 2000)),
            fx=toman_per_usdt,
        )
    except reference_feed.ReferenceError as e:
        return {"ok": False, "error": e.code, "message": e.message, "meta": e.meta}
    return {
        "ok": True,
        "symbol": symbol.upper(),
        "tf": tf,
        "rows": rows,
        "count": len(rows),
        "reference": meta,
        **provenance(),
    }


@app.get("/api/reference/cross-check")
async def reference_cross_check(symbol: str = "BTCUSDT"):
    """Compare the venue's last price with the reference venue's.

    Inside Iran this is the useful direction: a large, unexplained gap means one
    of the two is stale, mis-scaled, or pointed at the wrong pair — a failing no
    other panel would show, because each feed looks fine on its own.
    """
    out: dict = {"ok": True, "symbol": symbol.upper(), "venue": None, "reference": None}
    try:
        rows, _src = await client.get_candles_ex(symbol.upper(), "15m", 2)
        out["venue"] = rows[-1]["c"] if rows else None
        out["venue_source"] = _src
    except UpstreamUnavailable as e:
        out["venue_error"] = str(e)
    try:
        price, meta = await reference_feed.fetch_price(symbol.upper())
        out["reference"] = price
        out["reference_meta"] = meta
    except reference_feed.ReferenceError as e:
        out["reference_error"] = e.code
        out["reference_message"] = e.message
    if out["venue"] and out["reference"]:
        gap = (out["venue"] / out["reference"] - 1.0) * 100
        out["gap_pct"] = round(gap, 3)
        out["verdict"] = (
            "aligned" if abs(gap) <= 2.0 else "wide" if abs(gap) <= 10.0 else "divergent"
        )
        if out["verdict"] != "aligned":
            out["note"] = (
                "a gap this size is a stale or mis-scaled feed, not an "
                "arbitrage: check both before trusting either"
            )
    return out


def freshness_block(rows: list[dict], tf: str) -> dict:
    """The `freshness` block for a response, degrading instead of raising.

    A card that loses its numbers because the *age check* failed would be the
    worst of both worlds, so a failure to measure becomes a stale block with the
    named code — never an exception bubbling out of an otherwise good answer.
    """
    try:
        return freshness.assess(rows, tf)
    except AdaptiveRefusal as e:  # bad timeframes and timestamps
        return {"stale": True, "reason": e.code, "age_bars": None}
    except Exception as e:  # pragma: no cover - last resort
        return {"stale": True, "reason": type(e).__name__, "age_bars": None}


def volatility_block(rows: list[dict]) -> dict:
    """ATR percentile + its path, or a named refusal — never a broken chart.

    A strip is a *drawing of a measurement*: if the measurement is refused (too few
    bars, a flat window) the answer still has to be an object the page can print,
    with the code that says why. `applied` is false and always will be: nothing here
    feeds the signal engine, it describes what already happened.
    """
    base = {"applied": False, "note": "descriptive statistics over past bars, not a forecast"}
    try:
        df = candles_to_df(rows)
        current = adaptive.atr_percentile(df)
        path = adaptive.atr_percentile_path(df)
        return {
            **base,
            **current,
            **path,
            "regime": adaptive.regime_for(current["percentile"]),
            "cuts": {"calm_max": adaptive.CALM_MAX, "volatile_min": adaptive.VOLATILE_MIN},
        }
    except AdaptiveRefusal as e:
        return {**base, "ok": False, "error": e.code, "message": e.message, **e.meta}
    except Exception as e:  # pragma: no cover - last resort
        return {**base, "ok": False, "error": type(e).__name__, "message": str(e)}


def _toman_per_usdt() -> float | None:
    """The USDT/IRT rate the universe already carries, or None.

    Book depth is quoted in the pair's own currency; a toman figure and a dollar
    figure are not comparable and must not be added, so a missing rate gives
    `None` — and `None` makes the depth gate answer `no-book` for that symbol
    rather than compare tomans to dollars.
    """
    row = next((r for r in (_cached.get("universe") or []) if r.get("symbol") == "USDTIRT"), None)
    try:
        rate = float((row or {}).get("last") or 0.0)
    except (TypeError, ValueError):
        return None
    return rate if rate > 0 else None


@app.get("/api/gates/evidence")
async def gates_evidence(
    tf: str = Query("4h", pattern="^(15m|1h|4h|D)$"),
    horizon: int = Query(gate_ledger.HORIZON_BARS, ge=1, le=50),
):
    """Has any gate earned the right to block? The ledger's own answer (ADR-0022).

    Reads the shadow verdicts that were written at each bar's close, joins them to
    the candles that came *after* — which the ledger could not have known at the
    time — and compares, inside each bar, the rows a gate would have removed with
    the rows that passed. Each gate gets its own verdict and its own sample size;
    `applied` is false everywhere, because evidence is not an instruction.

    Nothing here writes: the ledger is append-only in one direction and this route
    only reads it.
    """
    try:
        conn = gate_ledger.connect()
        try:
            evidence_rows = gate_ledger.rows(conn, tf=tf)
            summary = gate_ledger.counts(conn, tf=tf)
        finally:
            conn.close()
    except Exception as e:
        return {
            **upstream_error("gates", str(e)),
            "applied": False,
            "gates": {},
            "tf": tf,
            "horizon_bars": horizon,
        }

    symbols = sorted({str(r["symbol"]) for r in evidence_rows})[:40]
    frames: dict[str, dict[str, list[float]]] = {}

    async def one(sym: str) -> None:
        try:
            bars, _src = await client.get_candles_ex(sym, tf, 800)
        except Exception:  # one symbol's feed must not fail the answer
            return
        if not bars:
            return
        frames[sym] = {"t": [int(b["t"]) for b in bars], "c": [float(b["c"]) for b in bars]}

    if symbols:
        await asyncio.gather(*(one(s) for s in symbols))

    # One reference row anywhere in this ledger is enough to cap every verdict: the
    # comparison must be made on the exchange's candles or on nothing (ADR-0014).
    source = "reference" if any(r.get("source") == "reference" for r in evidence_rows) else None
    measured = {
        g: gate_ledger.measure(evidence_rows, frames, gate=g, horizon=horizon, source=source)
        for g in gate_ledger.MEASURABLE
    }
    return {
        "ok": True,
        "tf": tf,
        "horizon_bars": horizon,
        "applied": False,
        "gates": measured,
        # ADR-0025 — the coin's own premium, the one fundamental number the
        # exchange itself supplies. Measurement; it has no weight anywhere.
        "pair_premium": pair_premium_block(list((_cached.get("signals") or {}).values())),
        "ledger": summary,
        "symbols_read": len(frames),
        "source": source,
        "note": (
            "each verdict is per gate, on that gate's own sample; no gate changes "
            "the ranking until it is supported here and adopted in an ADR"
        ),
    }


def gate_ledger_summary(max_age_s: float = 30.0) -> dict:
    """How much evidence the shadow ledger holds — the cheap half (ADR-0022).

    Counting rows is a single indexed query, but `/api/signals` is the hottest route
    in the app, so the answer is cached for half a minute. A failure here must
    never break a scan: an unreadable ledger is reported, not propagated.
    """
    cached = _cached.get("gate_ledger_summary")
    if cached and (time.time() - cached[0]) < max_age_s:
        return cached[1]
    try:
        conn = gate_ledger.connect()
        try:
            out = gate_ledger.counts(conn)
            # ADR-0026 — the distribution of the gate inputs, from the same
            # connection and the same 30-second cache. One query, not one per row.
            out["distribution"] = gate_ledger.distributions(conn)
        finally:
            conn.close()
    except Exception as e:  # a ledger problem is not a scan problem
        log.warning("gate ledger unavailable: %s", e)
        out = {
            "gates": {},
            "ready": [],
            "error": str(e),
            "limits": {
                "min_verdicts": gate_ledger.MIN_VERDICTS,
                "min_days": gate_ledger.MIN_DAYS,
                "delta_bp": gate_ledger.DELTA_BP,
                "min_share": gate_ledger.MIN_SHARE,
            },
        }
    _cached["gate_ledger_summary"] = (time.time(), out)
    return out


def _scan_source(ranked: list[dict]) -> str | None:
    """Reference data anywhere in the scan caps every verdict it feeds.

    One simulated row is enough: the ledger does not get to promote a gate on
    candles that were never the exchange's (ADR-0009, ADR-0014).
    """
    sources = {str(r.get("data_source") or "") for r in ranked}
    if "reference" in sources:
        return "reference"
    return "live" if "live" in sources else None


def gate_write(tf: str) -> int:
    """Write this scan's shadow verdicts, one row per symbol per closed bar.

    The bar stamps come from `_cached["signals_bars"]`, which the scan already
    filled for the freshness block: no extra request per symbol just to know when
    its bar closed. Re-running the scan on the same bar writes nothing (the table
    is keyed on the close time), so the sample grows with markets, not with polls.
    """
    if os.getenv("NBX_GATES", "1") == "0":
        return 0
    tf_signals = _cached["signals_by_tf"].get(tf) or _cached["signals"] or {}
    ranked = sorted(tf_signals.values(), key=lambda r: r.get("composite") or 0, reverse=True)
    if not ranked:
        return 0
    block = gates_block(ranked, tf)
    step = signal_journal.TF_SECONDS.get(tf, 900)
    bars = (_cached.get("signals_bars") or {}).get(tf) or {}
    ts_of = {sym: int(t) + step for sym, t in bars.items() if t is not None}
    conn = gate_ledger.connect()
    try:
        n = gate_ledger.record(
            conn, block.get("verdicts") or {}, tf=tf, ts_of=ts_of, source=_scan_source(ranked)
        )
    finally:
        conn.close()
    if n:
        _cached.pop("gate_ledger_summary", None)  # the counts just changed
    return n


#: 2.5.2 — advisory thin-depth label (item 10). p10 of `depth_usd` over scanned
#: rows (pump-chase backfill, 2026-11-08). A label, not a gate.
DEPTH_WARN_USD = max(1.0, float(os.getenv("NBX_DEPTH_WARN_USD", "562")))


def gates_block(ranked: list[dict], tf: str) -> dict:
    """ADR-0022 stage 1 — the gates' verdicts, on rows the ranking already has.

    Every input is something the scan or a book route already produced: the age
    per symbol (1.0.23), the closed-market set, and whatever book was last read.
    Nothing here fetches, nothing here filters, and `applied` is false in the
    block itself so a caller cannot lose that fact.
    """
    per_bar = (_cached.get("signals_bars") or {}).get(tf) or {}
    closed = set(_cached.get("closed_markets") or [])
    books = _cached.get("books") or {}
    now = time.time()
    stale_books = 0
    oldest: float | None = None
    # ADR-0024: a second age, for the books that actually judged something.
    # `oldest_book_s` counts every book in the cache, including the ones dropped
    # two lines later for being too old, so on a real install it printed 499.6 s
    # while the TTL was 300 — a number that contradicted itself. This one is
    # bounded by the TTL by construction, so it can be read at face value.
    oldest_usable: float | None = None
    rows: list[dict] = []
    for snap in ranked:
        sym = str(snap.get("symbol") or "")
        if not sym:
            continue
        bar = per_bar.get(sym)
        age_bars = None
        if bar is not None:
            with suppress(AdaptiveRefusal, TypeError, ValueError):
                age_bars = freshness.assess_bar(bar, tf).get("age_bars")
        book = books.get(sym)
        if book:
            age_s = now - float(book.get("at") or 0)
            oldest = age_s if oldest is None else max(oldest, age_s)
            if age_s > BOOK_GATE_TTL_S:
                # Too old to judge this bar with. Counted, then dropped: a row
                # with no usable book is `no-book`, never `ok`.
                stale_books += 1
                book = None
            else:
                oldest_usable = age_s if oldest_usable is None else max(oldest_usable, age_s)
        rows.append(
            {
                "symbol": sym,
                "age_bars": age_bars,
                "halted": sym in closed,
                "book": (
                    {"spread_bps": book.get("spread_bps"), "depth_usd": book.get("depth_usd")}
                    if book
                    else None
                ),
            }
        )
    out = gates.evaluate(rows)
    # 2.5.2 (item 10) — an *advisory* depth label, separate from the shadow gate
    # (`min_depth_usd` is still None; nothing is applied). The threshold is the
    # p10 of depth over every scanned row in the 2026-11-08 pump-chase backfill
    # (562 USD): below it the H1 R̄ of LONGs was −0.83 vs −0.25 overall. The
    # card and the queue show a yellow label; the gate stays shadow.
    out["depth_warn"] = {"usd": DEPTH_WARN_USD, "applied": False,
                         "basis": "p10(depth_usd) over scanned rows, docs/analysis/pump-chase-backfill-2026-11-08"}
    for _sym, v in (out.get("verdicts") or {}).items():
        d = (v.get("inputs") or {}).get("depth_usd")
        v["depth_thin"] = (d < DEPTH_WARN_USD) if isinstance(d, (int, float)) and math.isfinite(d) else None
    # How much of the list could actually be judged, so the card can say "no book
    # has been read for these yet" instead of implying the market is clean.
    out["inputs"] = {
        "ages": sum(1 for r in rows if r.get("age_bars") is not None),
        "books": sum(1 for r in rows if r.get("book")),
        # Books that exist but are too old to count: without this line a card
        # reading "11 books" cannot tell a fresh scan from a cache left over
        # from an hour ago.
        "stale_books": stale_books,
        "book_gate_ttl_s": BOOK_GATE_TTL_S,
        # Every book in the cache, stale ones included: kept because a consumer
        # already reads it. `oldest_usable_s` is the one to quote (ADR-0024).
        "oldest_book_s": round(oldest, 1) if oldest is not None else None,
        "oldest_usable_s": round(oldest_usable, 1) if oldest_usable is not None else None,
        "closed": len(closed),
        # ADR-0023 S1: what the last pass did — "no book" vs "never asked".
        "prefetch": _cached.get("gate_prefetch"),
    }
    # ADR-0022 stage 2: how much evidence exists so far, per gate. Counting only —
    # this block has never been able to change a verdict, and still cannot.
    out["ledger"] = gate_ledger_summary()
    return out


def scan_freshness_block(
    bars: dict[str, float | None], tf: str, *, now: datetime | None = None
) -> dict:
    """Freshness for a *list* of symbols: the worst one decides (1.0.23).

    1.0.21 measured the newest candle across the whole scan and called that the
    answer. It is the wrong end of the list: one symbol whose feed died three days
    ago sits behind twenty-three healthy ones, the aggregate says "current", and
    its row still carries a score. So the block keeps the same shape the card
    already reads (`stale`, `reason`, `age_bars`, ...) and now describes the worst
    symbol, naming it in `worst`, with `symbols` counting the split.

    A symbol the scan could not read at all is counted in `no_candles` and cannot
    be made "current" by the others either.
    """
    if not bars:
        out = freshness_block_at(None, tf)
        out["symbols"] = {"count": 0, "current": 0, "stale": 0, "no_candles": 0}
        out["worst"] = None
        return out

    # One refused symbol must not refuse the list: its row is the one that needs a
    # warning, and dropping the whole block would take the healthy names with it.
    per: dict[str, dict] = {}
    for sym, ts in bars.items():
        try:
            per[sym] = freshness.assess_bar(ts, tf, now=now)
        except AdaptiveRefusal as e:
            per[sym] = {"stale": True, "reason": e.code, "age_bars": None}
        except Exception as e:  # pragma: no cover - last resort
            per[sym] = {"stale": True, "reason": type(e).__name__, "age_bars": None}

    stale = {sym: r for sym, r in per.items() if r.get("stale")}

    # "Worst" is the oldest bar; a symbol with no usable stamp outranks any age,
    # because an unknown age is not a small one.
    def _rank(item: tuple[str, dict]) -> float:
        age = item[1].get("age_bars")
        return float("inf") if age is None else abs(float(age))

    worst_sym, worst = max(stale.items(), key=_rank) if stale else max(per.items(), key=_rank)
    out = dict(worst)
    out["symbols"] = {
        "count": len(per),
        "current": len(per) - len(stale),
        "stale": len(stale),
        "no_candles": sum(1 for r in per.values() if r.get("reason") == "no-candles"),
    }
    out["worst"] = (
        {"symbol": worst_sym, "age_bars": worst.get("age_bars"), "reason": worst.get("reason")}
        if stale
        else None
    )
    return out


def freshness_block_at(bar_at: float | None, tf: str) -> dict:
    """The same block for a caller that kept only the newest bar stamp.

    Exists so the market scan can report the age of its candles without being
    asked to hold 260 rows per symbol for a number it already computed; the
    arithmetic is `freshness.assess_bar`, i.e. the same rule, not a copy of it.
    """
    try:
        return freshness.assess_bar(bar_at, tf)
    except AdaptiveRefusal as e:
        return {"stale": True, "reason": e.code, "age_bars": None}
    except Exception as e:  # pragma: no cover - last resort
        return {"stale": True, "reason": type(e).__name__, "age_bars": None}


@app.get("/api/adaptive/thresholds/{symbol}")
async def adaptive_thresholds(
    symbol: str,
    tf: str = Query("1h"),
    source: str = Query("nobitex", pattern="^(nobitex|reference)$"),
    limit: int = Query(400, ge=120, le=2000),
    toman_per_usdt: float | None = None,
):
    """What the fixed score thresholds amount to on *this* timeframe.

    `LONG_SCORE_MIN = 68` is one number for every symbol and every timeframe, so
    "the strategy is quiet" and "68 is unreachable at 4h" look the same on the
    dashboard. This measures the difference and recommends a factor. It always
    reports `applied: false`: the number is evidence, not a behaviour change.
    """
    from adaptive import AdaptiveError
    from adaptive import report as adaptive_report

    sym = (symbol or "").upper()
    out: dict = {"ok": True, "symbol": sym, "tf": tf, "candles_source": source}
    try:
        if source == "reference":
            rows, ref_meta = await reference_feed.fetch_candles(
                sym, tf, limit=limit, fx=toman_per_usdt
            )
            out["reference"] = ref_meta
        else:
            rows, _src = await client.get_candles_ex(sym, tf, limit)
    except reference_feed.ReferenceError as e:
        return {**out, "ok": False, "error": e.code, "message": e.message, "meta": e.meta}
    except UpstreamUnavailable as e:
        return {**out, "ok": False, **upstream_error("candles", str(e))}
    try:
        out.update(await asyncio.to_thread(adaptive_report, rows, tf))
    except AdaptiveError as e:
        return {**out, "ok": False, "error": e.code, "message": e.message, "meta": e.meta}
    out["bars"] = len(rows)
    # A measurement describes *now* only if its newest candle is close to the
    # clock. Say so, in bars, instead of letting a three-day-old number wear a
    # present-tense sentence.
    try:
        out["freshness"] = await asyncio.to_thread(freshness.assess, rows, tf)
    except AdaptiveError as e:
        out["freshness"] = {"stale": True, "reason": e.code, "age_bars": None}
    return out


@app.get("/api/adaptive/evidence/{symbol}")
async def adaptive_evidence(
    symbol: str,
    tf: str = Query("1h"),
    source: str = Query("nobitex", pattern="^(nobitex|reference)$"),
    limit: int = Query(900, ge=120, le=2000),
    factor: float | None = Query(None, ge=0.5, le=2.0),
    toman_per_usdt: float | None = None,
):
    """Paired walk-forward: the fixed bar against the measured one.

    `adaptive.py` proposes a factor. This asks the next question in code — would
    the higher bar have been better out-of-sample? — on identical windows, with
    identical costs and one variable. It always reports `applied: false` and
    `promotable: false`: a verdict is evidence for ADR-0021, not a retune. A
    reference feed caps the verdict at `inconclusive` (ADR-0009 / ADR-0014).
    """
    from adaptive import AdaptiveError
    from adaptive_evidence import compare

    sym = (symbol or "").upper()
    out: dict = {"ok": True, "symbol": sym, "tf": tf, "candles_source": source}
    try:
        if source == "reference":
            rows, ref_meta = await reference_feed.fetch_candles(
                sym, tf, limit=limit, fx=toman_per_usdt
            )
            out["reference"] = ref_meta
        else:
            rows, _src = await client.get_candles_ex(sym, tf, limit)
    except reference_feed.ReferenceError as e:
        return {**out, "ok": False, "error": e.code, "message": e.message, "meta": e.meta}
    except UpstreamUnavailable as e:
        return {**out, "ok": False, **upstream_error("candles", str(e))}
    try:
        out.update(await asyncio.to_thread(compare, rows, tf, sym, factor=factor, source=source))
    except AdaptiveError as e:
        return {**out, "ok": False, "error": e.code, "message": e.message, "meta": e.meta}
    try:
        out["freshness"] = await asyncio.to_thread(freshness.assess, rows, tf)
    except AdaptiveError as e:
        out["freshness"] = {"stale": True, "reason": e.code, "age_bars": None}
    return out


# ---------------- Walk-Forward Backtest (ADR-0009) ----------------
@app.post("/api/backtest/run", dependencies=[Depends(require_client)])
async def backtest_run(payload: dict):
    """Walk-forward backtest: optimise on train, report out-of-sample only."""
    b = payload or {}
    symbol = (b.get("symbol") or "BTCIRT").upper()
    tf = b.get("tf") or "1h"
    mode = (b.get("mode") or "wf").lower()
    bars = max(200, min(int(b.get("bars", 600)), 2000))
    candles_source = (b.get("candles_source") or "nobitex").lower()
    if candles_source not in ("nobitex", "reference"):
        return {
            "ok": False,
            "error": f"unknown candles_source {candles_source!r}",
            "allowed": ["nobitex", "reference"],
        }
    cfg = {
        "initial_equity": float(b.get("equity", 50000)),
        "risk_pct": float(b.get("risk_pct", 0.75)),
        "atr_stop_k": float(b.get("atr_stop_k", 2.0)),
        "tp1_r": float(b.get("tp1_r", 1.5)),
        "tp2_r": float(b.get("tp2_r", 2.5)),
        "min_score": float(b.get("min_score", 0.0)),
        "max_concurrent": int(b.get("max_concurrent", 5)),
        "train_bars": int(b.get("train_bars", 240)),
        "eval_bars": int(b.get("eval_bars", 120)),
        "fixed_params": bool(b.get("fixed_params", False)),
    }
    # Only override the cost model when the caller actually asked for one:
    # sending 0.0 by default would make every route-level backtest frictionless
    # while the simulator claims otherwise, and the gate would certify it.
    if b.get("slippage_bps") is not None:
        cfg["slippage_bps"] = float(b["slippage_bps"])
    grid = b.get("grid") if isinstance(b.get("grid"), list) else None
    ref_meta: dict = {}
    try:
        if candles_source == "reference":
            # A second venue's candles, clearly labelled. `source` travels into
            # the report and the gate turns it into REFERENCE_DATA, which can
            # never be PASS.
            try:
                rows, ref_meta = await reference_feed.fetch_candles(
                    symbol,
                    tf,
                    limit=bars,
                    fx=b.get("toman_per_usdt"),
                )
            except reference_feed.ReferenceError as e:
                return {
                    "ok": False,
                    "error": e.code,
                    "message": e.message,
                    "meta": e.meta,
                    "candles_source": candles_source,
                }
            src = "reference"
        else:
            rows, src = await client.get_candles_ex(symbol, tf, bars)
        res = await asyncio.to_thread(
            run_and_save, symbol, tf, rows, cfg, mode, grid, bool(b.get("auto_window", True)), src
        )
        return {
            "ok": True,
            "report": res,
            "bars_requested": bars,
            "bars_received": len(rows),
            # `source` in the body used to be provenance()'s upstream liveness
            # flag, which silently overwrote the candle origin. They answer
            # different questions, so they get different names:
            # `report.source` = where the candles came from,
            # `upstream`      = whether the exchange answered at all.
            "candles_source": candles_source,
            **({"reference": ref_meta} if ref_meta else {}),
            "slippage_bps": res.get("slippage_bps"),
            "upstream": provenance()["source"],
            "as_of": provenance()["as_of"],
            # A walk-forward on candles that stopped three days ago describes a
            # window that ended three days ago; say so in bars, next to the gate.
            "freshness": freshness_block(rows, tf),
        }
    except UpstreamUnavailable as e:
        return {**upstream_error("backtest", str(e))}
    except Exception as e:
        log.exception("backtest failed")
        import traceback

        return {"ok": False, "error": str(e), "traceback": traceback.format_exc()}


@app.get("/api/backtest/quick")
async def backtest_quick(symbol: str = "BTCIRT", tf: str = "1h", bars: int = 600):
    """One-call walk-forward with auto window sizing and the default grid."""
    try:
        rows, src = await client.get_candles_ex(symbol, tf, max(200, min(bars, 2000)))
    except UpstreamUnavailable as e:
        row = errorlog.capture(
            level="warning",
            source="api.backtest.quick",
            message=f"candles unavailable for {symbol} {tf}: {e}",
        )
        return {**upstream_error("backtest", str(e)), "log_id": row["id"]}
    except Exception as e:
        row = errorlog.capture(
            level="error",
            source="api.backtest.quick",
            message=f"candle fetch failed for {symbol} {tf}: {e}",
            exc=e,
        )
        return {"ok": False, "error": f"candle fetch failed: {e}", "log_id": row["id"]}
    if not rows:
        row = errorlog.capture(
            level="warning",
            source="api.backtest.quick",
            message=f"no candles returned for {symbol} {tf}",
        )
        return {
            "ok": False,
            "error": "no candles returned — check connectivity to apiv2.nobitex.ir",
            "log_id": row["id"],
        }
    cfg = {
        "initial_equity": 50000,
        "risk_pct": 0.75,
        "atr_stop_k": 2.0,
        "max_concurrent": 5,
        "train_bars": 240,
        "eval_bars": 120,
    }
    try:
        res = await asyncio.to_thread(
            run_and_save, symbol.upper(), tf, rows, cfg, "wf", None, True, src
        )
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    return {
        "ok": True,
        "report": res,
        "bars": len(rows),
        "source": src,
        "freshness": freshness_block(rows, tf),
    }


@app.post("/api/grid-multi", dependencies=[Depends(require_client)])
async def grid_multi(payload: dict):
    b = payload or {}
    symbols = b.get("symbols") or ["BTCIRT", "ETHIRT"]
    tf = b.get("tf") or "1h"
    syms = [s.upper() for s in symbols][:16]
    sem = asyncio.Semaphore(4)

    async def one(sym: str):
        try:
            async with sem:
                rows = await client.get_candles(sym, tf, 400)
                if not rows:
                    return {"symbol": sym, "error": "no candles"}
                res = await asyncio.to_thread(grid_search, sym, tf, rows, b.get("grid"))
            return {
                "symbol": sym,
                "best": res.get("best"),
                "elapsed_s": res.get("elapsed_s"),
                "combo_count": res.get("combo_count"),
            }
        except UpstreamUnavailable as e:
            log.warning("multi-grid %s skipped: %s", sym, e)
            return {"symbol": sym, "unavailable": True, "error": UPSTREAM_MSG_FA}
        except Exception as e:
            row = errorlog.capture(
                level="error",
                source="api.grid-multi",
                message=f"{sym} {tf}: {e}",
                exc=e,
                context={"symbol": sym, "tf": tf},
            )
            log.error("multi-grid %s failed: %s", sym, e, extra={"nbx_captured": True})
            return {"symbol": sym, "error": str(e), "log_id": row["id"]}

    results = await asyncio.gather(*(one(s) for s in syms))
    return {"ok": True, "tf": tf, "results": results}


@app.get("/api/backtest/reports")
async def backtest_reports(limit: int = 20):
    """List saved run reports (newest first) so the dashboard can browse history."""
    import json as _json

    from backtest import REPORTS

    d = REPORTS
    if not d.exists():
        return {"ok": True, "reports": []}
    files = sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    out = []
    for f in files:
        try:
            j = _json.loads(f.read_text(encoding="utf-8"))
            out.append(
                {
                    "file": f.name,
                    "run_id": j.get("run_id"),
                    "generated_at": j.get("generated_at"),
                    "config_hash_scope": j.get("config_hash_scope"),
                    "config_hash": j.get("config_hash"),
                    "symbol": j.get("symbol"),
                    "tf": j.get("tf"),
                    "windows": (j.get("aggregate") or {}).get("windows", j.get("windows")),
                    "aggregate": j.get("aggregate", {}),
                }
            )
        except Exception:
            continue
    return {"ok": True, "reports": out}


@app.post("/api/backtest/grid", dependencies=[Depends(require_client)])
async def backtest_grid(payload: dict):
    b = payload or {}
    symbol = (b.get("symbol") or "BTCIRT").upper()
    tf = b.get("tf") or "1h"
    custom = (b.get("grid") and dict(b["grid"])) or None
    try:
        try:
            rows, _src = await client.get_candles_ex(symbol, tf, int(b.get("bars", 600)))
        except UpstreamUnavailable as e:
            return {**upstream_error("grid", str(e))}
        if not rows:
            row = errorlog.capture(
                level="warning",
                source="api.backtest.grid",
                message=f"no candles for {symbol} {tf} — grid not run",
                context={"symbol": symbol, "tf": tf},
            )
            log.warning(
                "grid skipped for %s %s: no candles", symbol, tf, extra={"nbx_captured": True}
            )
            return {"ok": False, "error": "no candles fetched", "log_id": row["id"]}
        res = await asyncio.to_thread(
            grid_search,
            symbol,
            tf,
            rows,
            custom,
            float(b["slippage_bps"]) if b.get("slippage_bps") is not None else SLIP_BPS,
        )
        return {"ok": True, **res}
    except Exception as e:
        row = errorlog.capture(
            level="error",
            source="api.backtest.grid",
            message=f"grid failed for {symbol} {tf}: {e}",
            exc=e,
            context={
                "symbol": symbol,
                "tf": tf,
                "combos": len((custom or {}).get("risk_pct") or []),
            },
        )
        log.error("grid failed for %s %s: %s", symbol, tf, e, extra={"nbx_captured": True})
        return {"ok": False, "error": str(e), "log_id": row["id"]}


@app.get("/api/backtest/promotion-gate")
async def backtest_promotion_gate():
    """ADR-0009 promotion gate evaluation over the latest report for each config."""
    import json as _json

    from backtest import REPORTS

    d = REPORTS
    if not d.exists():
        return {"ok": True, "gate": None, "reason": "no reports yet"}
    files = sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    latest = None
    for f in files:
        try:
            j = _json.loads(f.read_text(encoding="utf-8"))
            if (j.get("aggregate") or {}).get("trades", 0) > 0:
                latest = j
                break
        except Exception:
            continue
    if not latest:
        return {"ok": True, "gate": None, "reason": "no trade-producing reports yet"}
    # New reports embed the full gate evaluation; trust it rather than re-deriving
    # a weaker rule here.
    if isinstance(latest.get("gate"), dict):
        g = latest["gate"]
        return {
            "ok": True,
            "gate": g.get("state"),
            "state": g.get("state"),
            "symbol": latest.get("symbol"),
            "tf": latest.get("tf"),
            "config_hash": latest.get("config_hash"),
            "checks": g.get("checks", {}),
            "failed": g.get("failed", []),
            "message": g.get("message"),
            "bars_needed": g.get("bars_needed"),
            "windows": (latest.get("aggregate") or {}).get("windows"),
            "out_of_sample": True,
            "report_file": latest.get("report_file"),
            "note": "Out-of-sample walk-forward evidence only. Paper-trading evidence is still required before live deployment (ADR-0009).",
        }
    a = latest["aggregate"]
    checks = {
        "profit_factor_ge_1_3": {
            "value": a.get("profit_factor", 0),
            "pass": (a.get("profit_factor", 0) or 0) >= 1.3,
            "required": 1.3,
        },
        "max_drawdown_lt_15": {
            "value": a.get("max_drawdown", 0),
            "pass": (a.get("max_drawdown", 0) or 0) < 15,
            "required": 15,
        },
        "trades_ge_min": {
            "value": a.get("trades", 0),
            "pass": (a.get("trades", 0) or 0) >= 30,
            "required": 30,
        },
    }
    passed = all(c["pass"] for c in checks.values())
    return {
        "ok": True,
        "gate": "PASS" if passed else "FAIL",
        "symbol": latest.get("symbol"),
        "tf": latest.get("tf"),
        "config_hash": latest.get("config_hash"),
        "checks": checks,
        "note": "Legacy report (no embedded gate). Paper-trading evidence is still required before any live deployment (ADR-0009).",
    }


# Coin metadata is a display-only cache, never an alternative price feed.
@app.get("/api/coins")
async def coins_metadata():
    return nobitex_metadata.CACHE.merge(coin_metadata.CACHE.view())


@app.get("/api/coins/{coin_id}/logo")
async def coin_logo(coin_id: str):
    path = coin_metadata.CACHE.logo_path(coin_id)
    if path is None:
        raise HTTPException(404, "لوگوی ذخیره‌شده‌ای برای این ارز وجود ندارد")
    try:
        data = path.read_bytes()
    except OSError:
        raise HTTPException(404, "لوگوی ذخیره‌شده در دسترس نیست") from None
    media_type = coin_metadata.image_type(data)
    if media_type is None:
        raise HTTPException(404, "لوگوی ذخیره‌شده معتبر نیست")
    return Response(
        data,
        media_type=media_type,
        headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"},
    )


# ---------------- Static Frontend Hosting ----------------
REPO_ROOT = Path(__file__).resolve().parent.parent
if (REPO_ROOT / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=str(REPO_ROOT / "assets")), name="assets")


@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
async def serve_index():
    # Serve the canonical responsive source directly; its CSS and JS are local assets.
    return FileResponse(
        REPO_ROOT / "index.html", headers={"Cache-Control": "no-store, must-revalidate"}
    )


@app.get("/version-check.html", include_in_schema=False)
async def serve_version_check():
    return FileResponse(REPO_ROOT / "version-check.html")


@app.get("/nbx-core.js", include_in_schema=False)
async def serve_nbx_core():
    return FileResponse(
        REPO_ROOT / "nbx-core.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/nbx-app.js", include_in_schema=False)
async def serve_nbx_app():
    return FileResponse(
        REPO_ROOT / "nbx-app.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/nbx-alerts.js", include_in_schema=False)
async def serve_nbx_alerts():
    return FileResponse(
        REPO_ROOT / "nbx-alerts.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/manifest.json", include_in_schema=False)
async def serve_manifest():
    return FileResponse(REPO_ROOT / "manifest.json", media_type="application/manifest+json")


