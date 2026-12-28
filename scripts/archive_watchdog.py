#!/usr/bin/env python3
"""Shout when the raw market archive stops being written (WP-2.8, ADR-0053).

The archive died on 24 November 2026 and nobody heard it. The timer unit still
existed, `systemctl list-timers` said nothing about the past, and the failure was
found a month later by running `du` — after 9,600 runs of point-in-time order book
had become unrecoverable. This script is the thing that should have shouted.

It answers one question from the filesystem — *how old is the newest file?* — and
then behaves like an operator would want it to:

* alert once when the archive goes stale, not once per interval forever;
* say so again in a recovery message when it comes back;
* keep the state in a small JSON file, so a restart does not re-alert and a silent
  host does not resurrect alarms from a week ago;
* exit non-zero when stale, so `systemctl status` and any monitor above it agree
  with the message that was sent.

Run it from `nobi-archive-watchdog.timer`, every fifteen minutes.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for _extra in (ROOT / "server", ROOT / "scripts"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

import archive_watch

DEFAULT_STATE = Path("/srv/nobi-data/reports/archive-watch.json")
#: At most one alert an hour while the archive stays dead: loud enough to be
#: impossible to miss, quiet enough that nobody mutes the channel.
DEFAULT_ALERT_ONCE_PER_S = 3600.0


def _send(text: str) -> Any:
    """Send a message, importing the notification stack only when there is one.

    `notify` pulls in most of the application: measured, this module is 10 MB on
    its own and 112 MB once `notify` and `errorlog` are imported. The timer runs 96
    times a day and almost every run has nothing to say, so loading that on the
    healthy path is pure waste. Measured after this change: ~15 MB.
    """
    import notify

    return asyncio.run(notify.send(text))


def _capture(**kwargs: Any) -> Any:
    """Record an event in the durable error log, importing it on demand."""
    import errorlog

    return errorlog.capture(**kwargs)


def read_state(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def write_state(path: Path, payload: dict[str, Any]) -> None:
    """Best effort: failing to remember an alert must not stop the alert."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"state write failed: {type(exc).__name__}: {exc}", file=sys.stderr)


def alert_text(block: dict[str, Any]) -> str:
    age = block.get("newest_age_s")
    age_min = f"{round(age / 60)} min" if isinstance(age, (int, float)) else "unknown"
    newest = block.get("newest_file") or "none"
    return (f"Nobi archive — STALE ({block['state']})\n"
            f"newest file: {newest} · {age_min} old\n"
            f"files in the last hour: {block.get('files_last_hour')} · "
            f"day-directories: {block.get('days')}\n"
            f"{block.get('detail') or ''}").strip()


def recovery_text(block: dict[str, Any]) -> str:
    return (f"Nobi archive — recovered\n"
            f"newest file: {block.get('newest_file')} · "
            f"{block.get('newest_age_s')} s old · "
            f"{block.get('files_last_hour')} file(s) in the last hour").strip()


def run(*, root: Path | str | None = None, stale_after_s: float = archive_watch.DEFAULT_STALE_S,
        state_path: Path = DEFAULT_STATE, alert_once_per_s: float = DEFAULT_ALERT_ONCE_PER_S,
        alert: bool = True, now: float | None = None) -> dict[str, Any]:
    """Check once. Returns what happened, so the caller (and tests) can see it."""
    moment = float(now if now is not None else time.time())
    block = archive_watch.status(root, now=moment, stale_after_s=stale_after_s)
    state = read_state(state_path)
    was_stale = state.get("state") in ("stale", "missing", "empty", "unreadable")
    last_alert = state.get("alerted_at") if isinstance(state.get("alerted_at"), (int, float)) else None

    outcome: dict[str, Any] = {"at": int(moment), "status": block, "sent": None}
    healthy = block.get("state") == "ok"

    if healthy and was_stale:
        outcome["sent"] = "recovery"
        if alert:
            try:
                _send(recovery_text(block))
            except Exception as exc:                    # a dead channel must not crash
                outcome["delivery_error"] = f"{type(exc).__name__}: {exc}"
        _capture(level="info", source="task.archive-watchdog",
                 message="archive recovered", detail=block.get("newest_file"))
        write_state(state_path, {"state": "ok", "at": int(moment), "alerted_at": None})
        return outcome

    if healthy:
        write_state(state_path, {"state": "ok", "at": int(moment), "alerted_at": None})
        return outcome

    due = last_alert is None or (moment - float(last_alert)) >= alert_once_per_s
    outcome["alert_due"] = due
    if due:
        outcome["sent"] = "stale"
        if alert:
            try:
                _send(alert_text(block))
            except Exception as exc:
                outcome["delivery_error"] = f"{type(exc).__name__}: {exc}"
        _capture(level="error", source="task.archive-watchdog",
                 message=f"archive {block.get('state')}", detail=alert_text(block))
        write_state(state_path, {"state": block.get("state"), "at": int(moment),
                                 "alerted_at": int(moment), "detail": block.get("detail")})
    else:
        write_state(state_path, {"state": block.get("state"), "at": int(moment),
                                 "alerted_at": int(last_alert or moment),
                                 "detail": block.get("detail")})
    return outcome


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Alert when the market archive stops growing")
    ap.add_argument("--root", type=Path, default=archive_watch.DEFAULT_ROOT,
                    help="archive root (default: %(default)s)")
    ap.add_argument("--stale-after", type=float, default=archive_watch.DEFAULT_STALE_S,
                    metavar="SECONDS", help="age that counts as stale (default: %(default)s)")
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE, help="state file")
    ap.add_argument("--alert-once-per", type=float, default=DEFAULT_ALERT_ONCE_PER_S,
                    metavar="SECONDS", help="do not re-alert more often than this")
    ap.add_argument("--no-alert", action="store_true",
                    help="check and log, never send a message")
    ap.add_argument("--json", action="store_true", help="print the outcome as JSON")
    args = ap.parse_args(argv)

    outcome = run(root=args.root, stale_after_s=args.stale_after, state_path=args.state,
                  alert_once_per_s=args.alert_once_per, alert=not args.no_alert)
    block = outcome["status"]
    if args.json:
        print(json.dumps(outcome, ensure_ascii=False))
    else:
        print(f"archive: {block.get('state')} · newest {block.get('newest_file')} · "
              f"{block.get('newest_age_s')} s · sent={outcome.get('sent')}")
    return 0 if block.get("state") == "ok" else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
