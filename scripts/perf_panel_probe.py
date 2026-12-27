#!/usr/bin/env python3
"""Why is a panel on the Performance page empty? Answer it from the journal.

The Performance page has three panels that go blank for three *different*
reasons, and the page itself only says "nothing here" for all of them:

  * برش سیگنال‌ها / signal slice   — needs rows in `signal_evidence` (the price-
    contract-filtered view of `signal_log`) inside the 90-day window, after the
    origin/window filters. Outcomes are not required: a pending row still renders.
  * منحنی درستی‌سنجی / calibration — needs at least one **resolved H2** LONG,
    non-void signal per score bucket (5 buckets).
  * یکپارچگی مدل سیگنال / MSI      — needs >= 20 resolved in the last 30 days on
    the realized side, and a usable baseline; below that it reports
    `insufficient` (its own sentence, not an empty panel).

This script reads the same SQLite file with the same predicates and prints the
count that decides each panel, plus the rows that explain it. Read-only: the
connection is opened with `mode=ro` and nothing is written anywhere.

    python3 scripts/perf_panel_probe.py --db /opt/nobi/server/journal.db
    python3 scripts/perf_panel_probe.py --db journal.db --days 90 --json

No network, no orders, no policy change.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

# Mirrored from server/journal.py — changing these here without changing them
# there would make the probe lie, so they are copied verbatim and printed.
HORIZONS = {"H1": 3_600, "H2": 86_400, "H3": 7 * 86_400}
CALIBRATION_BUCKETS = [(0, 55), (55, 65), (65, 75), (75, 85), (85, 101)]
MSI_WINDOW_DAYS = 30
MSI_MIN_SAMPLES = 20
IC_MIN_PER_SYMBOL = 15
TORN_ADR_0052 = "ADR-0052 holdout"
EXPORT_ROWS = 60  # the page asks for limit=60


def _irt_contract() -> str | None:
    """The contract string the server's view filters IRT symbols on.

    Imported from the app when available; otherwise the caller is told the
    column check is skipped rather than being given a guessed constant.
    """
    try:  # running inside the repo (server/ on sys.path)
        from units import IRT_PRICE_CONTRACT
        return str(IRT_PRICE_CONTRACT)
    except Exception:
        return None


def connect_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def iso(ts: float | int | None) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(float(ts), tz=UTC).isoformat().replace("+00:00", "Z")


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (name,)
    ).fetchone())


def one(conn: sqlite3.Connection, sql: str, args: list | tuple = ()) -> int:
    row = conn.execute(sql, args).fetchone()
    return int(row[0] or 0) if row else 0


def probe(db: Path, days: int, origin: str | None, contract: str | None) -> dict:
    now = int(time.time())
    since = now - days * 86400
    conn = connect_ro(db)
    try:
        out: dict = {
            "db": str(db),
            "as_of": iso(now),
            "days": days,
            "origin_filter": origin,
            "irt_contract_used": contract,
            "tables": {n: table_exists(conn, n) for n in
                       ("signal_log", "signal_outcomes", "signal_evidence", "journal_meta")},
        }
        if not out["tables"]["signal_log"]:
            out["fatal"] = "signal_log missing — this is not a journal database"
            return out

        # The evidence view is what every Performance number reads from.
        if out["tables"]["signal_evidence"]:
            evidence_sql = "id IN (SELECT id FROM signal_evidence)"
            out["evidence_source"] = "view signal_evidence"
        else:
            evidence_sql = "1=1"
            out["evidence_source"] = "MISSING — probe cannot apply the price-contract filter"

        where = "ts>=? AND ts<=?" + (" AND origin=?" if origin else "")
        args: list = [since, now] + ([origin] if origin else [])
        # The same filters written against an aliased `signal_log s`, for the
        # queries that join `signal_outcomes`.
        awhere = "s.ts>=? AND s.ts<=?" + (" AND s.origin=?" if origin else "")
        aargs: list = [since, now] + ([origin] if origin else [])

        out["rows_all_time"] = one(conn, "SELECT COUNT(*) FROM signal_log")
        out["rows_in_window"] = one(conn, f"SELECT COUNT(*) FROM signal_log WHERE {where}", args)
        out["rows_in_evidence_view"] = one(
            conn, f"SELECT COUNT(*) FROM signal_log WHERE {where} AND {evidence_sql}", args)
        out["rows_dropped_by_view"] = out["rows_in_window"] - out["rows_in_evidence_view"]
        if contract:
            out["rows_dropped_by_contract"] = one(
                conn,
                "SELECT COUNT(*) FROM signal_log WHERE ts>=? AND ts<=? AND symbol LIKE '%IRT'"
                " AND (price_contract IS NULL OR price_contract!=?)", [since, now, contract])
            out["irt_contracts_seen"] = [
                {"price_contract": r["price_contract"], "n": r["n"]}
                for r in conn.execute(
                    "SELECT price_contract, COUNT(*) n FROM signal_log"
                    " WHERE ts>=? AND ts<=? AND symbol LIKE '%IRT'"
                    " GROUP BY price_contract ORDER BY n DESC LIMIT 6", [since, now])
            ]

        base = f"FROM signal_log WHERE {where} AND {evidence_sql}"
        out["by_direction"] = {r["direction"]: r["n"] for r in conn.execute(
            f"SELECT direction, COUNT(*) n {base} GROUP BY direction", args)}
        out["by_source"] = {r["source"] or "unknown": r["n"] for r in conn.execute(
            f"SELECT source, COUNT(*) n {base} GROUP BY source", args)}
        out["voided"] = one(conn, f"SELECT COUNT(*) {base} AND voided_at IS NOT NULL", args)
        long_live = f"{base} AND direction='LONG' AND voided_at IS NULL"
        out["long_not_void"] = one(conn, f"SELECT COUNT(*) {long_live}", args)

        # --- per-horizon outcomes over exactly that set -----------------------
        resolved: dict[str, int] = {}
        for key in HORIZONS:
            resolved[key] = one(
                conn,
                "SELECT COUNT(*) FROM signal_log s JOIN signal_outcomes o"
                " ON o.signal_id=s.id AND o.horizon_key=?"
                " WHERE " + awhere + " AND s.id IN (SELECT id FROM signal_evidence)"
                " AND s.direction='LONG' AND s.voided_at IS NULL",
                [key, *aargs])
        out["resolved_by_horizon"] = resolved

        h2 = resolved["H2"]
        out["resolved_h2_long"] = h2
        out["due_unresolved"] = one(
            conn,
            "SELECT COUNT(*) FROM signal_log s WHERE " + awhere +
            " AND s.id IN (SELECT id FROM signal_evidence)"
            " AND s.direction='LONG' AND s.voided_at IS NULL AND s.ts + ? <= ?"
            " AND s.id NOT IN (SELECT signal_id FROM signal_outcomes WHERE horizon_key='H2')",
            [*aargs, HORIZONS["H2"], now])
        out["pending_not_due"] = out["long_not_void"] - h2 - out["due_unresolved"]

        # --- panel 1: the slice table ---------------------------------------
        slice_rows = min(h2, EXPORT_ROWS) + min(max(0, out["pending_not_due"] + out["due_unresolved"]),
                                                max(0, EXPORT_ROWS - min(h2, EXPORT_ROWS)))
        out["slice_rows_expected"] = slice_rows

        # --- panel 2: calibration ------------------------------------------
        buckets: list[dict] = []
        for lo, hi in CALIBRATION_BUCKETS:
            n = one(conn, "SELECT COUNT(*) FROM signal_log s JOIN signal_outcomes o"
                          " ON o.signal_id=s.id AND o.horizon_key='H2'"
                          " WHERE " + awhere +
                          " AND s.id IN (SELECT id FROM signal_evidence)"
                          " AND s.direction='LONG' AND s.voided_at IS NULL"
                          " AND s.composite >= ? AND s.composite < ?", [*aargs, lo, hi])
            buckets.append({"bucket": f"{lo}-{hi}", "n": n})
        out["calibration_buckets"] = buckets
        out["calibration_points"] = sum(1 for b in buckets if int(b["n"]) > 0)

        # --- panel 3: MSI ---------------------------------------------------
        msi_start = now - MSI_WINDOW_DAYS * 86400
        out["msi_resolved_30d"] = one(
            conn,
            "SELECT COUNT(*) FROM signal_log s JOIN signal_outcomes o"
            " ON o.signal_id=s.id AND o.horizon_key='H2'"
            " WHERE s.ts>=? AND s.ts<=? AND s.id IN (SELECT id FROM signal_evidence)"
            " AND s.direction='LONG' AND s.voided_at IS NULL",
            [msi_start, now])
        per_symbol = [int(r["n"]) for r in conn.execute(
            "SELECT s.symbol, COUNT(*) n FROM signal_log s JOIN signal_outcomes o"
            " ON o.signal_id=s.id AND o.horizon_key='H2'"
            " WHERE s.ts>=? AND s.ts<=? AND s.id IN (SELECT id FROM signal_evidence)"
            " AND s.direction='LONG' AND s.voided_at IS NULL GROUP BY s.symbol",
            [msi_start, now])]
        out["msi_symbols_with_ic"] = sum(1 for n in per_symbol if int(n) >= IC_MIN_PER_SYMBOL)
        out["msi_symbols_seen"] = len(per_symbol)
        if out["tables"]["journal_meta"]:
            row = conn.execute(
                "SELECT value, updated_at FROM journal_meta WHERE key='msi_baseline'").fetchone()
            if row:
                try:
                    baseline = json.loads(row["value"])
                except (TypeError, ValueError):
                    baseline = {"raw": row["value"]}
                out["msi_baseline"] = {
                    "ic": baseline.get("ic"), "n": baseline.get("n"),
                    "source": baseline.get("source"), "computed_at": baseline.get("computed_at"),
                }
            else:
                out["msi_baseline"] = None

        # --- the rows that explain a stuck resolver -------------------------
        out["oldest_due_unresolved"] = [
            {"id": r["id"], "symbol": r["symbol"], "timeframe": r["timeframe"],
             "ts": iso(r["ts"]), "age_h": round((now - r["ts"]) / 3600, 1)}
            for r in conn.execute(
                "SELECT s.id, s.symbol, s.timeframe, s.ts FROM signal_log s"
                " WHERE " + awhere +
                " AND s.id IN (SELECT id FROM signal_evidence)"
                " AND s.direction='LONG' AND s.voided_at IS NULL AND s.ts + ? <= ?"
                " AND s.id NOT IN (SELECT signal_id FROM signal_outcomes WHERE horizon_key='H2')"
                " ORDER BY s.ts ASC LIMIT 5", [*aargs, HORIZONS["H2"], now])
        ]
        out["newest_signal"] = None
        row = conn.execute(
            f"SELECT symbol, timeframe, ts, composite FROM signal_log WHERE {where}"
            " ORDER BY ts DESC LIMIT 1", args).fetchone()
        if row:
            out["newest_signal"] = {"symbol": row["symbol"], "timeframe": row["timeframe"],
                                    "ts": iso(row["ts"]), "composite": row["composite"]}
        return out
    finally:
        conn.close()


def verdicts(p: dict) -> list[tuple[str, str, str]]:
    """(panel, state, why) — the sentence the page cannot say."""
    rows = []
    if p.get("fatal"):
        return [("همه", "خطا", p["fatal"])]

    slice_n = p["slice_rows_expected"]
    if slice_n > 0:
        rows.append(("برش سیگنال‌ها", "باید پر باشد",
                     f"{slice_n} ردیف واجد شرط در {p['days']} روز"))
    elif p["rows_in_window"] == 0:
        rows.append(("برش سیگنال‌ها", "خالی — پنجره", "هیچ ردیفی در signal_log داخل پنجره نیست"))
    elif p["rows_in_evidence_view"] == 0:
        rows.append(("برش سیگنال‌ها", "خالی — فیلتر قیمت",
                     f"{p['rows_dropped_by_view']} ردیف به‌خاطر price_contract از view حذف شدند"))
    elif p["long_not_void"] == 0:
        rows.append(("برش سیگنال‌ها", "خالی — جهت/ابطال",
                     f"{p['by_direction']} جهت‌ها و {p['voided']} ابطال‌شده؛ LONG غیر VOID صفر است"))
    else:
        rows.append(("برش سیگنال‌ها", "خالی — نامعلوم",
                     "شرط‌ها برآورده‌اند ولی ردیف ساخته نشد؛ پاسخ /api/journal/summary را ببینید"))

    if p["calibration_points"] > 0:
        rows.append(("منحنی درستی‌سنجی", "باید پر باشد",
                     f"{p['calibration_points']} سبد از ۵ سبد داده دارد"))
    elif p["resolved_h2_long"] == 0:
        rows.append(("منحنی درستی‌سنجی", "خالی — نتیجهٔ H2",
                     f"صفر نتیجهٔ H2؛ {p['due_unresolved']} سیگنال سررسیدشده حل نشده و "
                     f"{p['pending_not_due']} هنوز سررسید نشده"))
    else:
        rows.append(("منحنی درستی‌سنجی", "خالی — ترکیب امتیاز",
                     f"{p['resolved_h2_long']} نتیجهٔ H2 دارد ولی composite در هیچ سبدی نیست"))

    n30 = p["msi_resolved_30d"]
    if n30 < MSI_MIN_SAMPLES:
        rows.append(("یکپارچگی مدل (MSI)", "insufficient",
                     f"{n30} نتیجهٔ حل‌شده در ۳۰ روز (حد لازم {MSI_MIN_SAMPLES})؛ "
                     f"{p['msi_symbols_with_ic']} نماد به حد {IC_MIN_PER_SYMBOL} نمونه می‌رسد"))
    elif p["msi_baseline"] is None:
        rows.append(("یکپارچگی مدل (MSI)", "insufficient",
                     "بیس‌لاین MSI ذخیره نشده و پنجرهٔ قبلی ژورنال هم کافی نیست"))
    else:
        rows.append(("یکپارچگی مدل (MSI)", "باید عدد بدهد",
                     f"{n30} نمونه، بیس‌لاین {p['msi_baseline'].get('source')}"))
    return rows


def render(p: dict) -> str:
    lines = [f"journal: {p['db']}   as_of {p['as_of']}   window {p['days']}d"
             + (f"   origin={p['origin_filter']}" if p["origin_filter"] else ""),
             f"evidence source: {p.get('evidence_source')}   IRT contract: {p.get('irt_contract_used') or 'UNKNOWN'}", ""]
    keys = [
        ("rows_all_time", "ردیف‌های signal_log (کل)"),
        ("rows_in_window", f"داخل پنجرهٔ {p['days']} روز"),
        ("rows_in_evidence_view", "داخل view شواهد (price contract)"),
        ("rows_dropped_by_view", "حذف‌شده توسط view"),
        ("long_not_void", "LONG غیر VOID"),
        ("voided", "VOID"),
        ("resolved_h2_long", "نتیجهٔ H2"),
        ("due_unresolved", "سررسید ولی حل‌نشده"),
        ("pending_not_due", "در انتظار سررسید"),
        ("slice_rows_expected", "ردیف‌های برش سیگنال‌ها"),
        ("calibration_points", "سبدهای کالیبراسیون"),
        ("msi_resolved_30d", "نتیجهٔ ۳۰ روز (MSI)"),
        ("msi_symbols_with_ic", "نمادهای با ≥۱۵ نمونه"),
    ]
    for key, label in keys:
        if key in p:
            lines.append(f"  {label:38} {p[key]}")
    lines.append(f"  {'نتیجه به تفکیک افق':38} {p['resolved_by_horizon']}")
    lines.append(f"  {'جهت‌ها':38} {p['by_direction']}")
    lines.append(f"  {'منابع':38} {p['by_source']}")
    if p.get("irt_contracts_seen"):
        lines.append(f"  {'price_contract دیده‌شده (IRT)':38} {p['irt_contracts_seen']}")
    if p.get("newest_signal"):
        lines.append(f"  {'آخرین سیگنال':38} {p['newest_signal']}")
    if p.get("oldest_due_unresolved"):
        lines.append(f"  {'قدیمی‌ترین سررسید حل‌نشده':38} {p['oldest_due_unresolved'][0]}")
    lines.append("")
    lines.append("پنل‌ها:")
    for panel, state, why in verdicts(p):
        lines.append(f"  • {panel}: {state}\n      {why}")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True, help="path to journal.db (read-only)")
    ap.add_argument("--days", type=int, default=90, help="window the Performance page asks for (default 90)")
    ap.add_argument("--origin", default=None, help="origin filter: live | backfill")
    ap.add_argument("--irt-contract", default=None,
                    help="override the IRT price-contract string (default: read from server/units.py)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args()

    db = Path(args.db).expanduser()
    if not db.is_file():
        print(f"error: {db} does not exist", file=sys.stderr)
        return 2
    contract = args.irt_contract or _irt_contract()
    try:
        payload = probe(db, args.days, args.origin, contract)
    except sqlite3.DatabaseError as exc:
        print(f"error: {db} is not a readable SQLite database ({exc})", file=sys.stderr)
        return 2
    if args.json:
        payload["panels"] = [
            {"panel": p, "state": s, "why": w} for p, s, w in verdicts(payload)]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
