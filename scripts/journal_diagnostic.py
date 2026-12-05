#!/usr/bin/env python3
"""Read-only diagnostic over a copy of ``journal.db``.

Answers "is the edge slow or wrong?" with the four views that mattered on
2026-11-06 (docs/analysis/journal-diagnostic-2026-11-06.md):

1. forward return of the signal price series by engine label — separates
   "the market fell" from "our LONG picks were worse than the rest";
2. Spearman IC of each score component against the 1h return;
3. exit-reason mix and independently counted and paired gross/net outcomes;
4. per-symbol 1h return after LONG.

Run it on a **copy**, never on the live file::

    python3 scripts/journal_diagnostic.py /path/to/journal.db [--since 2026-11-04T15:00Z]
    python3 scripts/journal_diagnostic.py journal.db --hash e00e9f17844da0c7 --hash 0337bc4e6ff384ff

Only SELECTs are issued; the connection is opened read-only.
"""
from __future__ import annotations

import argparse
import math
import sqlite3
import statistics as st
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path as _Path


def r_summary(outcomes: list[tuple[float | None, float | None, int | None]]) -> dict:
    """Gross/net and stop-rate denominators; paired fee comparison is same-row only."""
    gross = [g for g, _, _ in outcomes if g is not None]
    net = [n for _, n, _ in outcomes if n is not None]
    paired = [(g, n) for g, n, _ in outcomes if g is not None and n is not None]
    stops = [stop for _, _, stop in outcomes if stop in (0, 1)]
    return {"gross": st.mean(gross) if gross else None, "gross_n": len(gross),
            "net": st.mean(net) if net else None, "net_n": len(net),
            "paired_gross": st.mean(g for g, _ in paired) if paired else None,
            "paired_net": st.mean(n for _, n in paired) if paired else None,
            "paired_n": len(paired),
            "stop_pct": 100 * st.mean(stops) if stops else None, "stop_n": len(stops)}


def fmt_r_summary(summary: dict) -> str:
    def avg(key):
        value = summary[key]
        return f"{value:+.3f}" if value is not None else "—"
    stop = f"{summary['stop_pct']:.1f}%" if summary["stop_pct"] is not None else "—"
    return (f"gross={avg('gross')} (n={summary['gross_n']}) "
            f"net={avg('net')} (n={summary['net_n']}) "
            f"paired gross={avg('paired_gross')} net={avg('paired_net')} (n={summary['paired_n']}) "
            f"stop={stop} (n={summary['stop_n']})")


def spearman(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None

    def ranks(v: list[float]) -> list[float]:
        order = sorted(range(n), key=lambda i: v[i])
        out = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and v[order[j + 1]] == v[order[i]]:
                j += 1
            avg = (i + j) / 2
            for k in range(i, j + 1):
                out[order[k]] = avg
            i = j + 1
        return out

    rx, ry = ranks(xs), ranks(ys)
    mx, my = st.mean(rx), st.mean(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    return num / den if den else None


def parse_since(text: str | None) -> int | None:
    if not text:
        return None
    text = text.replace("Z", "+00:00")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


def reject_counts(orders: list[dict], *, since: float | None = None) -> dict:
    """Same shape as server/diagnostics.reject_counts; duplicated so the script
    stays runnable on a copy of the state file without the server on sys.path."""
    by_reason: dict[str, int] = {}
    by_source: dict[str, int] = {}
    by_rs: dict[str, dict[str, int]] = {}
    by_day: dict[str, int] = {}
    total = 0
    for ev in orders:
        if not isinstance(ev, dict) or ev.get("kind") != "reject":
            continue
        try:
            ts = float(ev.get("ts"))
        except (TypeError, ValueError):
            continue
        if since is not None and ts < since:
            continue
        extra = ev.get("extra") if isinstance(ev.get("extra"), dict) else {}
        reason = str(extra.get("reason") or "?")
        source = str(extra.get("source") or "?").upper()
        total += 1
        by_reason[reason] = by_reason.get(reason, 0) + 1
        by_source[source] = by_source.get(source, 0) + 1
        by_rs.setdefault(reason, {})
        by_rs[reason][source] = by_rs[reason].get(source, 0) + 1
        day = datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")
        by_day[day] = by_day.get(day, 0) + 1
    def order(d):
        return dict(sorted(d.items(), key=lambda kv: (-kv[1], kv[0])))
    return {"total": total, "by_reason": order(by_reason), "by_source": order(by_source),
            "by_reason_source": {k: order(v) for k, v in by_rs.items()}, "by_day": dict(sorted(by_day.items()))}


def stop_slip_stats(orders: list[dict], *, since: float | None = None) -> dict:
    """Stop slippage from paper `close`/`partial` events with a stop reason.

    Reads `stop_slip_pct` / `stop_slip_r` written by the broker since 2.5.2;
    older close events (no field) are counted in `legacy` and skipped.
    """
    pct: list[float] = []
    rr: list[float] = []
    legacy = 0
    by_reason: dict[str, list[float]] = {}
    for ev in orders:
        if not isinstance(ev, dict) or ev.get("kind") not in ("close", "partial"):
            continue
        extra = ev.get("extra") if isinstance(ev.get("extra"), dict) else {}
        if extra.get("reason") not in ("sl-hit", "trail"):
            continue
        try:
            ts = float(ev.get("ts"))
        except (TypeError, ValueError):
            continue
        if since is not None and ts < since:
            continue
        p = extra.get("stop_slip_pct")
        if not isinstance(p, (int, float)):
            legacy += 1
            continue
        pct.append(float(p))
        by_reason.setdefault(str(extra.get("reason")), []).append(float(p))
        r = extra.get("stop_slip_r")
        if isinstance(r, (int, float)):
            rr.append(float(r))

    def q(v: list[float], f: float) -> float | None:
        if not v:
            return None
        v = sorted(v)
        k = min(len(v) - 1, max(0, round(f * (len(v) - 1))))
        return v[k]

    return {"n": len(pct), "legacy": legacy,
            "pct": {"mean": st.mean(pct) if pct else None, "median": q(pct, 0.5), "p90": q(pct, 0.9),
                    "worse_share": (sum(1 for x in pct if x > 0) / len(pct)) if pct else None},
            "r": {"n": len(rr), "mean": st.mean(rr) if rr else None, "median": q(rr, 0.5), "p90": q(rr, 0.9)},
            "by_reason": {k: {"n": len(v), "mean": st.mean(v)} for k, v in by_reason.items()}}


def print_stop_slip(orders: list[dict], since: int | None) -> None:
    c = stop_slip_stats(orders, since=since)
    print(f"\n7) stop slippage (item 9): exit fill vs model stop on sl-hit/trail closes — n={c['n']}"
          + (f", {c['legacy']} older close(s) without the field skipped" if c["legacy"] else ""))
    if not c["n"]:
        print("  none")
        return
    p, r = c["pct"], c["r"]
    def f(x: float | None, d: int = 3) -> str:
        return "—" if x is None else f"{x:+.{d}f}"
    print(f"  in % of stop:  mean {f(p['mean'])}  median {f(p['median'])}  p90 {f(p['p90'])}  "
          f"worse-than-stop share {100 * p['worse_share']:.0f}%")
    print(f"  in R (entry→stop): n={r['n']} mean {f(r['mean'])}  median {f(r['median'])}  p90 {f(r['p90'])}")
    for k, v in c["by_reason"].items():
        print(f"  {k:8s} n={v['n']:3d}  mean {v['mean']:+.3f}%")
    print("  positive = filled past the stop; paper slippage is separate and is not a measured correction to sections 3/5.")


def print_paper_rejects(path: str, since: int | None) -> None:
    import json as _pj
    try:
        with open(path, encoding="utf-8") as fh:
            state = _pj.load(fh)
    except (OSError, ValueError) as e:
        print(f"\n6) paper rejects: cannot read {path}: {e}")
        return
    orders = state.get("orders") or []
    c = reject_counts(orders, since=since)
    kept = len(orders)
    print(f"\n6) paper rejects by reason × source (item 7) — {c['total']} reject(s)"
          f"{' since ' + datetime.fromtimestamp(since, UTC).strftime('%Y-%m-%d %H:%MZ') if since else ''};"
          f" the file keeps the last {kept} event(s) only, older rejects are gone")
    if not c["total"]:
        print("  none")
        print_stop_slip(orders, since)   # section 7 does not depend on section 6 having rows
        return
    sources = list(c["by_source"])
    print(f"  {'reason':28s} {'total':>5s}  " + " ".join(f"{src:>7s}" for src in sources))
    for reason, n in c["by_reason"].items():
        row = c["by_reason_source"].get(reason, {})
        print(f"  {reason:28s} {n:5d}  " + " ".join(f"{row.get(src, 0):7d}" for src in sources))
    queue_total = c["by_source"].get("QUEUE", 0)
    pre = sum(1 for ev in orders if isinstance(ev, dict) and ev.get("kind") == "reject"
              and (ev.get("extra") or {}).get("source") == "QUEUE" and (ev.get("extra") or {}).get("pre_broker")
              and (since is None or float(ev.get("ts") or 0) >= since))
    print(f"  approvals that never became orders: {queue_total} (of which {pre} refused before the broker: "
          f"queue clock / stale scan / moved price)")
    print("  by day: " + ", ".join(f"{d} {n}" for d, n in c["by_day"].items()))
    print("  read: '?' source = events written before 2.5.2; counts are from the state file's rolling window, not a ledger.")
    print_stop_slip(orders, since)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db")
    ap.add_argument("--since", help="ISO time; ignore signals before it")
    ap.add_argument("--last-hours", type=float, metavar="N",
                    help="ignore signals before now - N hours (combines with --since: the later of the two wins)")
    ap.add_argument("--hash", action="append", default=[], help="config_hash to include (repeatable)")
    ap.add_argument("--tf", default="15m")
    ap.add_argument("--paper", help="copy of paper_state.json: adds section 6, rejects by reason × source (2.5.2, item 7)")
    args = ap.parse_args()
    return report(args)


def report(args) -> int:
    # One cutoff and one SQLite read snapshot across aggregate and all slices.
    since = parse_since(args.since)
    if args.last_hours is not None:
        horizon = int(datetime.now(UTC).timestamp() - args.last_hours * 3600)
        since = max(since or 0, horizon) or None
    conn = sqlite3.connect(_Path(args.db).resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")
        return _report(args, conn, since)
    finally:
        conn.close()


def _report(args, conn, since, *, contract_slice=False, contract=None) -> int:
    sys.path.insert(0, str(_Path(__file__).resolve().parent))
    from price_contract_observations import from_connection, label

    where = ["timeframe = ?", "entry > 0"]
    params: list[object] = [args.tf]
    if since:
        where.append("ts >= ?")
        params.append(since)
    if args.hash:
        where.append("config_hash IN ({})".format(",".join("?" * len(args.hash))))
        params.extend(args.hash)
    sel = " AND ".join(where)

    # Pre-migration databases lack this column. Treat their IRT prices as
    # unqualified rather than guessing their unit or changing the database.
    signal_columns = {r[1] for r in conn.execute("PRAGMA table_info(signal_log)")}
    contract_expr = "price_contract" if "price_contract" in signal_columns else "NULL AS price_contract"
    rows = conn.execute(
        f"SELECT id, ts, symbol, direction, entry, stop, composite, ta_score, fa_score, liquidity_score,"
        f" regime, rank_in_cycle, voided_at, {contract_expr} FROM signal_log WHERE {sel} ORDER BY symbol, ts", params
    ).fetchall()
    all_selected_rows = rows
    if contract_slice:
        rows = [r for r in rows if r["price_contract"] == contract]
    if not rows:
        gate_sel = " AND ".join(x for x in where if x != "entry > 0")
        window_rows = conn.execute(f"SELECT ts, symbol FROM signal_log WHERE {gate_sel}", params).fetchall()
        if not window_rows:
            print("no signals match", file=sys.stderr)
            return 1
        # The gate audit does not need a usable price. Keep running even when
        # every selected row lacks a positive entry.
        lo, hi = min(r["ts"] for r in window_rows), max(r["ts"] for r in window_rows)
    else:
        lo, hi = min(r["ts"] for r in rows), max(r["ts"] for r in rows)
    # ADR-0052: say which side of the frozen holdout this run is on. The
    # cutoff lives in journal_meta; the report never moves it.
    _h = conn.execute("SELECT value FROM journal_meta WHERE key='holdout_cutoff'").fetchone()
    if _h:
        import json as _hj
        _cut = int(_hj.loads(_h[0])["cutoff_ts"])
        _since = since
        print(f"holdout cutoff: {datetime.fromtimestamp(_cut, UTC).isoformat()}  "
              f"({'this window is HELD OUT (post-cutoff)' if (_since or 0) >= _cut else 'this window includes IN-SAMPLE rows — compare per side'})")
    else:
        print("holdout cutoff: not frozen (scripts/journal_holdout.py freeze --at …)")
    print(f"signals: {len(rows)}  range: {datetime.fromtimestamp(lo, UTC):%Y-%m-%d %H:%MZ} → "
          f"{datetime.fromtimestamp(hi, UTC):%Y-%m-%d %H:%MZ}  symbols: {len({r['symbol'] for r in rows})}")

    # 1. Reject observed contract seams. IRT evidence is
    # eligible only under the current normalized contract, as in signal_evidence;
    # NULL non-IRT contracts remain a distinct legacy cohort, not usdt-v1.
    sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "server"))
    from units import IRT_PRICE_CONTRACT

    def eligible(r) -> bool:
        return not r["symbol"].upper().endswith("IRT") or r["price_contract"] == IRT_PRICE_CONTRACT

    series: dict[tuple[str, str | None], dict[int, float]] = defaultdict(dict)
    all_rows = conn.execute(
        f"SELECT ts, symbol, entry, {contract_expr} FROM signal_log "
        "WHERE timeframe=? AND entry>0 AND origin='live' AND voided_at IS NULL", (args.tf,)
    ).fetchall()
    for r in all_rows:
        if eligible(r):
            series[(r["symbol"], r["price_contract"])][int(r["ts"])] = float(r["entry"])

    timeline = from_connection(conn, args.tf)

    def fwd(r, h: int) -> float | None:
        if not eligible(r):
            return None
        points = series[(r["symbol"], r["price_contract"])]
        p0, p1 = float(r["entry"]), points.get(int(r["ts"]) + h)
        if not (p0 and p1) or timeline.crosses(r["symbol"], r["price_contract"], int(r["ts"]), int(r["ts"]) + h):
            return None
        return (p1 / p0 - 1) * 100

    contracts = sorted({r["price_contract"] for r in all_selected_rows if eligible(r)}, key=label)
    if contract_slice:
        print(f"\n=== Contract-specific report: {label(contract)} ===")
    elif len(contracts) > 1:
        print("\n=== EXPLORATORY MIXED-CONTRACT AGGREGATE, NOT QUALIFIED CONTRACT EVIDENCE; see contract-specific reports below ===")
    excluded = sum(not eligible(r) for r in rows)
    contract_counts = Counter(r["price_contract"] for r in rows)
    print("\nprice_contract (selected signal rows, JSON labels): " + ", ".join(
        f"{label(k)}={contract_counts[k]}" for k in sorted(contract_counts, key=label)))
    print(f"  excluded from forward-return anchors: {excluded} IRT rows without {IRT_PRICE_CONTRACT}; "
          "legacy non-IRT NULL is distinct; aggregate may mix contracts")
    print("  forward returns require exact timestamp and matching symbol + price_contract; "
          "endpoints must be positive-entry live and non-void; excluded/missing pairs are absent from each n")
    anchors = [r for r in rows if r["voided_at"] is None and eligible(r)]
    for h, horizon_label in ((3600, "1h"), (14400, "4h"), (86400, "24h")):
        missing = sum(fwd(r, h) is None for r in anchors)
        seam = sum(bool(series[(r["symbol"], r["price_contract"])].get(int(r["ts"]) + h))
                   and timeline.crosses(r["symbol"], r["price_contract"], int(r["ts"]), int(r["ts"]) + h)
                   for r in anchors)
        print(f"  {horizon_label}: {missing} of {len(anchors)} eligible non-void anchors lack a usable endpoint; observed seam exclusions={seam}")
    print("  seam checks use observed signal-log labels only, not unobserved transitions or outcome candle provenance")
    print("  contract exclusions also apply to outcome and shadow-arm tables; gate audit is not price-filtered")
    print("\n1) forward return of the signal price series (close-to-close, no stop/TP)")
    print(f"{'horizon':8s} " + " ".join(f"{d:>22s}" for d in ("EXIT", "NEUTRAL", "LONG")))
    for h, lbl in ((3600, "1h"), (14400, "4h"), (86400, "24h")):
        cells = []
        for d in ("EXIT", "NEUTRAL", "LONG"):
            v = [f for f in (fwd(r, h) for r in rows if r["direction"] == d and r["voided_at"] is None) if f is not None]
            cells.append(f"{st.mean(v):+.3f}% (n={len(v)})" if v else "—")
        print(f"{lbl:8s} " + " ".join(f"{c:>22s}" for c in cells))

    # 2. IC per component (1h forward return, LONG rows)
    print("\n2) Spearman IC vs 1h forward return, LONG rows")
    longs = [r for r in rows if r["direction"] == "LONG" and r["voided_at"] is None]
    pairs = [(r, fwd(r, 3600)) for r in longs]
    pairs = [(r, f) for r, f in pairs if f is not None]
    for comp in ("ta_score", "fa_score", "liquidity_score", "composite"):
        xs = [float(r[comp]) for r, _ in pairs if r[comp] is not None]
        ys = [f for r, f in pairs if r[comp] is not None]
        ic = spearman(xs, ys)
        print(f"  {comp:16s} IC={ic:+.3f}  n={len(xs)}" if ic is not None else f"  {comp:16s} IC=n/a  n={len(xs)}")
    by_reg: dict[str, list[float]] = defaultdict(list)
    for r, f in pairs:
        by_reg[str(r["regime"])].append(f)
    print("  by regime: " + ", ".join(f"{k} {st.mean(v):+.3f}% (n={len(v)})" for k, v in by_reg.items()))

    # 3. outcomes
    ids = [r["id"] for r in longs]
    out_by: dict[str, list[sqlite3.Row]] = defaultdict(list)
    eligible_ids = {r["id"] for r in rows if eligible(r)}
    all_eligible_ids = {r["id"] for r in all_selected_rows if eligible(r)}
    excluded_outcomes = 0
    if ids:
        q = ("SELECT o.*, s.entry AS s_entry, s.stop AS s_stop FROM signal_outcomes o JOIN signal_log s ON s.id=o.signal_id "
             "WHERE o.signal_id IN ({})".format(",".join("?" * len(ids))))
        for o in conn.execute(q, ids):
            if o["signal_id"] in eligible_ids:
                out_by[o["horizon_key"]].append(o)
            else:
                excluded_outcomes += 1
    print("\n3) outcomes per horizon (resolved LONG rows)")
    print(f"  excluded {excluded_outcomes} outcome records from ineligible IRT signals")
    for hk in sorted(out_by):
        v = out_by[hk]
        keys = v[0].keys()
        metrics = r_summary([(o["r_multiple"], o["r_net"] if "r_net" in keys else None, o["hit_sl"]) for o in v])
        mix = Counter(o["exit_reason"] or "legacy" for o in v)
        print(f"  {hk}: outcome records={len(v)} {fmt_r_summary(metrics)} {dict(mix)}")
    print("  stop-distance k extrapolation unavailable: historical live outcome k at resolution is not recorded")

    # 3b. ADR-0050: the same outcomes split by the market regime recorded at issue
    print("\n3b) LONG 1h return by market regime recorded at issue (ADR-0050 shadow)")
    import json as _json
    feat = {r["id"]: r["features"] for r in conn.execute(
        f"SELECT id, features FROM signal_log WHERE {sel} AND direction='LONG'", params)}
    by_regime: dict[str, list[float]] = defaultdict(list)
    for r, f in pairs:
        try:
            state = (_json.loads(feat.get(r["id"]) or "{}").get("market_regime")) or "not-recorded"
        except ValueError:
            state = "not-recorded"
        by_regime[str(state)].append(f)
    for k, v in sorted(by_regime.items(), key=lambda kv: -len(kv[1])):
        print(f"  {k:14s} n={len(v):4d} mean={st.mean(v):+.3f}%  win={sum(1 for x in v if x > 0) / len(v):.2f}")
    if set(by_regime) == {"not-recorded"}:
        print("  (rows predate the regime gate; nothing to split yet)")

    # 3c. ADR-0051 C_gate audit: did the regime gate actually block the rows it
    # claims? Section 5 prints arm averages but cannot answer this, because a
    # blocked row produces no A_live row to compare against — the gate's whole
    # effect is what it *removed*. So compare what the live engine emitted
    # against what the blocking states should have removed.
    print("\n3c) C_gate audit (ADR-0051): did the regime gate block what it claims?")
    # The blocking states are the engine's definition, not a copy: a local list
    # is how `shadow_arms` came to know only about `risk-off`. The script runs
    # from the repo root, so `server/` has to be importable — but only for this
    # check, so the rest of the diagnostic still runs against a bare copy of the
    # database with no server modules on the path.
    try:
        from regime import BLOCKING_STATES, STATES
    except ImportError:
        sys.path.insert(0, str(_Path(__file__).resolve().parents[1] / "server"))
        from regime import BLOCKING_STATES, STATES
    gate_sel = " AND ".join(x for x in where if x != "entry > 0")
    gate_rows = conn.execute(
        # Display the historical fallback but never classify it as market evidence;
        # s.regime is a distinct TA state, not the market-wide regime.
        f"""SELECT s.id, s.direction, s.regime, s.origin, s.voided_at,
                   COALESCE(json_extract(s.features,'$.market_regime'), s.regime) AS reg,
                   json_extract(s.features,'$.market_regime') IS NOT NULL AS has_regime,
                   json_extract(s.features,'$.shadow_arms."C_gate".direction') AS c_gate_dir,
                   json_extract(s.features,'$.shadow_arms') IS NOT NULL AS has_arms
            FROM signal_log s WHERE {gate_sel}
              AND s.direction = 'LONG'""",
        params).fetchall()
    voided = sum(r["voided_at"] is not None for r in gate_rows)
    nonlive = sum(r["voided_at"] is None and r["origin"] != "live" for r in gate_rows)
    origins = Counter(str(r["origin"]) if r["origin"] is not None else "<NULL>"
                      for r in gate_rows if r["voided_at"] is None and r["origin"] != "live")
    print(f"  cohort: origin=live, voided_at IS NULL; not price-filtered. "
          f"Excluded voided={voided}, non-live/unknown-origin={nonlive}, origins={dict(origins)}")
    gate_rows = [r for r in gate_rows if r["voided_at"] is None and r["origin"] == "live"]
    if not gate_rows:
        print("  (no non-void live LONG rows in this window)")
    else:
        def _state(r) -> str:
            # `s.regime` is TA TREND/RANGE, not the market-wide state; a
            # coincidental fallback label must never count as market evidence.
            return str(r["reg"] or "not-recorded") if r["has_regime"] else "not-recorded"

        ta_states = Counter(str(r["regime"]) if r["regime"] is not None else "<NULL>" for r in gate_rows)
        print(f"  TA regime (display only, never market evidence): {dict(ta_states)}")
        by_state = Counter(_state(r) for r in gate_rows)
        known = [r for r in gate_rows if _state(r) in STATES and _state(r) != "unknown"]
        unclassified = len(gate_rows) - len(known)
        blockable = [r for r in known if _state(r) in BLOCKING_STATES]
        # Missing or unexpected verdicts are unknown, not successful blocks.
        measured = [r for r in blockable if r["c_gate_dir"] in ("LONG", "NEUTRAL", "EXIT")]
        still = sum(r["c_gate_dir"] == "LONG" for r in measured)
        evaded = sum(r["c_gate_dir"] in ("NEUTRAL", "EXIT") for r in known
                     if _state(r) not in BLOCKING_STATES)
        arm_present = sum(r["c_gate_dir"] is not None for r in gate_rows)
        survivors = sum(r["c_gate_dir"] == "LONG" for r in gate_rows)
        silent = len(gate_rows) - arm_present
        invalid_verdicts = sum(r["c_gate_dir"] not in ("LONG", "NEUTRAL", "EXIT") for r in gate_rows)
        with_regime = sum(bool(r["has_regime"]) for r in gate_rows)
        print(f"  live LONG rows          {len(gate_rows):5d}")
        for k, n in sorted(by_state.items(), key=lambda kv: -kv[1]):
            mark = "  <- blocking state" if k in BLOCKING_STATES else ""
            print(f"    regime {k:14s} {n:5d}{mark}")
        print(f"  rows a blocking state should have removed   {len(blockable):5d}")
        print(f"  rows carrying features.market_regime       {with_regime:5d}")
        print(f"  rows with unclassified regime               {unclassified:5d}")
        print(f"  rows carrying a C_gate verdict             {arm_present:5d}")
        if arm_present:
            print(f"  ...of which C_gate said LONG               {survivors:5d}")
            print(f"  C_gate said LONG inside a blocking state   {still:5d}  "
                  "(a non-zero here is a defect)")
            print(f"  C_gate refused a row in a passing state    {evaded:5d}  "
                  "(another filter may be active)")
        if silent:
            print(f"  rows with no C_gate verdict at all         {silent:5d}")
        print(f"  blocking rows with measurable verdict      {len(measured):5d}")
        if still:
            gate_verdict = "BROKEN" if len(measured) == len(blockable) and still == len(blockable) else "LEAKING"
            print(f"  verdict: {gate_verdict} — {still} of {len(measured)} measured blocking rows survived.")
        elif not blockable and not unclassified:
            print("  verdict: NO EVIDENCE in this window — no blocking-state LONG rows;")
            print("           not the same as 'it works'. Re-run after an fx-shock/risk-off day.")
        elif not arm_present and blockable:
            print("  verdict: NOT MEASURABLE — blocking rows have no verdict; they may")
            print("           predate ADR-0051. Do not infer that they were blocked.")
        elif unclassified or invalid_verdicts or len(measured) < len(blockable):
            print("  verdict: INCOMPLETE — unclassified regimes or missing/invalid blocking")
            print("           verdicts prevent a complete gate assessment.")
        elif evaded:
            print("  verdict: GATE HOLDS, SECOND FILTER ACTIVE — measured blocking rows were")
            print("           refused, but some passing-state rows were refused too.")
        else:
            print("  verdict: CONSISTENT — every measured blocking-state row was refused")
            print("           (risk-off/fx-shock LONG → NEUTRAL or EXIT); no passing-state refusal.")

    # 4. symbols
    print("\n4) 1h return after LONG by symbol (n ≥ 15)")
    by_sym: dict[str, list[float]] = defaultdict(list)
    for r, f in pairs:
        by_sym[r["symbol"]].append(f)
    table = sorted(((s, v) for s, v in by_sym.items() if len(v) >= 15), key=lambda kv: st.mean(kv[1]))
    for s, v in table[:8]:
        print(f"  {s:12s} n={len(v):3d} mean={st.mean(v):+.3f}%")
    if len(table) > 8:
        print("  …")
        for s, v in table[-4:]:
            print(f"  {s:12s} n={len(v):3d} mean={st.mean(v):+.3f}%")
    # 5. The live outcome table does not persist the k used at resolution.
    # Only explicitly k-tagged shadow outcomes belong in k=2 / k=3 groups.
    print("\n5) Shadow arms (ADR-0051): H1 outcome R by recorded k")
    has_shadow = bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='signal_shadow_outcomes'").fetchone())
    outcome_cols = {r[1] for r in conn.execute("PRAGMA table_info(signal_outcomes)")}
    shadow_cols = {r[1] for r in conn.execute("PRAGMA table_info(signal_shadow_outcomes)")}
    outcome_net = "o.r_net" if "r_net" in outcome_cols else "NULL"

    def shadow_value(column: str, k: int) -> str:
        if not has_shadow or column not in shadow_cols:
            return "NULL"
        return (f"(SELECT x.{column} FROM signal_shadow_outcomes x WHERE x.signal_id=s.id "
                f"AND x.horizon_key='H1' AND x.risk_k={k}.0)")

    arm_rows = conn.execute(
        f"""SELECT s.id, s.direction, s.features, s.origin, s.voided_at,
                   o.signal_id IS NOT NULL AS live_present,
                   {"EXISTS(SELECT 1 FROM signal_shadow_outcomes x WHERE x.signal_id=s.id AND x.horizon_key='H1' AND x.risk_k=2.0)" if has_shadow else "0"} AS present2,
                   {"EXISTS(SELECT 1 FROM signal_shadow_outcomes x WHERE x.signal_id=s.id AND x.horizon_key='H1' AND x.risk_k=3.0)" if has_shadow else "0"} AS present3,
                   o.r_multiple AS live_r, o.hit_sl AS live_sl, {outcome_net} AS live_net,
                   {shadow_value('r_multiple', 2)} AS r2, {shadow_value('hit_sl', 2)} AS sl2,
                   {shadow_value('r_net', 2)} AS n2,
                   {shadow_value('r_multiple', 3)} AS r3, {shadow_value('hit_sl', 3)} AS sl3,
                   {shadow_value('r_net', 3)} AS n3
            FROM signal_log s
            LEFT JOIN signal_outcomes o ON o.signal_id=s.id AND o.horizon_key='H1'
            WHERE {sel}""", params).fetchall()
    if contract_slice:
        selected_ids = {r["id"] for r in rows}
        arm_rows = [r for r in arm_rows if r["id"] in selected_ids]
    voided = sum(r["voided_at"] is not None for r in arm_rows)
    nonlive = sum(r["voided_at"] is None and r["origin"] != "live" for r in arm_rows)
    origins = Counter(str(r["origin"]) if r["origin"] is not None else "<NULL>"
                      for r in arm_rows if r["voided_at"] is None and r["origin"] != "live")
    price_excluded = sum(r["voided_at"] is None and r["origin"] == "live" and r["id"] not in all_eligible_ids
                         for r in arm_rows)
    arm_rows = [r for r in arm_rows if r["voided_at"] is None and r["origin"] == "live"
                and r["id"] in eligible_ids]
    print(f"  cohort: origin=live, voided_at IS NULL, positive entry, eligible price contract. "
          f"Excluded signal rows: voided={voided}, non-live/unknown-origin={nonlive}, origins={dict(origins)}, "
          f"ineligible IRT={price_excluded}")
    if not arm_rows:
        print("  (no eligible live non-void rows)")
    else:
        import json as _json
        def recorded_arms(r):
            try:
                features = _json.loads(r["features"] or "{}")
            except (ValueError, TypeError):
                return None
            value = features.get("shadow_arms") if isinstance(features, dict) else None
            return value if isinstance(value, dict) else None

        recorded = [recorded_arms(r) for r in arm_rows]
        with_arms = sum(v is not None for v in recorded)
        print(f"  eligible rows={len(arm_rows)}; with shadow_arms={with_arms}; "
              f"without shadow_arms={len(arm_rows)-with_arms} (missing or non-object)")
        names = sorted({name for values in recorded if values is not None for name in values if name != "A_live"})
        arms: dict[str, list] = {"A_live": [r for r in arm_rows if r["direction"] == "LONG"]}
        for name in names:
            valid = missing = invalid = 0
            selected = []
            for r, values in zip(arm_rows, recorded, strict=True):
                value = values.get(name) if values is not None else None
                if value is None:
                    missing += 1
                elif not isinstance(value, dict) or value.get("direction") not in ("LONG", "NEUTRAL", "EXIT"):
                    invalid += 1
                else:
                    valid += 1
                    if value["direction"] == "LONG":
                        selected.append(r)
            print(f"  {name}: verdict valid={valid} missing={missing} invalid={invalid} of {len(arm_rows)} eligible rows")
            arms[name] = selected
        print("  k2/k3: explicitly tagged shadow outcomes only; live outcomes below have unknown k and are separate.")
        print("  Outcome coverage can be structurally asymmetric: default resolver omits live-LONG k2 shadow outcomes.")
        print("  Present means H1 record exists, even if metric values are NULL; missing means no record.")
        print("  A signal may appear in shadow and live; counts are not additive. No cross-arm/k comparison is implied.")
        for name in sorted(arms):
            selected = arms[name]
            live_selected = sum(r["direction"] == "LONG" for r in selected)
            print(f"  {name}: selected LONG={len(selected)} (live-LONG={live_selected}, shadow-only={len(selected)-live_selected})")
            for outcome_label, cols, present in (("k2", ("r2", "n2", "sl2"), "present2"),
                                                  ("k3", ("r3", "n3", "sl3"), "present3"),
                                                  ("live-k-unknown", ("live_r", "live_net", "live_sl"), "live_present")):
                present_rows = [r for r in selected if r[present]]
                present_live = sum(r["direction"] == "LONG" for r in present_rows)
                values = [tuple(r[col] for col in cols) for r in present_rows]
                print(f"  {name:12s} {outcome_label:14s} {fmt_r_summary(r_summary(values))} "
                      f"records={len(present_rows)} missing={len(selected)-len(present_rows)} "
                      f"present live-LONG={present_live} shadow-only={len(present_rows)-present_live}; "
                      f"missing live-LONG={live_selected-present_live} "
                      f"shadow-only={len(selected)-live_selected-(len(present_rows)-present_live)}")
        print("  The cohorts can differ; compare fees only using the paired gross/net of the same rows.")
        print("  A policy comparison requires ≥500 LONGs and non-overlapping 95% CIs; this report does not compute them.")

    if args.paper:
        print_paper_rejects(args.paper, since)

    print("\nsection 1/2/4 returns are gross; R̄net (sections 3 and 5) deducts the round-trip fee assumption recorded per row; the clean window may be short — read with the date range in mind.")
    if not contract_slice and len(contracts) > 1:
        print("\nContract-specific reports follow; gate audit remains independently unfiltered by price contract.")
        for one_contract in contracts:
            status = _report(args, conn, since, contract_slice=True, contract=one_contract)
            if status:
                print(f"contract-specific report failed: {label(one_contract)} (status {status})", file=sys.stderr)
                return status
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
