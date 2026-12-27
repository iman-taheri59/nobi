#!/usr/bin/env python3
"""nobi_digest.py — one read-only page that answers "what happened while nobody watched?"

The auto-approval switch exists so the system can work with no tab open, but
until now the only way to find out *what it did* was to read the dashboard.
This tool reads the same evidence the dashboard reads — `journal.db` plus
`paper_state.json` — and prints one digest that fits in a phone screen:

    python3 scripts/nobi_digest.py --db /srv/nobi-data/journal.db --hours 24

Five questions, in the order an operator asks them:

1. **Is the scan alive?** last completed cycle, its age, its scored/emitted
   counts. A dead scan explains every other silence and is invisible in the
   order counters.
2. **What did the filter do?** every scored symbol becomes a `scan_candidate`
   with a state and reason codes (`score-low`, `fa-veto`, `regime-block`,
   `spread`, `depth`, …). This is the population the order funnel never shows.
3. **What did the execution path do?** `paper.order.auto-approve` rows from the
   audit log, split by result and reason — including the 3.3.1 aggregated rows
   (`global: true`, `count`, `symbols`), so one global refusal is not mistaken
   for N symbol failures.
4. **Were the signals right?** H1/H2/H3 outcomes resolved from candles,
   independently of whether an order was ever placed. R is the model's gross
   OHLC R — not account PnL.
5. **Is the account able to trade at all?** pause/halt state, what would clear
   it, equity and drawdown.

Read-only by construction: the database is opened with SQLite `mode=ro` and
`PRAGMA query_only=ON` (the same contract as `journal_diagnostic.py`), and
`paper_state.json` is only read. Nothing is written, no network is touched.

Exit code is always 0 — a missing journal or a quiet window is a finding the
digest reports, not a crash. `--json` prints the same numbers for automation
(a later scheduled Telegram digest consumes it unchanged).
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics as st
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

#: Label dictionaries. Code strings (`scan-too-old`, `H2`, …) are never
#: translated: they are what the journal, the API and the source contain, and a
#: digest that renames them cannot be cross-checked against either.
LANG: dict[str, dict[str, str]] = {
    "en": {
        "title": "nobi digest",
        "window": "window",
        "scan": "1. scan",
        "filter": "2. signal filter (scan_candidates)",
        "exec": "3. execution path (auto-approve)",
        "quality": "4. signal outcomes (order-independent)",
        "risk": "5. account / kill switch",
        "alerts": "alerts",
        "none": "no data in this window",
        "cycles": "cycles",
        "last_cycle": "last completed cycle",
        "age": "age",
        "scored": "scored",
        "emitted": "emitted",
        "candidates": "candidates",
        "reasons": "top gate reasons",
        "placed": "placed",
        "blocked": "blocked",
        "top_reasons": "top refusal reasons",
        "rows": "rows",
        "resolved": "resolved",
        "stops": "stops",
        "mean_r": "mean R",
        "sum_r": "sum R",
        "hit": "R>0",
        "halted": "new entries PAUSED",
        "clear_by": "clears by",
        "equity": "equity",
        "drawdown": "drawdown from peak",
        "no_alerts": "nothing needs attention",
    },
    "fa": {
        "title": "خلاصهٔ nobi",
        "window": "بازه",
        "scan": "۱. اسکن",
        "filter": "۲. فیلتر سیگنال (scan_candidates)",
        "exec": "۳. مسیر اجرا (تأیید خودکار)",
        "quality": "۴. نتیجهٔ سیگنال (مستقل از سفارش)",
        "risk": "۵. حساب / کلید قرمز",
        "alerts": "هشدارها",
        "none": "در این بازه داده‌ای نیست",
        "cycles": "چرخه",
        "last_cycle": "آخرین چرخهٔ کامل",
        "age": "سن",
        "scored": "امتیازخورده",
        "emitted": "سیگنال‌شده",
        "candidates": "کاندیدا",
        "reasons": "دلایل اصلی گیت",
        "placed": "ثبت‌شده",
        "blocked": "مسدود",
        "top_reasons": "دلایل اصلی رد",
        "rows": "ردیف",
        "resolved": "حل‌شده",
        "stops": "استاپ",
        "mean_r": "میانگین R",
        "sum_r": "مجموع R",
        "hit": "R>0",
        "halted": "ورود جدید متوقف است",
        "clear_by": "رفع با",
        "equity": "سرمایه",
        "drawdown": "افت از سقف",
        "no_alerts": "چیزی نیاز به توجه ندارد",
    },
}

#: An aggregate row written by 3.3.1 carries `global: true` and a `count`; it is
#: one refusal for the whole tick, not one per symbol. Kept in one place so the
#: arithmetic in `exec_section` can never double-count.
GLOBAL_KEY = "global"


def _ts(value: float | int | None) -> str:
    try:
        return datetime.fromtimestamp(float(value or 0), UTC).strftime("%Y-%m-%d %H:%MZ")
    except (TypeError, ValueError, OSError):
        return "—"


def _age(now: float, then: float | None) -> str:
    if not then:
        return "—"
    seconds = max(0.0, now - float(then))
    if seconds < 3600:
        return f"{seconds / 60:.0f}m"
    return f"{seconds / 3600:.1f}h"


def _num(value, digits: int = 2, suffix: str = "") -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):,.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return "—"


def _pct(value, digits: int = 1) -> str:
    return _num(value, digits, "%")


def connect_ro(path: Path) -> sqlite3.Connection:
    """Open the journal without the ability to write it (never migrate a live DB)."""
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def scalar(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> float | None:
    try:
        row = conn.execute(sql, params).fetchone()
    except sqlite3.Error:
        return None
    if row is None or row[0] is None:
        return None
    try:
        return float(row[0])
    except (TypeError, ValueError):
        return None


def scan_section(conn: sqlite3.Connection, have: set[str], since: int, now: float) -> dict:
    """Is the scan alive, and how much of the universe did it score?"""
    out: dict = {"cycles": 0, "ok": 0, "failed": 0, "last_at": None, "age_s": None,
                 "scored": None, "emitted": None, "errors": None}
    if "scan_cycles" not in have:
        return out
    try:
        rows = conn.execute(
            "SELECT status, started_at, completed_at, scored_count, emitted_count, error_count,"
            " timeframe FROM scan_cycles WHERE started_at >= ? ORDER BY started_at DESC",
            (since,),
        ).fetchall()
    except sqlite3.Error:
        return out
    out["cycles"] = len(rows)
    out["ok"] = sum(1 for r in rows if str(r["status"]) == "completed")
    out["failed"] = len(rows) - out["ok"]
    if rows:
        last = rows[0]
        out["last_at"] = last["completed_at"] or last["started_at"]
        out["age_s"] = max(0.0, now - float(out["last_at"] or now))
        out["scored"] = last["scored_count"]
        out["emitted"] = last["emitted_count"]
        out["errors"] = last["error_count"]
        out["tf"] = last["timeframe"]
        out["status"] = last["status"]
    return out


def filter_section(conn: sqlite3.Connection, have: set[str], since: int, top: int) -> dict:
    """The population the order funnel never shows: every scored symbol."""
    out: dict = {"states": {}, "reasons": [], "total": 0}
    if "scan_candidates" not in have:
        return out
    try:
        out["total"] = int(scalar(conn, "SELECT count(*) FROM scan_candidates WHERE created_at >= ?",
                                 (since,)) or 0)
        out["states"] = {
            str(r["state"]): int(r["n"])
            for r in conn.execute(
                "SELECT state, count(*) AS n FROM scan_candidates WHERE created_at >= ?"
                " GROUP BY state ORDER BY n DESC",
                (since,),
            ).fetchall()
        }
        out["reasons"] = [
            {"code": str(r["reason_code"]), "group": str(r["reason_group"]), "n": int(r["n"])}
            for r in conn.execute(
                "SELECT reason_code, reason_group, count(*) AS n FROM gate_verdict_reasons"
                " JOIN scan_candidates c ON c.id = gate_verdict_reasons.candidate_id"
                " WHERE c.created_at >= ? AND reason_code != 'ok'"
                " GROUP BY reason_code, reason_group ORDER BY n DESC LIMIT ?",
                (since, top),
            ).fetchall()
        ]
    except sqlite3.Error:
        return out
    return out


def _reason_of(detail: str | None) -> tuple[str | None, int, bool]:
    """(reason, weight, is_global) from an audit `detail` JSON blob.

    A 3.3.1 aggregate row stands for `count` symbols; counting it as one event
    would understate the refusal it describes, and counting it once per symbol
    would invent events that were never written.
    """
    if not detail:
        return None, 1, False
    try:
        parsed = json.loads(detail)
    except (TypeError, ValueError):
        return None, 1, False
    if not isinstance(parsed, dict):
        return None, 1, False
    reason = parsed.get("reason")
    weight = parsed.get("count") if parsed.get(GLOBAL_KEY) else 1
    try:
        weight = int(weight or 1)
    except (TypeError, ValueError):
        weight = 1
    return (str(reason) if reason else None), max(1, weight), bool(parsed.get(GLOBAL_KEY))


def exec_section(conn: sqlite3.Connection, have: set[str], since: int, top: int) -> dict:
    """What the automatic path tried, and why it was refused."""
    out: dict = {"actions": {}, "reasons": [], "placed": 0, "blocked": 0, "blocked_attempts": 0,
                 "last_ok_at": None}
    if "audit_log" not in have:
        return out
    try:
        rows = conn.execute(
            "SELECT ts, action, result, detail FROM audit_log WHERE ts >= ?"
            " AND (action LIKE 'paper.order.%' OR action IN ('paper.halt', 'paper.resume'))"
            " ORDER BY ts DESC",
            (since,),
        ).fetchall()
    except sqlite3.Error:
        return out
    actions: Counter = Counter()
    reasons: Counter = Counter()
    for row in rows:
        action = str(row["action"])
        result = str(row["result"] or "")
        actions[f"{action}:{result}"] += 1
        if result == "ok":
            out["placed"] += 1
            if out["last_ok_at"] is None:
                out["last_ok_at"] = row["ts"]
            continue
        out["blocked"] += 1
        reason, weight, is_global = _reason_of(row["detail"])
        out["blocked_attempts"] += weight
        if reason:
            key = reason + (" [global]" if is_global else "")
            reasons[key] += weight
    out["actions"] = dict(actions.most_common(top))
    out["reasons"] = [{"reason": r, "n": n} for r, n in reasons.most_common(top)]
    return out


def quality_section(conn: sqlite3.Connection, have: set[str], since: int) -> dict:
    """H1/H2/H3 outcomes, over every logged signal — placed or not."""
    out: dict = {"signals": 0, "horizons": {}}
    if "signal_log" not in have:
        return out
    out["signals"] = int(scalar(conn, "SELECT count(*) FROM signal_log WHERE ts >= ?",
                                (since,)) or 0)
    if "signal_outcomes" not in have:
        return out
    for horizon in ("H1", "H2", "H3"):
        try:
            rows = conn.execute(
                "SELECT o.r_multiple, o.hit_sl, o.exit_reason FROM signal_outcomes o"
                " JOIN signal_log s ON s.id = o.signal_id"
                " WHERE s.ts >= ? AND o.horizon_key = ?",
                (since, horizon),
            ).fetchall()
        except sqlite3.Error:
            continue
        rs = [float(r["r_multiple"]) for r in rows if r["r_multiple"] is not None]
        stops = [int(r["hit_sl"] or 0) for r in rows]
        out["horizons"][horizon] = {
            "rows": len(rows),
            "resolved": len(rs),
            "stops": sum(stops),
            "stop_pct": (100.0 * sum(stops) / len(stops)) if stops else None,
            "mean_r": st.mean(rs) if rs else None,
            "median_r": st.median(rs) if rs else None,
            "sum_r": sum(rs) if rs else None,
            "hit_pct": (100.0 * sum(1 for r in rs if r > 0) / len(rs)) if rs else None,
        }
    return out


def paper_state_section(path: Path) -> dict:
    """Equity, drawdown and the pause flag — read, never written."""
    out: dict = {"path": str(path), "exists": path.exists(), "equity": None, "start_equity": None,
                 "drawdown_pct": None, "halted": None, "halt_reasons": [], "written": None,
                 "open_positions": None}
    if not path.exists():
        return out
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out
    if not isinstance(data, dict):
        return out
    out["equity"] = data.get("equity")
    out["start_equity"] = data.get("start_equity")
    out["halted"] = data.get("halted")
    out["halt_reasons"] = list(data.get("halt_reasons") or [])
    out["written"] = data.get("ts")
    positions = data.get("positions") or {}
    if isinstance(positions, dict):
        out["open_positions"] = sum(
            1 for p in positions.values()
            if isinstance(p, dict) and str(p.get("state") or "OPEN") != "CLOSED"
        )
    peak = data.get("peak_equity")
    try:
        peak = float(peak) if peak is not None else None
    except (TypeError, ValueError):
        peak = None
    curve = [c for c in (data.get("equity_curve") or [])
             if isinstance(c, (list, tuple)) and len(c) >= 2]
    if peak is None and curve:
        peak = max(float(c[1]) for c in curve)
    try:
        if peak and out["equity"] is not None:
            out["drawdown_pct"] = (float(out["equity"]) / peak - 1.0) * 100.0
    except (TypeError, ValueError):
        pass
    return out


ALERTS: dict[str, dict[str, str]] = {
    "en": {
        "no_cycle": "no scan cycle in the window — the scan loop is off, failing, or the window is "
                    "empty; every panel downstream is stale by construction",
        "stalled": "last completed scan is {age} old (expected one per {expect}m) — scan loop stalled",
        "no_complete": "{cycles} scan cycle(s) in the window and none completed",
        "paused": "new entries are PAUSED ({reasons}); no order can be placed until it clears",
        "nothing": "{blocked} automatic attempt(s) represented, none placed — dominant reason: {top}",
        "stale_ceiling": "{pct:.0f}% of represented attempts are `scan-too-old`: the freshness "
                         "ceiling is smaller than the scan cadence (3.3.1 fixes this)",
        "unresolved": "{signals} logged signal(s) and 0 resolved outcomes — the resolver has not run "
                      "over this window (H2 needs a day, H3 a week)",
        "calm": "nothing needs attention",
    },
    "fa": {
        "no_cycle": "در این بازه هیچ چرخهٔ اسکنی نیست — حلقهٔ اسکن خاموش/خراب است یا بازه خالی است؛ "
                    "همهٔ پنل‌های پایین‌دست به‌طور ساختاری کهنه‌اند",
        "stalled": "آخرین اسکن کامل {age} قبل بوده (انتظار: یکی هر {expect}m) — حلقهٔ اسکن متوقف شده",
        "no_complete": "{cycles} چرخهٔ اسکن در بازه هست و هیچ‌کدام کامل نشده",
        "paused": "ورود جدید متوقف است ({reasons})؛ تا رفع نشود هیچ سفارشی ثبت نمی‌شود",
        "nothing": "{blocked} تلاش خودکار ثبت شده و هیچ سفارشی گذاشته نشده — دلیل غالب: {top}",
        "stale_ceiling": "{pct:.0f}٪ تلاش‌ها `scan-too-old` است: سقف تازگی از کادنس اسکن کوچک‌تر "
                         "است (۳.۳.۱ رفعش می‌کند)",
        "unresolved": "{signals} سیگنال ثبت شده و صفر نتیجهٔ حل‌شده — resolver در این بازه اجرا نشده "
                      "(H2 یک روز و H3 یک هفته لازم دارد)",
        "calm": "چیزی نیاز به توجه ندارد",
    },
}


def build_alerts(digest: dict, *, expect_scan_s: float, now: float, lang: str = "en") -> list[str]:
    """The conditions that make an unattended run *look* healthy while it is not."""
    a = ALERTS[lang]
    alerts: list[str] = []
    scan = digest["scan"]
    expect_m = f"{expect_scan_s / 60:.0f}"
    if scan["cycles"] == 0:
        alerts.append(a["no_cycle"])
    elif scan["age_s"] is not None and scan["age_s"] > 3 * expect_scan_s:
        alerts.append(a["stalled"].format(age=_age(now, scan["last_at"]), expect=expect_m))
    elif scan["ok"] == 0:
        alerts.append(a["no_complete"].format(cycles=scan["cycles"]))
    risk = digest["risk"]
    if risk.get("halted"):
        reasons = ",".join(risk.get("halt_reasons") or []) or "unknown"
        alerts.append(a["paused"].format(reasons=reasons))
    ex = digest["exec"]
    attempts = ex.get("blocked_attempts") or 0
    if ex["actions"] and ex["placed"] == 0 and attempts > 0:
        top = ex["reasons"][0]["reason"] if ex["reasons"] else "unknown"
        alerts.append(a["nothing"].format(blocked=attempts, top=top))
    stale = sum(r["n"] for r in ex["reasons"] if r["reason"].startswith("scan-too-old"))
    if attempts and stale / max(1, attempts) > 0.5:
        alerts.append(a["stale_ceiling"].format(pct=100 * stale / attempts))
    q = digest["quality"]
    resolved = sum(h["resolved"] for h in q["horizons"].values())
    if q["signals"] > 0 and resolved == 0:
        alerts.append(a["unresolved"].format(signals=q["signals"]))
    if not alerts:
        alerts.append(a["calm"])
    return alerts


def build_digest(args, *, now: float | None = None) -> dict:
    now = time.time() if now is None else float(now)
    since = int(now - args.hours * 3600)
    digest: dict = {
        "generated_at": now,
        "generated_utc": _ts(now),
        "window": {"since": since, "until": int(now), "hours": args.hours,
                   "since_utc": _ts(since), "until_utc": _ts(now)},
        "db": {"path": str(args.db), "exists": Path(args.db).exists()},
        "scan": {"cycles": 0, "ok": 0, "failed": 0, "last_at": None, "age_s": None},
        "filter": {"states": {}, "reasons": [], "total": 0},
        "exec": {"actions": {}, "reasons": [], "placed": 0, "blocked": 0},
        "quality": {"signals": 0, "horizons": {}},
        "risk": {},
    }
    if not Path(args.db).exists():
        digest["risk"] = paper_state_section(Path(args.paper_state))
        missing = {
            "en": f"journal not found at {args.db} — nothing can be said about scan, filter or orders",
            "fa": f"ژورنال در {args.db} پیدا نشد — دربارهٔ اسکن، فیلتر یا سفارش‌ها چیزی نمی‌شود گفت",
        }
        digest["expect_scan_s"] = args.expect_scan_s
        digest["alerts"] = [missing[getattr(args, "lang", "en")]]
        return digest
    conn = connect_ro(Path(args.db))
    try:
        have = tables(conn)
        digest["scan"] = scan_section(conn, have, since, now)
        digest["filter"] = filter_section(conn, have, since, args.top)
        digest["exec"] = exec_section(conn, have, since, args.top)
        digest["quality"] = quality_section(conn, have, since)
    finally:
        conn.close()
    digest["risk"] = paper_state_section(Path(args.paper_state))
    digest["expect_scan_s"] = args.expect_scan_s
    digest["alerts"] = build_alerts(
        digest, expect_scan_s=args.expect_scan_s, now=now, lang=getattr(args, "lang", "en")
    )
    return digest


def render(digest: dict, lang: str) -> str:
    """The full page, with the alerts re-derived in `lang`.

    `build_digest` stores the alerts it was asked for, but a caller that renders
    the same digest in another language would otherwise print Persian headings
    above English alerts. Re-deriving is cheap and removes the trap.
    """
    t = LANG[lang]
    if digest.get("expect_scan_s"):
        digest = {
            **digest,
            "alerts": build_alerts(
                digest, expect_scan_s=float(digest["expect_scan_s"]),
                now=float(digest.get("generated_at") or 0.0), lang=lang,
            ),
        }
    w = digest["window"]
    lines = [f"== {t['title']} · {w['since_utc']} → {w['until_utc']} ({w['hours']}h) =="]
    scan = digest["scan"]
    lines.append("")
    lines.append(f"-- {t['scan']}")
    if scan["cycles"] == 0:
        lines.append(f"   {t['none']}")
    else:
        lines.append(
            f"   {t['cycles']}: {scan['cycles']} ({scan['ok']} ok / {scan['failed']} not-completed)"
            f" · {t['last_cycle']}: {_ts(scan['last_at'])} ({_age(digest['generated_at'], scan['last_at'])})"
            f" · {t['scored']}: {_num(scan.get('scored'), 0)} · {t['emitted']}: {_num(scan.get('emitted'), 0)}"
        )
    flt = digest["filter"]
    lines.append("")
    lines.append(f"-- {t['filter']}")
    if not flt["total"]:
        lines.append(f"   {t['none']}")
    else:
        states = " · ".join(f"{k}: {v}" for k, v in flt["states"].items())
        lines.append(f"   {t['candidates']}: {flt['total']} — {states}")
        if flt["reasons"]:
            top = " · ".join(f"{r['code']} [{r['group']}]={r['n']}" for r in flt["reasons"])
            lines.append(f"   {t['reasons']}: {top}")
    ex = digest["exec"]
    lines.append("")
    lines.append(f"-- {t['exec']}")
    if not ex["actions"]:
        lines.append(f"   {t['none']}")
    else:
        lines.append(
            f"   {t['placed']}: {ex['placed']}"
            f" · {t['blocked']}: {ex['blocked']} rows / {ex.get('blocked_attempts') or 0} attempts"
            f" · last placed: {_ts(ex.get('last_ok_at')) if ex.get('last_ok_at') else '—'}"
        )
        if ex["reasons"]:
            top = " · ".join(f"{r['reason']}={r['n']}" for r in ex["reasons"])
            lines.append(f"   {t['top_reasons']}: {top}")
    q = digest["quality"]
    lines.append("")
    lines.append(f"-- {t['quality']}")
    if not q["signals"]:
        lines.append(f"   {t['none']}")
    else:
        lines.append(f"   {t['rows']}: {q['signals']}")
        for horizon, h in q["horizons"].items():
            if not h["rows"]:
                continue
            lines.append(
                f"   {horizon}: {t['resolved']}={h['resolved']}/{h['rows']}"
                f" · {t['stops']}={_pct(h['stop_pct'])}"
                f" · {t['mean_r']}={_num(h['mean_r'], 3)}"
                f" · {t['sum_r']}={_num(h['sum_r'], 2)}"
                f" · {t['hit']}={_pct(h['hit_pct'])}"
            )
    risk = digest["risk"]
    lines.append("")
    lines.append(f"-- {t['risk']}")
    if not risk.get("exists"):
        lines.append(f"   paper state not found at {risk.get('path')}")
    else:
        state = t["halted"] if risk.get("halted") else "ok"
        reasons = f" ({','.join(risk.get('halt_reasons') or [])})" if risk.get("halt_reasons") else ""
        lines.append(
            f"   {state}{reasons} · {t['equity']}: {_num(risk.get('equity'), 2)}"
            f" / {_num(risk.get('start_equity'), 2)}"
            f" · {t['drawdown']}: {_pct(risk.get('drawdown_pct'))}"
            f" · open: {_num(risk.get('open_positions'), 0)}"
            f" · written: {risk.get('written') or '—'}"
        )
    lines.append("")
    lines.append(f"-- {t['alerts']}")
    for alert in digest["alerts"]:
        lines.append(f"   • {alert}")
    return "\n".join(lines)


def telegram_text(digest: dict, lang: str, *, limit: int = 3500) -> str:
    """The same digest, trimmed to a Telegram message.

    The full render is kept for the terminal; a message that gets truncated by
    the transport loses exactly the last thing an unattended run needs — the
    alerts — so the alerts are always kept and the middle is what gets cut.
    """
    text = render(digest, lang)
    if len(text) <= limit:
        return text
    marker = f"-- {LANG[lang]['alerts']}"
    head, _, tail = text.partition(marker)
    alerts = marker + tail if tail else ""
    room = max(0, limit - len(alerts) - 40)
    trimmed = head[:room]
    if "\n" in trimmed:
        trimmed = trimmed.rsplit("\n", 1)[0]
    return trimmed.rstrip() + "\n…\n" + alerts


def read_env_file(path: str | None) -> dict[str, str]:
    """Read only the two Telegram keys from an env file — nothing else is needed.

    A read-only report tool should not need the application's full environment
    (and must never print it): it borrows exactly the credentials the backend
    already uses, so `nobi.env` stays the single place they live.
    """
    wanted = {"NBX_TELEGRAM_TOKEN", "NBX_TELEGRAM_CHAT_ID"}
    found: dict[str, str] = {}
    if not path:
        return found
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return found
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key in wanted:
            found[key] = value.strip().strip('"').strip("'")
    return found


def send_telegram(text: str, *, token: str, chat_id: str, timeout: float = 8.0) -> dict:
    """POST one message. Never raises, never echoes the token.

    This is the reason the digest is a *host* tool and not a backend task: the
    moment it matters most is the moment the service is down, and then a
    scheduler inside the service has nothing to report with.
    """
    if not token or not chat_id:
        return {"sent": False, "transport": "telegram", "reason": "not-configured"}
    payload = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
    ).encode()
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        with urllib.request.urlopen(url, data=payload, timeout=timeout) as resp:
            body = resp.read(4096).decode("utf-8", "replace")
    except Exception as exc:  # a report tool must not crash on delivery either
        return {"sent": False, "transport": "telegram", "reason": f"{type(exc).__name__}: {exc}"}
    ok = '"ok":true' in body.replace(" ", "")
    return {"sent": ok, "transport": "telegram", "reason": None if ok else "telegram-rejected"}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="/srv/nobi-data/journal.db", help="journal.db (read-only)")
    ap.add_argument("--paper-state", default="/srv/nobi-data/paper_state.json",
                    help="paper_state.json (read-only)")
    ap.add_argument("--hours", type=float, default=24.0, help="window length in hours")
    ap.add_argument("--top", type=int, default=8, help="how many reasons to list")
    ap.add_argument("--expect-scan-s", type=float, default=900.0,
                    help="expected seconds between scans (bar period of NBX_SCAN_LOOP_TF)")
    ap.add_argument("--lang", choices=sorted(LANG), default="en")
    ap.add_argument("--json", action="store_true", help="print the digest as JSON")
    ap.add_argument("--telegram", action="store_true",
                    help="print a length-capped Telegram body instead of the full page")
    ap.add_argument("--send", action="store_true",
                    help="deliver the Telegram body (needs NBX_TELEGRAM_TOKEN / NBX_TELEGRAM_CHAT_ID)")
    ap.add_argument("--env-file", default=None,
                    help="read only the two Telegram keys from this file (e.g. /etc/nobi/nobi.env)")
    ap.add_argument("--quiet-when-calm", action="store_true",
                    help="with --send: stay silent when there is nothing to report")
    args = ap.parse_args()

    digest = build_digest(args)
    if args.send:
        env = read_env_file(args.env_file)
        body = telegram_text(digest, args.lang)
        calm = digest["alerts"] == [ALERTS[args.lang]["calm"]]
        if args.quiet_when_calm and calm:
            return 0
        result = send_telegram(
            body,
            token=env.get("NBX_TELEGRAM_TOKEN", ""),
            chat_id=env.get("NBX_TELEGRAM_CHAT_ID", ""),
        )
        print(json.dumps({**result, "chars": len(body), "alerts": len(digest["alerts"])},
                         ensure_ascii=False))
        return 0
    if args.json:
        print(json.dumps(digest, ensure_ascii=False, indent=1, default=str))
    elif args.telegram:
        print(telegram_text(digest, args.lang))
    else:
        print(render(digest, args.lang))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
