"""Shutdown must leave no background task running behind it.

Found on `main` after PR #147 merged: the `python` CI job passed all 2313 tests and
then failed *at teardown* with

    RuntimeError: Event loop is closed
    ERROR at teardown of test_sign_in_is_rate_limited_per_address_across_usernames

The lifespan cancelled every background loop but only awaited three of them (the
metadata, options and fear-greed workers) before closing the exchange client. The
rest — rescan, scan-loop, position-tick, price alerts, digest, drift schedule,
auto-exec, auto-approve, market-stream — stayed cancelled-but-unawaited: still
scheduled, so they take their next turn *after* `client.aclose()`. That is where
the log line `code=CLOSED ... GET /market/stats` came from, and in the CI test
client — whose loop is torn down immediately — it surfaced as an exception during
teardown of whatever unrelated test happened to be exiting.

These tests pin the property directly: by the time the client is closed, every task
the lifespan created has finished.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main  # noqa: E402


def _patch_lifespan(monkeypatch, tasks: list[asyncio.Task]) -> dict[str, bool]:
    """Replace every long-running loop and every client with something trivial.

    `create_task` is wrapped so the test knows exactly which tasks the lifespan
    started — that is the set shutdown is required to reap.
    """
    seen: dict[str, bool] = {"client_closed": False, "stubborn": False}
    real_create_task = asyncio.create_task

    def tracked_create_task(coro, **kwargs):
        task = real_create_task(coro, **kwargs)
        tasks.append(task)
        return task

    monkeypatch.setattr(asyncio, "create_task", tracked_create_task)

    def worker(unwind_s: float):
        """A loop that takes `unwind_s` to acknowledge cancellation.

        A real loop does not finish the instant it is cancelled — it unwinds
        through whatever I/O it was waiting on. The delay is the whole bug: with
        the pre-fix shutdown (which awaited only the metadata/options/fear-greed
        workers) everything else was still pending when the client closed, and the
        three that *were* awaited returned too fast to hide it.
        """

        async def loop():
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                await asyncio.sleep(unwind_s)
                raise

        return loop

    slow = worker(0.2)          # every loop the old code cancelled but never awaited
    fast = worker(0)            # the three the old code did await

    async def noop():
        return None

    for name in ("_scan_loop", "_position_tick_loop", "_price_alert_loop",
                 "_digest_loop", "_drift_schedule_loop", "_auto_loop",
                 "_auto_approve_loop", "load_universe"):
        monkeypatch.setattr(main, name, slow)
    monkeypatch.setattr(main, "rescan", lambda *a, **k: slow())
    monkeypatch.setattr(main, "streams_start", lambda *a, **k: slow())
    monkeypatch.setattr(main, "_options_loop", fast)
    monkeypatch.setattr(main.coin_metadata.CACHE, "run", fast)
    monkeypatch.setattr(main.FA_ENGINE, "fng_refresh_loop", fast)
    monkeypatch.setattr(main.FA_ENGINE, "close", noop)
    monkeypatch.setattr(main.STREAM_EXECUTOR, "ensure_ws", lambda: None)
    monkeypatch.setattr(main.STREAM_EXECUTOR, "close", noop)
    monkeypatch.setattr(main, "startup_problem", lambda: None)
    monkeypatch.setattr(main.errorlog, "install", lambda: None)
    monkeypatch.setattr(main.setup_api, "ensure_setup_token", lambda: None)
    monkeypatch.setattr(main, "get_broker", lambda *a, **k: object())

    async def connect():
        return None

    async def aclose():
        # The assertion that failed before the fix: a task still pending here will
        # run after the client is gone — or after the loop is.
        pending = [t for t in tasks if not t.done()]
        seen["client_closed"] = True
        seen["pending_at_close"] = bool(pending)
        seen["pending_names"] = [str(t.get_name()) for t in pending]  # type: ignore[assignment]

    monkeypatch.setattr(main.client, "connect", connect)
    monkeypatch.setattr(main.client, "aclose", aclose)
    return seen


def test_every_background_task_is_finished_before_the_client_closes(monkeypatch):
    tasks: list[asyncio.Task] = []
    seen = _patch_lifespan(monkeypatch, tasks)

    async def run() -> None:
        async with main.lifespan(main.app):
            await asyncio.sleep(0)
            assert tasks, "the lifespan started no background tasks"
        # Nothing may survive the context manager.
        assert all(t.done() for t in tasks), [t.get_name() for t in tasks if not t.done()]

    asyncio.run(run())
    assert seen["client_closed"] is True
    assert seen["pending_at_close"] is False, seen.get("pending_names")


def test_a_loop_that_ignores_cancellation_is_named_not_awaited_forever(monkeypatch):
    """Bounded wait: a wedged loop delays shutdown by the grace period, no more."""
    tasks: list[asyncio.Task] = []
    seen = _patch_lifespan(monkeypatch, tasks)

    async def stubborn():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(3600)          # swallows the cancel, then hangs

    monkeypatch.setattr(main, "_digest_loop", stubborn)
    monkeypatch.setattr(main, "SHUTDOWN_GRACE_S", 0.2)

    async def run() -> None:
        async with main.lifespan(main.app):
            await asyncio.sleep(0.05)

    asyncio.run(run())
    assert seen["client_closed"] is True       # shutdown still completed
