#!/usr/bin/env python3
"""Retrospective evaluation of the ADR-0051 shadow arms on an existing journal.

Read-only. The point: every input the shadow arms need (`ta_score`, `fa_score`,
`liquidity_score`, `veto_severe`, the live direction) is already stored on each
`signal_log` row, so arms B and D can be re-scored over the whole journal today
instead of waiting for the live recorder to accumulate rows. Forward returns come
from the journal itself as well: the same symbol is re-scored every ~15 minutes,
and its `entry` (plan price ≈ last close) is a price series with gaps. That gives
a horizon return for **every** row — including the NEUTRAL rows an arm would have
promoted, which the LONG-only resolver never touched.

What this can and cannot say
----------------------------
* Can: per arm, how many LONGs it would have issued, their mean forward return at
  1h/4h/24h (gross and net of the 0.4 % round trip), hit rate, and the Spearman IC
  of the arm's composite against forward return. Same bars, same symbols, so the
  arms are directly comparable with the live rule.
* Cannot: simulate a stop path (close-only series). The historical live outcome
  does not persist resolution risk_k, so a k=3 bound cannot be inferred. Arm C (live + market regime) needs the market regime that only ships in
  2.5.1 — it is reported as "not backfillable".
* This is a *development* estimate: the arms were defined on 6 Nov with this
  data in view. The frozen holdout (2026-11-10T07:20Z onward) is the test.

Usage:
    python3 scripts/shadow_backfill.py /path/to/journal.db [--tf 15m] [--md out.md]
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))
from datetime import UTC, datetime

import shadow_arms
from price_contract_observations import from_database, from_rows, label
from units import IRT_PRICE_CONTRACT

FEE_RT_PCT = 0.4
HORIZONS = {"1h": 3600, "4h": 14400, "24h": 86400}
TOLERANCE_S = 20 * 60


def _epoch(iso: str) -> int:
    from datetime import datetime
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(UTC).timestamp())


def _spearman(x: list[float], y: list[float]) -> float | None:
    n = len(x)
    if n < 30:
        return None

    def ranks(v: list[float]) -> list[float]:
        order = sorted(range(n), key=lambda i: v[i])
        r = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and v[order[j + 1]] == v[order[i]]:
                j += 1
            for k in range(i, j + 1):
                r[order[k]] = (i + j) / 2 + 1
            i = j + 1
        return r

    rx, ry = ranks(x), ranks(y)
    mx, my = sum(rx) / n, sum(ry) / n
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    vx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    vy = math.sqrt(sum((b - my) ** 2 for b in ry))
    return cov / (vx * vy) if vx and vy else None


def load(db: Path, tf: str, since: int = 0, until: int | None = None) -> list[dict]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    cols = {r[1] for r in conn.execute("PRAGMA table_info(signal_log)")}
    contract_expr = "price_contract" if "price_contract" in cols else "NULL AS price_contract"
    cycle_expr = "scan_cycle_id" if "scan_cycle_id" in cols else "NULL AS scan_cycle_id"
    rows = conn.execute(
        "SELECT id, ts, symbol, direction, ta_score, fa_score, liquidity_score, composite, "
        f"entry, stop, atr, features, {cycle_expr}, {contract_expr} FROM signal_log "
        "WHERE timeframe=? AND origin='live' AND voided_at IS NULL AND entry > 0 AND ts >= ? AND ts < ? ORDER BY ts",
        (tf, since, until if until is not None else 2**62),
    ).fetchall()
    out = []
    for r in rows:
        feat = json.loads(r["features"] or "{}")
        out.append({
            "id": r["id"], "ts": int(r["ts"]), "symbol": r["symbol"], "direction": r["direction"],
            "score": r["ta_score"], "fa_score": r["fa_score"], "liquidity_score": r["liquidity_score"],
            "composite": r["composite"], "entry": float(r["entry"]), "stop": r["stop"], "atr": r["atr"],
            "veto_severe": feat.get("veto_severe"), "cycle": r["scan_cycle_id"],
            # 2.5.2 (item 8): what E_nochase reads. Rows written before 2.5.2 have
            # pctB but no run4h_atr; the arm then judges on %B alone.
            "diagnostics": {k: (feat.get("diagnostics") or {}).get(k) for k in ("pctB", "run4h_atr")},
            "contract": r["price_contract"],
        })
    outcomes = {}
    outcome_cols = {r[1] for r in conn.execute("PRAGMA table_info(signal_outcomes)")}
    net_col = "r_net" if "r_net" in outcome_cols else "NULL AS r_net"
    for o in conn.execute(
        "SELECT signal_id, horizon_key, mae_pct, mfe_pct, hit_sl, hit_tp1, r_multiple, return_pct, "
        f"{net_col} FROM signal_outcomes"
    ):
        outcomes[(o["signal_id"], o["horizon_key"])] = dict(o)
    conn.close()
    for r in out:
        r["outcomes"] = {h: outcomes.get((r["id"], h)) for h in ("H1", "H2")}
    return out


def price_evidence_filter(rows: list[dict]) -> tuple[list[dict], dict]:
    """Separate ineligible IRT history without guessing or rewriting its units.

    Apply after day/symbol filters so the exclusion count refers to this report.
    The raw loader deliberately remains available to callers who need audit rows.
    """
    eligible = [r for r in rows if not r["symbol"].upper().endswith("IRT")
                or r["contract"] == IRT_PRICE_CONTRACT]
    counts: dict[str | None, int] = defaultdict(int)
    for r in rows:
        counts[r["contract"]] += 1
    return eligible, {"selected_rows_before_price_filter": len(rows),
                      "excluded_irt_rows": len(rows) - len(eligible),
                      "contracts_before_filter": [{"contract": key, "count": counts[key]}
                                                  for key in sorted(counts, key=label)]}


def attach_forward_returns(rows: list[dict], *, observations=None) -> dict:
    series: dict[tuple[str, str], tuple[list[int], list[float]]] = {}
    # Keyed by (symbol, price contract): the IRT quote moved from rial to toman
    # mid-journal, and a return across that seam is a factor of ten, not a move.
    by_sym: dict[tuple[str, str], list[tuple[int, float]]] = defaultdict(list)
    for r in rows:
        by_sym[(r["symbol"], r["contract"])].append((r["ts"], r["entry"]))
    for sym, pts in by_sym.items():
        pts.sort()
        series[sym] = ([p[0] for p in pts], [p[1] for p in pts])
    timeline = observations if observations is not None else from_rows(rows)
    excluded = dict.fromkeys(HORIZONS, 0)
    for r in rows:
        ts_list, px = series[(r["symbol"], r["contract"])]
        r["fwd"] = {}
        r["fwd_seams"] = {}
        for name, secs in HORIZONS.items():
            target = r["ts"] + secs
            i = bisect.bisect_left(ts_list, target - TOLERANCE_S)
            best = None
            while i < len(ts_list) and ts_list[i] <= target + TOLERANCE_S:
                if best is None or abs(ts_list[i] - target) < abs(ts_list[best] - target):
                    best = i
                i += 1
            seam = best is not None and timeline.crosses(r["symbol"], r["contract"], r["ts"], ts_list[best])
            r["fwd_seams"][name] = bool(seam)
            if seam:
                excluded[name] += 1
            v = None if best is None or seam else (px[best] / r["entry"] - 1) * 100
            # A 15m crypto bar does not move 50 %: anything beyond is a quote
            # glitch or a contract seam the label missed. Drop, do not clip.
            r["fwd"][name] = None if v is None or abs(v) > 50 else v
    return excluded


def membership_groups(rows: list[dict]) -> dict[str, str]:
    per_cycle: dict[int, set[str]] = defaultdict(set)
    for r in rows:
        if r["cycle"] is not None:
            per_cycle[r["cycle"]].add(r["symbol"])
    full = [c for c, syms in per_cycle.items() if len(syms) >= 37]
    n = len(full)
    count: dict[str, int] = defaultdict(int)
    for c in full:
        for s in per_cycle[c]:
            count[s] += 1
    groups = {}
    for s, v in count.items():
        groups[s] = "core" if v >= 0.9 * n else ("mid" if v >= 0.5 * n else "transient")
    return groups


def arm_directions(r: dict) -> dict[str, tuple[str, float | None]]:
    scored = shadow_arms.score(r, None)
    out = {"live": (r["direction"], r["composite"])}
    for arm in ("B_fa_liq", "D_comp", "E_nochase"):
        out[arm] = (scored[arm]["direction"], scored[arm]["composite"])
    out["TA_only"] = ("LONG" if (r["score"] or 0) >= shadow_arms.LONG_MIN and not r["veto_severe"] else "NEUTRAL", r["score"])
    # Baselines: every row (the universe itself) and the live EXIT rows. An arm
    # that does not beat "all rows" has no selection value whatever its sign.
    out["ALL_rows"] = ("LONG", r["composite"])
    out["live_EXIT"] = ("LONG" if r["direction"] == "EXIT" else "NEUTRAL", r["composite"])
    return out


def mean(v: list[float]) -> float:
    return sum(v) / len(v)


def evaluate(rows: list[dict], *, membership_rows: list[dict] | None = None) -> dict:
    # Universe membership is a symbol/cycle property, not a price measurement.
    # Classify from pre-price-filter rows; returns remain price-filtered.
    reference = rows if membership_rows is None else membership_rows
    groups = membership_groups(reference)
    cycles: dict[object, set[str]] = defaultdict(set)
    for row in reference:
        if row["cycle"] is not None:
            cycles[row["cycle"]].add(row["symbol"])
    membership_quality = {
        "reference_policy": "live non-void selected timeframe/window/day rows with positive entry, before price-contract filtering; recorded-row heuristic, not independent universe proof",
        "reference_rows": len(reference),
        "observed_cycles": len(cycles),
        "full_cycles_37_plus": sum(len(symbols) >= 37 for symbols in cycles.values()),
        "unclassified_reference_rows": sum(r["symbol"] not in groups for r in reference),
        "unclassified_reference_symbols": len({r["symbol"] for r in reference if r["symbol"] not in groups}),
        "unclassified_signal_rows": sum(r["symbol"] not in groups for r in rows),
        "unclassified_symbols": len({r["symbol"] for r in rows if r["symbol"] not in groups}),
    }
    arms = ("live", "E_nochase", "D_comp", "B_fa_liq", "TA_only", "ALL_rows", "live_EXIT")
    def _fresh() -> dict[str, Any]:
        return {"long": 0, "fwd": {h: [] for h in HORIZONS}, "ic_x": {h: [] for h in HORIZONS},
                "ic_y": {h: [] for h in HORIZONS}, "by_group": defaultdict(lambda: {h: [] for h in HORIZONS})}
    stats: dict[str, dict[str, Any]] = {a: _fresh() for a in arms}
    overlap: dict[tuple[str, ...], int] = defaultdict(int)
    for r in rows:
        dirs = arm_directions(r)
        key = tuple(a for a in arms[:5] if dirs[a][0] == "LONG")
        overlap[key] += 1
        for a in arms:
            d, comp = dirs[a]
            for h, v in r["fwd"].items():
                if v is None or comp is None:
                    continue
                stats[a]["ic_x"][h].append(float(comp))
                stats[a]["ic_y"][h].append(v)
            if d != "LONG":
                continue
            stats[a]["long"] += 1
            for h, v in r["fwd"].items():
                if v is not None:
                    stats[a]["fwd"][h].append(v)
                    stats[a]["by_group"][groups.get(r["symbol"], "?")][h].append(v)
    report: dict[str, Any] = {"rows": len(rows), "arms": {}, "overlap": {}, "membership_quality": membership_quality}
    for a in arms:
        s = stats[a]
        # Keep unknown visible in JSON even when it has no usable return.
        s["by_group"]["?"]
        report["arms"][a] = {
            "long": s["long"],
            "long_share_pct": round(100 * s["long"] / len(rows), 2) if rows else None,
            "fwd": {h: {"n": len(v), "mean_pct": None if not v else round(mean(v), 3),
                        "net_pct": None if not v else round(mean(v) - FEE_RT_PCT, 3),
                        "hit_rate_pct": None if not v else round(100 * sum(1 for x in v if x > 0) / len(v), 1)}
                    for h, v in s["fwd"].items()},
            "ic": {h: (None if (ic := _spearman(s["ic_x"][h], s["ic_y"][h])) is None else round(ic, 3))
                   for h in HORIZONS},
            "ic_n": {h: len(s["ic_x"][h]) for h in HORIZONS},
            "by_group": {g: {h: {"n": len(v), "mean_pct": None if not v else round(mean(v), 3)} for h, v in hv.items()}
                         for g, hv in s["by_group"].items()},
        }
    for key, n in sorted(overlap.items(), key=lambda kv: -kv[1]):
        if key:
            report["overlap"]["+".join(key)] = n
    # Historical live outcomes do not persist resolution risk_k. Even a recorded
    # signal stop/ATR identifies issuance geometry, not necessarily the k used
    # later by the resolver. Never label these outcomes k=2 or infer k=3 bounds.
    report["k3_bound"] = {
        "available": False,
        "stopped_at_k2_H2": None, "would_survive_k3": None, "share_pct": None,
        "survivors_24h_return_mean_pct": None, "survivors_mfe_mean_pct": None,
        "note": "unavailable: live outcome risk_k at resolution was not recorded; no k=2 assumption",
    }
    return report


def to_markdown(rep: dict, db: str) -> str:
    L = [f"# Shadow arms — retrospective on `{db}`", "",
         f"rows ({rep.get('timeframe', 'selected timeframe')}, live, non-void): **{rep['rows']}** · days: {rep.get('day_filter', 'all days')} · "
         f"horizons from the journal's own price series (±{TOLERANCE_S // 60} min) · fee round trip {FEE_RT_PCT}%", "",
         "| arm | LONGs | share | 1h mean | 1h net | 4h mean | 24h mean | 24h net | hit 24h | IC 1h | IC 24h |",
         "|---|---|---|---|---|---|---|---|---|---|---|"]
    def cell(value, n, *, percent=False):
        text = "—" if value is None else f"{value}{'%' if percent else ''}"
        return f"{text} (n={n})"

    for a, s in rep["arms"].items():
        f = s["fwd"]
        share = f"{s['long_share_pct']}%" if s["long_share_pct"] is not None else "—"
        L.append(f"| {a} | {s['long']} | {share} | {cell(f['1h']['mean_pct'], f['1h']['n'])} | "
                 f"{cell(f['1h']['net_pct'], f['1h']['n'])} | {cell(f['4h']['mean_pct'], f['4h']['n'])} | "
                 f"{cell(f['24h']['mean_pct'], f['24h']['n'])} | {cell(f['24h']['net_pct'], f['24h']['n'])} | "
                 f"{cell(f['24h']['hit_rate_pct'], f['24h']['n'], percent=True)} | "
                 f"{cell(s['ic']['1h'], s['ic_n']['1h'])} | {cell(s['ic']['24h'], s['ic_n']['24h'])} |")
    if rep.get("mixed_contracts"):
        L += ["", "**EXPLORATORY MIXED-CONTRACT AGGREGATE: not qualified for contract-specific evidence. See per-contract sections.**"]
    if "observed_seam_exclusions" in rep:
        L += ["", f"Observed contract-seam exclusions by horizon: {rep['observed_seam_exclusions']}. "
              "Only recorded signal-log labels are checked; unobserved transitions and outcome candle provenance remain unknown."]
    quality = rep.get("price_contract_quality")
    if quality is not None:
        L += ["", f"Price-contract filter: excluded {quality['excluded_irt_rows']} IRT rows "
              f"of {quality['selected_rows_before_price_filter']} selected before filtering; "
              f"contracts before filtering: {quality['contracts_before_filter']}. "
              "Non-IRT NULL contracts remain a separate legacy cohort."]
    slip = rep.get("stop_slip")
    if slip is not None:
        L += ["", "## realised stop slippage (paper book, sl-hit/trail closes)", ""]
        if slip.get("error") or not slip.get("n"):
            L.append("no usable close events" + (f" ({slip['error']})" if slip.get("error") else ""))
        else:
            p, r = slip["pct"], slip["r"]
            L.append(f"n **{slip['n']}** · mean {p['mean']:+.3f}% / median {p['median']:+.3f}% / p90 {p['p90']:+.3f}% of the stop · "
                     f"in R: mean {f'{r["mean"]:+.3f}' if r['mean'] is not None else '—'} (n={r['n']}) · worse-than-stop share {100 * p['worse_share']:.0f}%")
            L.append("paper slippage is separately sourced; it is not applied to the close-to-close arm returns above.")
    L += ["", "## LONG overlap between arms", ""]
    for k, n in rep["overlap"].items():
        L.append(f"- `{k}`: {n}")
    mq = rep.get("membership_quality", {})
    L += ["", "## By universe membership (24h mean %, n)", "",
          f"Membership reference: {mq.get('reference_rows', '—')} live non-void positive-entry pre-price-filter rows; "
          f"{mq.get('full_cycles_37_plus', '—')} of {mq.get('observed_cycles', '—')} observed cycles have ≥37 symbols; "
          f"unclassified reference rows={mq.get('unclassified_reference_rows', '—')}, "
          f"symbols={mq.get('unclassified_reference_symbols', '—')}; "
          f"unclassified analyzed rows={mq.get('unclassified_signal_rows', '—')}, "
          f"symbols={mq.get('unclassified_symbols', '—')}. "
          "Membership is a recorded-row heuristic, not independent universe proof. "
          + ("INSUFFICIENT: no cycle has ≥37 recorded symbols." if mq.get("full_cycles_37_plus") == 0 else ""), "",
          "| arm | core | mid | transient | unknown |", "|---|---|---|---|---|"]
    for a, s in rep["arms"].items():
        g = s["by_group"]
        cells = [cell(g[name]['24h']['mean_pct'], g[name]['24h']['n']) if name in g else "— (n=0)"
                 for name in ("core", "mid", "transient", "?")]
        L.append(f"| {a} | {cells[0]} | {cells[1]} | {cells[2]} | {cells[3]} |")
    k = rep["k3_bound"]
    L += ["", "## k=3 bound", "", f"- {k['note']}", ""]
    for sub in rep.get("by_contract", []):
        L += ["", f"## Contract cohort: `{label(sub['contract'])}`", "",
              to_markdown(sub["report"], db)]
    return "\n".join(L)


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


def paper_stop_slip(path: str, since: float | None) -> dict:
    """Realised stop slippage from the paper book (same reader as journal_diagnostic)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("journal_diagnostic", Path(__file__).with_name("journal_diagnostic.py"))
    jd = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(jd)
    try:
        with open(path, encoding="utf-8") as fh:
            orders = (json.load(fh) or {}).get("orders") or []
    except (OSError, ValueError) as e:
        return {"error": str(e), "n": 0}
    return jd.stop_slip_stats(orders, since=since)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db", type=Path)
    ap.add_argument("--tf", default="15m")
    ap.add_argument("--md", type=Path, help="write a Markdown report here")
    ap.add_argument("--json", action="store_true", help="print JSON instead of Markdown")
    ap.add_argument("--since", help="ISO-8601 UTC lower bound on signal ts, e.g. 2026-11-05T07:19:52Z")
    ap.add_argument("--until", help="ISO-8601 UTC upper bound (exclusive)")
    ap.add_argument("--last-days", type=float, metavar="N",
                    help="window of the last N days (combines with --since: the later of the two wins)")
    add_day_args(ap)
    ap.add_argument("--paper", help="copy of paper_state.json: adds the realised stop-slippage block (2.5.2, item 9)")
    a = ap.parse_args()
    since = _epoch(a.since) if a.since else 0
    if a.last_days is not None:
        since = max(since, int(datetime.now(UTC).timestamp() - a.last_days * 86400))
    until = _epoch(a.until) if a.until else None
    rows = load(a.db, a.tf, since=since, until=until)
    rows, day_label = day_filter(rows, a)
    membership_rows = rows
    rows, quality = price_evidence_filter(rows)
    timeline = from_database(a.db, a.tf)
    seam_counts = attach_forward_returns(rows, observations=timeline)
    rep = evaluate(rows, membership_rows=membership_rows)
    contracts = sorted({r["contract"] for r in rows}, key=label)
    rep["mixed_contracts"] = len(contracts) > 1
    rep["observed_seam_exclusions"] = seam_counts
    if len(contracts) > 1:
        rep["by_contract"] = []
        for contract in contracts:
            sub = evaluate([r for r in rows if r["contract"] == contract], membership_rows=membership_rows)
            sub["day_filter"] = day_label
            sub["timeframe"] = a.tf
            sub["observed_seam_exclusions"] = {h: sum(r["fwd_seams"][h] for r in rows if r["contract"] == contract) for h in HORIZONS}
            rep["by_contract"].append({"contract": contract, "report": sub})
    rep["day_filter"] = day_label
    rep["timeframe"] = a.tf
    rep["price_contract_quality"] = quality
    if a.paper:
        rep["stop_slip"] = paper_stop_slip(a.paper, since if since else None)
    md = to_markdown(rep, a.db.name)
    if a.md:
        a.md.write_text(md, encoding="utf-8")
    print(json.dumps(rep, indent=1, ensure_ascii=False) if a.json else md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
