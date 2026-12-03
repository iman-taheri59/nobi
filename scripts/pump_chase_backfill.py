#!/usr/bin/env python3
"""Read-only: would a "do not chase" filter and an enforced depth gate have helped?

Three questions asked of the existing journal, nothing written:

1. **Chase filter** — a LONG issued after the price already ran: the signal's own
   price series (one point per scan cycle, per price contract) gives the return
   over the previous 1h/4h; the stored `atr` normalises it. Split live LONGs by
   `run_4h / ATR%` buckets and compare forward 1h/4h/24h returns and the H1 stop
   rate. Also `%B` from the stored diagnostics (above 1 = outside the upper
   Bollinger band).
2. **Depth gate** — `gate_shadow.depth_usd` recorded for the same symbol within
   ±10 min of the signal: forward returns by depth bucket, and the p05/p10/p25 of
   depth across all scanned rows (the thresholds the gate could use).
3. **Stop slippage** — not in the journal; the paper ledger's close events are
   the source. Reported here only as the formula and the one observed case.

Usage: python3 scripts/pump_chase_backfill.py /path/journal.db [--since ISO] [--md out.md]
"""
from __future__ import annotations

import argparse
import bisect
import json
import sqlite3
import statistics
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import contextlib
from datetime import UTC, datetime

from price_contract_observations import from_database, from_rows, label
from shadow_backfill import _epoch, attach_forward_returns, load, mean, price_evidence_filter

LOOKBACKS = {"1h": 3600, "4h": 4 * 3600}
TOL = 20 * 60


def attach_lookback(rows: list[dict], *, observations=None) -> dict:
    by: dict[tuple[str, str], list[tuple[int, float]]] = defaultdict(list)
    for r in rows:
        by[(r["symbol"], r["contract"])].append((r["ts"], r["entry"]))
    series = {k: ([p[0] for p in sorted(v)], [p[1] for p in sorted(v)]) for k, v in by.items()}
    timeline = observations if observations is not None else from_rows(rows)
    excluded = dict.fromkeys(LOOKBACKS, 0)
    for r in rows:
        ts_list, px = series[(r["symbol"], r["contract"])]
        r["back"] = {}
        r["back_seams"] = {}
        for name, secs in LOOKBACKS.items():
            target = r["ts"] - secs
            i = bisect.bisect_left(ts_list, target - TOL)
            best = None
            while i < len(ts_list) and ts_list[i] <= target + TOL:
                if best is None or abs(ts_list[i] - target) < abs(ts_list[best] - target):
                    best = i
                i += 1
            seam = best is not None and timeline.crosses(r["symbol"], r["contract"], ts_list[best], r["ts"])
            r["back_seams"][name] = bool(seam)
            if seam:
                excluded[name] += 1
            r["back"][name] = None if best is None or seam else (r["entry"] / px[best] - 1) * 100
        atr = r.get("atr")
        r["atr_pct"] = (float(atr) / r["entry"] * 100) if atr and r["entry"] else None
        b4 = r["back"].get("4h")
        r["run_atr"] = (b4 / r["atr_pct"]) if (b4 is not None and r["atr_pct"]) else None
    return excluded


def attach_depth(db: Path, rows: list[dict], tf: str) -> list[float]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    pts: dict[str, list[tuple[int, float]]] = defaultdict(list)
    all_depth: list[float] = []
    for sym, ts, d in conn.execute(
        "SELECT symbol, ts, depth_usd FROM gate_shadow WHERE timeframe=? AND depth_usd IS NOT NULL", (tf,)
    ):
        pts[sym].append((int(ts), float(d)))
        all_depth.append(float(d))
    conn.close()
    series = {k: ([p[0] for p in sorted(v)], [p[1] for p in sorted(v)]) for k, v in pts.items()}
    for r in rows:
        r["depth"] = None
        s = series.get(r["symbol"])
        if not s:
            continue
        ts_list, dv = s
        i = bisect.bisect_left(ts_list, r["ts"] - 600)
        best = None
        while i < len(ts_list) and ts_list[i] <= r["ts"] + 600:
            if best is None or abs(ts_list[i] - r["ts"]) < abs(ts_list[best] - r["ts"]):
                best = i
            i += 1
        r["depth"] = None if best is None else dv[best]
    return all_depth


def pctB(r: dict) -> float | None:
    return r.get("pctB")


def summarise(rows: list[dict]) -> dict:
    def stat(sub: list[dict]) -> dict:
        out: dict = {"n": len(sub)}
        for h in ("1h", "4h", "24h"):
            v = [x["fwd"][h] for x in sub if x.get("fwd", {}).get(h) is not None]
            out[h] = round(mean(v), 3) if v else None
            out[f"n{h}"] = len(v)
        h1 = [x["outcomes"]["H1"] for x in sub if x["outcomes"].get("H1")]
        stops = [o["hit_sl"] for o in h1 if o.get("hit_sl") in (0, 1)]
        out["H1_stop"] = round(mean(stops), 2) if stops else None
        out["H1_stop_n"] = len(stops)
        rs = [o["r_multiple"] for o in h1 if o.get("r_multiple") is not None]
        nets = [o["r_net"] for o in h1 if o.get("r_net") is not None]
        pairs = [(o["r_multiple"], o["r_net"]) for o in h1
                 if o.get("r_multiple") is not None and o.get("r_net") is not None]
        out["H1_R"] = round(mean(rs), 3) if rs else None
        out["H1_R_n"] = len(rs)
        out["H1_R_net"] = round(mean(nets), 3) if nets else None
        out["H1_R_net_n"] = len(nets)
        out["H1_paired_gross"] = round(mean([g for g, _ in pairs]), 3) if pairs else None
        out["H1_paired_net"] = round(mean([n for _, n in pairs]), 3) if pairs else None
        out["H1_paired_n"] = len(pairs)
        return out
    return {"all": stat(rows)}


def bucket(rows: list[dict], key, edges: list[float], labels: list[str]) -> dict:
    out = {}
    groups: dict[str, list[dict]] = {lab: [] for lab in labels}
    for r in rows:
        v = key(r)
        if v is None:
            continue
        for i, e in enumerate(edges):
            if v < e:
                groups[labels[i]].append(r)
                break
        else:
            groups[labels[-1]].append(r)
    for lab, sub in groups.items():
        out[lab] = summarise(sub)["all"]
    return out


# ---- day-of-week slice (2.5.2) -----------------------------------------------
# Iranian venue: the working week is Saturday–Wednesday; Thursday/Friday is the
# weekend, when Toman flow thins out and pumps behave differently. ISO weekday
# numbers in Asia/Tehran (1=Mon … 7=Sun): weekdays = {6,7,1,2,3}, weekend = {4,5}.
# `--days 6,7` would select the *global* crypto weekend instead.
IR_WEEKDAYS = frozenset({6, 7, 1, 2, 3})
IR_WEEKEND = frozenset({4, 5})


def add_day_args(ap) -> None:
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--weekdays-only", action="store_true", help="keep Sat–Wed signals (Asia/Tehran)")
    g.add_argument("--weekend-only", action="store_true", help="keep Thu–Fri signals (Asia/Tehran)")
    g.add_argument("--days", help="comma-separated ISO weekdays to keep, 1=Mon … 7=Sun (Asia/Tehran)")
    ap.add_argument("--tz", default="Asia/Tehran", help="time zone for the day filter (default Asia/Tehran)")


def day_filter(rows: list[dict], a) -> tuple[list[dict], str]:
    """Return (rows, label). Pure: no row is modified."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    if a.weekdays_only:
        keep, label = IR_WEEKDAYS, "weekdays (Sat–Wed)"
    elif a.weekend_only:
        keep, label = IR_WEEKEND, "weekend (Thu–Fri)"
    elif a.days:
        keep = frozenset(int(x) for x in a.days.split(",") if x.strip())
        if not keep or any(d < 1 or d > 7 for d in keep):
            raise SystemExit("--days must be ISO weekdays 1..7")
        label = "days " + ",".join(str(d) for d in sorted(keep))
    else:
        return rows, "all days"
    tz = ZoneInfo(a.tz)
    out = [r for r in rows if datetime.fromtimestamp(int(r["ts"]), tz=UTC).astimezone(tz).isoweekday() in keep]
    return out, f"{label} · {a.tz}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("db", type=Path)
    ap.add_argument("--tf", default="15m")
    ap.add_argument("--since")
    ap.add_argument("--last-days", type=float, metavar="N",
                    help="window of the last N days (combines with --since: the later of the two wins)")
    ap.add_argument("--md", type=Path)
    ap.add_argument("--exclude", default="", help="comma-separated symbols to drop (e.g. a single pump that dominates 24h)")
    add_day_args(ap)
    a = ap.parse_args()
    since = _epoch(a.since) if a.since else 0
    if a.last_days is not None:
        since = max(since, int(datetime.now(UTC).timestamp() - a.last_days * 86400))

    rows = load(a.db, a.tf, since=since)
    rows, day_label = day_filter(rows, a)
    if a.exclude:
        drop = {x.strip().upper() for x in a.exclude.split(",") if x.strip()}
        rows = [r for r in rows if r["symbol"].upper() not in drop]
    rows, quality = price_evidence_filter(rows)
    # diagnostics.%B lives in features; load() drops it, so read it again cheaply
    conn = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    pb = {}
    for sid, feat in conn.execute(
        "SELECT id, features FROM signal_log WHERE timeframe=? AND ts>=? AND direction='LONG'", (a.tf, since)
    ):
        with contextlib.suppress(json.JSONDecodeError):
            pb[sid] = (json.loads(feat or "{}").get("diagnostics") or {}).get("pctB")
    conn.close()
    for r in rows:
        r["pctB"] = pb.get(r["id"])

    timeline = from_database(a.db, a.tf)
    seam_forward = attach_forward_returns(rows, observations=timeline)
    seam_lookback = attach_lookback(rows, observations=timeline)
    all_depth = attach_depth(a.db, rows, a.tf)
    contracts = sorted({r["contract"] for r in rows}, key=label)
    rep = evaluate(rows, day_label, quality, all_depth)
    rep["mixed_contracts"] = len(contracts) > 1
    rep["seams"] = {"forward": seam_forward, "lookback": seam_lookback}
    if len(contracts) > 1:
        rep["by_contract"] = []
        for contract in contracts:
            cohort = [r for r in rows if r["contract"] == contract]
            sub = evaluate(cohort, day_label, None, all_depth)
            sub["seams"] = {"forward": {h: sum(r["fwd_seams"][h] for r in cohort) for h in ("1h", "4h", "24h")},
                            "lookback": {h: sum(r["back_seams"][h] for r in cohort) for h in LOOKBACKS}}
            rep["by_contract"].append({"contract": contract, "report": sub})
    md = render(rep, str(a.db), a.since)
    if a.md:
        a.md.write_text(md, encoding="utf-8")
    print(md)
    return 0


def evaluate(rows: list[dict], day_label: str, quality: dict | None, all_depth: list[float]) -> dict:
    longs = [r for r in rows if r["direction"] == "LONG"]
    rep = {
        "rows": len(rows), "longs": len(longs), "day_filter": day_label, "price_contract_quality": quality,
        "base": summarise(longs)["all"],
        "run_atr": bucket(longs, lambda r: r["run_atr"], [0, 1, 2, 3], ["<0 (down)", "0–1 ATR", "1–2 ATR", "2–3 ATR", "≥3 ATR"]),
        "back_4h_pct": bucket(longs, lambda r: r["back"].get("4h"), [0, 3, 6, 10], ["<0%", "0–3%", "3–6%", "6–10%", "≥10%"]),
        "pctB": bucket(longs, pctB, [0.8, 1.0, 1.1], ["<0.8", "0.8–1.0", "1.0–1.1", "≥1.1"]),
        "depth": bucket(longs, lambda r: r["depth"], [1000, 2500, 5000, 20000], ["<1k", "1k–2.5k", "2.5k–5k", "5k–20k", "≥20k"]),
        "depth_quantiles": {
            q: round(statistics.quantiles(all_depth, n=100)[int(q[1:]) - 1], 0) for q in ("p05", "p10", "p25", "p50")
        } if len(all_depth) > 100 else {},
        "depth_rows": len(all_depth),
    }
    # what a combined rule would have removed
    for name, pred in {
        "chase: run_4h ≥ 2 ATR": lambda r: (r["run_atr"] or 0) >= 2,
        "chase: %B ≥ 1.0": lambda r: (r["pctB"] or 0) >= 1.0,
        "depth < p10": lambda r: r["depth"] is not None and rep["depth_quantiles"] and r["depth"] < rep["depth_quantiles"]["p10"],
        "either chase rule": lambda r: (r["run_atr"] or 0) >= 2 or (r["pctB"] or 0) >= 1.0,
        "either chase or depth<p10": lambda r: (r["run_atr"] or 0) >= 2 or (r["pctB"] or 0) >= 1.0
        or (r["depth"] is not None and rep["depth_quantiles"] and r["depth"] < rep["depth_quantiles"]["p10"]),
    }.items():
        removed = [r for r in longs if pred(r)]
        kept = [r for r in longs if not pred(r)]
        rep.setdefault("rules", {})[name] = {"removed": summarise(removed)["all"], "kept": summarise(kept)["all"]}

    return rep


def fmt(s: dict) -> str:
    def cell(value, n):
        return f"{'—' if value is None else value} (n={n})"
    paired_gross = "—" if s['H1_paired_gross'] is None else s['H1_paired_gross']
    paired_net = "—" if s['H1_paired_net'] is None else s['H1_paired_net']
    return (f"{s['n']} | {cell(s['1h'], s['n1h'])} | {cell(s['4h'], s['n4h'])} | "
            f"{cell(s['24h'], s['n24h'])} | {cell(s['H1_stop'], s['H1_stop_n'])} | "
            f"{cell(s['H1_R'], s['H1_R_n'])} | {cell(s['H1_R_net'], s['H1_R_net_n'])} | "
            f"{paired_gross} / {paired_net} (n={s['H1_paired_n']})")


def render(rep: dict, db: str, since: str | None) -> str:
    L = [f"# Chase / depth backfill — `{db}`" + (f" since {since}" if since else ""), ""]
    L.append(f"rows {rep['rows']} · live LONGs **{rep['longs']}** · depth rows {rep['depth_rows']} · days: {rep.get('day_filter', 'all days')}")
    L.append("")
    if rep.get("mixed_contracts"):
        L += ["**EXPLORATORY MIXED-CONTRACT AGGREGATE: not qualified contract-specific evidence; see sections below.**", ""]
    if "seams" in rep:
        L += [f"Observed contract-seam exclusions: {rep['seams']}; signal-log observations only, not unobserved transitions or outcome candle provenance.", ""]
    quality = rep.get("price_contract_quality")
    if quality is not None:
        L.append(f"Price-contract filter: excluded {quality['excluded_irt_rows']} IRT rows "
                 f"of {quality['selected_rows_before_price_filter']} selected before filtering; "
                 f"contracts before filtering: {quality['contracts_before_filter']}. "
                 "Non-IRT NULL contracts remain a separate legacy cohort. "
                 "Depth quantiles describe all scanned depth rows, not this filtered cohort.")
        L.append("")
    hdr = "| bucket | n | 1h % (n) | 4h % (n) | 24h % (n) | H1 stop (n) | H1 R̄ (n) | H1 R̄net (n) | paired gross / net (n) |\n|---|---|---|---|---|---|---|---|---|"
    L += ["## baseline (all live LONGs)", hdr, f"| all | {fmt(rep['base'])} |", ""]
    for key, title in (("run_atr", "## run-up over the previous 4h, in ATRs"),
                       ("back_4h_pct", "## run-up over the previous 4h, in %"),
                       ("pctB", "## Bollinger %B at issue"),
                       ("depth", "## order-book depth ±1% (USD) at issue")):
        L += [title, hdr]
        for lab, s in rep[key].items():
            L.append(f"| {lab} | {fmt(s)} |")
        L.append("")
    if rep["depth_quantiles"]:
        L.append("depth quantiles over every scanned row: " + ", ".join(f"{k}={v:.0f}" for k, v in rep["depth_quantiles"].items()))
        L.append("")
    L += ["## rules — what each would have removed vs kept", "| rule | side | n | 1h % (n) | 4h % (n) | 24h % (n) | H1 stop (n) | H1 R̄ (n) | H1 R̄net (n) | paired gross / net (n) |", "|---|---|---|---|---|---|---|---|---|---|"]
    for name, rk in rep.get("rules", {}).items():
        L.append(f"| {name} | removed | {fmt(rk['removed'])} |")
        L.append(f"| | kept | {fmt(rk['kept'])} |")
    L += ["", "Forward returns come from the journal's own price series (±20 min, per price contract); "
          "H1 stop/R̄ and R̄net from `signal_outcomes`; net uses each recorded fee assumption, missing net is not imputed; paired gross/net use identical outcomes. Read-only; nothing here changes behaviour."]
    for sub in rep.get("by_contract", []):
        L += ["", f"## Contract cohort: `{label(sub['contract'])}`", "", render(sub["report"], db, since)]
    return "\n".join(L)


if __name__ == "__main__":
    raise SystemExit(main())
