"""The FastAPI lifespan owns the F&G refresh worker's start/stop lifecycle."""
from __future__ import annotations

import asyncio

import pytest

import main


def test_lifespan_starts_and_stops_the_fng_refresh_worker(monkeypatch: pytest.MonkeyPatch):
    async def exercise():
        started = asyncio.Event()
        stopped = asyncio.Event()
        client_closed = asyncio.Event()
        stream_closed = asyncio.Event()
        engine_closed = asyncio.Event()
        engine_close_saw_worker_stopped: list[bool] = []
        worker_tasks: list[asyncio.Task[None]] = []

        class FakeClient:
            async def connect(self):
                return None

            async def aclose(self):
                client_closed.set()

        class FakeFAEngine:
            async def fng_refresh_loop(self):
                task = asyncio.current_task()
                assert task is not None
                worker_tasks.append(task)
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    stopped.set()

            async def close(self):
                engine_close_saw_worker_stopped.append(stopped.is_set())
                engine_closed.set()

        class FakeStreamExecutor:
            def __init__(self):
                self.on_market = []
                self.want_stats = False

            def ensure_ws(self):
                return None

            async def close(self):
                stream_closed.set()

        async def idle_loop(*_args, **_kwargs):
            await asyncio.Future()

        monkeypatch.setattr(main, "client", FakeClient())
        monkeypatch.setattr(main, "FA_ENGINE", FakeFAEngine())
        monkeypatch.setattr(main, "STREAM_EXECUTOR", FakeStreamExecutor())
        monkeypatch.setattr(main, "startup_problem", lambda: None)
        monkeypatch.setattr(main.setup_api, "ensure_setup_token", lambda: None)
        monkeypatch.setattr(main.errorlog, "install", lambda: None)
        monkeypatch.setattr(main.coin_metadata.CACHE, "run", idle_loop)
        for name in (
            "load_universe",
            "rescan",
            "_scan_loop",
            "_position_tick_loop",
            "_price_alert_loop",
            "_digest_loop",
            "_drift_schedule_loop",
            "_options_loop",
            "_auto_loop",
            "_auto_approve_loop",
        ):
            monkeypatch.setattr(main, name, idle_loop)
        monkeypatch.setattr(main, "get_broker", lambda *_args, **_kwargs: object())
        monkeypatch.setattr(main, "streams_start", idle_loop)
        monkeypatch.setattr(main.paper_trading, "hot_mid_hook", None, raising=False)

        try:
            async with main.lifespan(main.app):
                await asyncio.wait_for(started.wait(), timeout=1.0)
                assert not stopped.is_set()
                assert not engine_closed.is_set()

            assert stopped.is_set()
            assert engine_close_saw_worker_stopped == [True]
            assert engine_closed.is_set()
            assert stream_closed.is_set()
            assert client_closed.is_set()
        finally:
            # If a regression removes the F&G task from the lifespan's shutdown
            # list, don't leak its test worker into the rest of the suite.
            pending = [task for task in worker_tasks if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    asyncio.run(exercise())
