#!/usr/bin/env python3
"""Verify the WP1-WP4 changes against REAL journal data, read-only.

Run on the server (or anywhere with the repo + a journal DB):

    python3 scripts/verify_changes_on_real_data.py \
        --db /srv/nobi-data/journal.db --state /srv/nobi-data/paper_state.json

What it checks (each against the real data, using the REAL changed modules —
`queue_policy`, `fees`, `paper_trading`, `main` — not reimplementations):

  WP1  ATR% admission floor  — real ATR% distribution, admission counts at
      several floors, and the net-R evidence per ATR bucket (the reason the
      floor exists). Also the `describe()` refusal code and the fail-closed
      `atr_pct_of` cases.
  WP2  Plan-limit path       — a queue order body built exactly like
      `auto_approve_tick` builds it (server-generated `limit_price`,
      `size_quote`, approval with the real `signal_key`) is accepted by the
      real `_queue_order_context`; caller `price`/`qty` are refused.
  WP3  Ledger epoch          — on a TEMP COPY of the real paper state (the
      production file is never touched), `start_ledger_epoch` re-bases
      `start_equity` to the real equity, records a `ledger-reset` event, and
      persists across a restart. The unexplained cash gap is recomputed from
      the real order ledger.
  WP4  Fee rates             — the four rates actually in effect (env or
      published base tier), the median fee drag on real trades, and the
      round-trip fee in R.
  ADR-0061 proof rule       — 1h/4h net R on the real data vs the +0.15R
      threshold (4h stays observation-only unless it clears it).

Exit code 0 when every check passes, 1 otherwise. Output is plain text,
sectioned, ending with a VERDICT block — paste it back verbatim.
"""
from __future__ import annotations

import argparse
import importlib
import json
import math
import os
import sqlite3
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

REPO_DEFAULT = Path(__file__).resolve().parent.parent
#: When the script is copied out of the repo (e.g. to /root on the server),
#: `parent.parent` is not the repo — `--repo` points it at the checkout that
#: holds the changed `server/` modules.
REPO = REPO_DEFAULT if (REPO_DEFAULT / "server" / "queue_policy.py").exists() else None
if REPO is not None:
    sys.path.insert(0, str(REPO / "server"))

PASS = "PASS"
FAIL = "FAIL"
_results: list[tuple[str, str, str]] = []


def check(wp: str, name: str, ok: bool, detail: str = "") -> None:
    _results.append((wp, name, PASS if ok else FAIL))
    mark = "✓" if ok else "✗"
    print(f"  [{mark} {PASS if ok else FAIL}] {name}" + (f" — {detail}" if detail else ""))


def ts_str(v) -> str:
    try:
        return datetime.fromtimestamp(float(v), UTC).strftime("%Y-%m-%d %H:%MZ")
    except (TypeError, ValueError, OSError):
        return str(v)


def med(xs) -> float:
    xs = [x for x in xs if x is not None and math.isfinite(x)]
    return statistics.median(xs) if xs else float("nan")


def mean(xs) -> float:
    xs = [x for x in xs if x is not None and math.isfinite(x)]
    return statistics.fmean(xs) if xs else float("nan")


# ---------------------------------------------------------------- WP4 fees
def section_fees() -> None:
    print("\n=== WP4 · fee rates in effect ===")
    import fees

    fees.reset()  # re-read env, same as a fresh process
    desc = fees.describe()
    print(f"  source: {desc.get('source')}  "
          f"tier-verified: {not desc.get('defaulted')}")
    rates = desc.get("rates") or {}
    for market in ("USDT", "IRT"):
        row = rates.get(market) or {}
        print(f"  {market:4} maker {row.get('maker', 0) * 100:5.3f} %   "
              f"taker {row.get('taker', 0) * 100:5.3f} %")
    # Published base tier from the live nobitex.ir/pricing page (2027-01-01).
    published = {"USDT": (0.0010, 0.0013), "IRT": (0.0025, 0.0025)}
    ok = all(
        abs(rates[m]["maker"] - published[m][0]) < 1e-9
        and abs(rates[m]["taker"] - published[m][1]) < 1e-9
        for m in published if m in rates
    )
    check("WP4", "four rates equal the published base tier (USDT 0.10/0.13, IRT 0.25/0.25)",
          ok, "defaults" if fees.defaulted() == [] else f"overridden: {fees.defaulted()}")
    return fees


# ---------------------------------------------------------------- WP1 ATR
def load_long_signals(db: sqlite3.Connection) -> list[dict]:
    """Real LONG signals joined with their H2 outcome (the terminal trade)."""
    rows = db.execute("""
        SELECT s.id, s.ts, s.symbol, s.timeframe, s.direction, s.composite,
               s.entry, s.atr, s.stop,
               o.r_multiple, o.r_net, o.fee_pct
        FROM signal_log s
        LEFT JOIN signal_outcomes o ON o.signal_id = s.id AND o.horizon_key = 'H2'
        WHERE s.direction = 'LONG'
    """).fetchall()
    out = []
    for r in rows:
        entry, atr = r["entry"], r["atr"]
        if not entry or not atr or entry <= 0 or atr <= 0:
            continue  # atr_pct uncomputable — the floor treats these as unknown
        out.append({
            "id": r["id"], "ts": r["ts"], "symbol": r["symbol"], "tf": r["timeframe"],
            "composite": r["composite"], "entry": float(entry), "atr": float(atr),
            "stop": r["stop"], "r_multiple": r["r_multiple"], "r_net": r["r_net"],
            "fee_pct": r["fee_pct"],
            "atr_pct": 100.0 * float(atr) / float(entry),
            "market": "IRT" if str(r["symbol"]).endswith("IRT") else "USDT",
        })
    return out


def section_atr_floor(db: sqlite3.Connection) -> None:
    print("\n=== WP1 · ATR% admission floor on real signals ===")
    import queue_policy

    sigs = load_long_signals(db)
    print(f"  real LONG signals with computable ATR%: {len(sigs)}")
    if not sigs:
        check("WP1", "real signal rows available", False, "no LONG signals with entry/atr")
        return

    atr_pcts = [s["atr_pct"] for s in sigs]
    print(f"  ATR%  min {min(atr_pcts):5.2f}  median {med(atr_pcts):5.2f}  max {max(atr_pcts):6.2f}")

    # Evidence: net R per ATR bucket, per market (the reason the floor exists).
    print("  net R by ATR bucket (H2 outcomes, real fees already inside r_net):")
    buckets = [(0.0, 0.5, "<0.5"), (0.5, 1.0, "0.5-1.0"), (1.0, 1.5, "1.0-1.5"), (1.5, 1e9, ">=1.5")]
    for market in ("USDT", "IRT"):
        for lo, hi, label in buckets:
            sub = [s for s in sigs if s["market"] == market and lo <= s["atr_pct"] < hi]
            if not sub:
                continue
            nets = [s["r_net"] for s in sub if s["r_net"] is not None]
            gross = [s["r_multiple"] for s in sub if s["r_multiple"] is not None]
            print(f"    {market:4} {label:7} n={len(sub):5}  gross {mean(gross):+6.3f}R  "
                  f"net {mean(nets):+6.3f}R")

    # Admission counts at candidate floors.
    print("  admission at candidate floors:")
    for floor in (0.0, 0.5, 1.0, 1.5, 2.0):
        admitted = [s for s in sigs if s["atr_pct"] >= floor]
        nets = [s["r_net"] for s in admitted if s["r_net"] is not None]
        print(f"    floor {floor:4.1f}%  admitted {len(admitted):5} / {len(sigs):5}  "
              f"admitted net {mean(nets):+6.3f}R")

    # The code path: atr_pct_of fail-closed cases + describe refusal code.
    bad = queue_policy.atr_pct_of({"lastClose": 100.0, "risk": {"atr": None}})
    check("WP1", "atr_pct_of is fail-closed on missing ATR", bad is None)
    bad = queue_policy.atr_pct_of({"lastClose": 100.0, "risk": {"atr": 0.0}})
    check("WP1", "atr_pct_of is fail-closed on zero ATR", bad is None)
    bad = queue_policy.atr_pct_of({"lastClose": 100.0, "risk": {"atr": float("nan")}})
    check("WP1", "atr_pct_of is fail-closed on non-finite ATR", bad is None)

    # describe() refusal on a real below-floor signal, with the floor switched on.
    os.environ["NBX_MIN_ATR_PCT"] = "1.5"
    qp = importlib.reload(queue_policy)
    quiet = min(sigs, key=lambda s: s["atr_pct"])
    snap = {"direction": "LONG", "composite": quiet["composite"] or 80.0,
            "lastClose": quiet["entry"], "risk": {"atr": quiet["atr"]}}
    step = qp.TF_SECONDS[quiet["tf"]]
    now = time.time()
    out = qp.describe(quiet["symbol"], quiet["tf"], snap, now - 1.5 * step,
                      now=now, scanned_at=now, max_scan_age=3600.0)
    ok = (not out.get("ok") and out.get("error") == "queue-signal-atr-low"
          and out.get("min_atr_pct") == 1.5)
    check("WP1", f"describe() refuses a real below-floor signal ({quiet['symbol']}, "
                 f"ATR {quiet['atr_pct']:.2f}%) with queue-signal-atr-low", ok,
          f"error={out.get('error')}")
    loud = max(sigs, key=lambda s: s["atr_pct"])
    snap_l = {"direction": "LONG", "composite": loud["composite"] or 80.0,
              "lastClose": loud["entry"], "risk": {"atr": loud["atr"]}}
    step_l = qp.TF_SECONDS[loud["tf"]]
    out_l = qp.describe(loud["symbol"], loud["tf"], snap_l, now - 1.5 * step_l,
                        now=now, scanned_at=now, max_scan_age=3600.0)
    check("WP1", f"describe() admits a real above-floor signal ({loud['symbol']}, "
                 f"ATR {loud['atr_pct']:.2f}%)", out_l.get("ok") is True,
          f"error={out_l.get('error')}")
    del os.environ["NBX_MIN_ATR_PCT"]
    importlib.reload(queue_policy)


# ---------------------------------------------------------------- WP2 limit
def section_limit_path(db: sqlite3.Connection) -> None:
    print("\n=== WP2 · plan-limit path (real queue context) ===")
    import main
    import queue_policy

    # A real LONG signal with a usable composite for the queue context.
    row = db.execute("""
        SELECT ts, symbol, timeframe, composite, entry, atr, stop, tp1, tp2
        FROM signal_log
        WHERE direction = 'LONG' AND composite >= 60 AND entry > 0 AND atr > 0
        ORDER BY ts DESC LIMIT 1
    """).fetchone()
    if row is None:
        check("WP2", "real queue-eligible signal available", False, "no LONG composite>=60 row")
        return
    sym, tf = row["symbol"], row["timeframe"]
    step = queue_policy.TF_SECONDS[tf]
    now = time.time()
    bar = now - 1.5 * step  # candle just past its open: passes freshness
    snap = {"direction": "LONG", "composite": row["composite"],
            "lastClose": row["entry"], "risk": {"atr": row["atr"]}}
    # Populate the real module cache the way the scan loop would.
    main._cached["signals_by_tf"] = {tf: {sym: snap}}
    main._cached["signals_bars"] = {tf: {sym: bar}}
    main._cached["signals_ts"] = {tf: now}

    current = main._queue_context(sym, tf, "buy")
    if not current.get("ok"):
        check("WP2", "real queue context is admissible", False,
              f"error={current.get('error')}")
        return
    check("WP2", "real queue context is admissible", True,
          f"{sym} {tf} composite {row['composite']}")
    signal_key = current["signal_key"]

    # The exact body auto_approve_tick builds: size_quote + server limit_price.
    body = {
        "symbol": sym, "side": "buy", "size_quote": 1000.0,
        "stop": row["stop"], "tp1": row["tp1"], "tp2": row["tp2"],
        "limit_price": row["entry"], "source": "QUEUE",
        "approval": {"tf": tf, "signal_key": signal_key},
    }
    out = main._queue_order_context(body)
    check("WP2", "server-generated limit_price passes _queue_order_context",
          out.get("ok") is True, f"error={out.get('error')}")

    bad_price = {**body, "price": row["entry"]}
    out_p = main._queue_order_context(bad_price)
    check("WP2", "caller-supplied price is refused (queue-quote-sizing-required)",
          not out_p.get("ok") and out_p.get("error") == "queue-quote-sizing-required",
          f"error={out_p.get('error')}")

    bad_qty = {**body, "qty": 0.01}
    out_q = main._queue_order_context(bad_qty)
    check("WP2", "caller-supplied qty is refused (queue-quote-sizing-required)",
          not out_q.get("ok") and out_q.get("error") == "queue-quote-sizing-required",
          f"error={out_q.get('error')}")

    bad_key = {**body, "approval": {"tf": tf, "signal_key": "deadbeef"}}
    out_k = main._queue_order_context(bad_key)
    check("WP2", "a stale signal_key is refused (queue-signal-changed)",
          not out_k.get("ok") and out_k.get("error") == "queue-signal-changed",
          f"error={out_k.get('error')}")


# ---------------------------------------------------------------- WP3 epoch
class _StubClient:
    """NobitexClient stand-in: the epoch path never touches the network."""

    degraded_mode = False

    async def get_orderbook(self, symbol):
        return {"bids": [["100", "1000"]], "asks": [["100", "1000"]], "lastTradePrice": "100"}

    async def get_market_stats(self):
        return {"stats": {"USDTIRT": {"latest": "100805"}}}


def section_ledger_epoch(state_path: Path, tmp: Path) -> None:
    print("\n=== WP3 · clean-start ledger epoch (temp copy of the real state) ===")
    import paper_trading
    from paper_trading import PaperBroker
    from risk_engine import RiskConfig, RiskEngine

    src = json.loads(state_path.read_text(encoding="utf-8"))
    print(f"  real state: start_equity {src.get('start_equity')}  "
          f"equity/cash {src.get('equity')}  ts {src.get('ts')}")

    # Unexplained gap, recomputed from the real order ledger.
    retained = sum(
        float(e.get("extra", {}).get("pnl") or 0.0)
        for e in (src.get("orders") or [])
        if e.get("kind") in ("close", "partial", "tp1")
    )
    gap = float(src.get("cash") or 0.0) - float(src.get("start_equity") or 0.0) - retained
    print(f"  retained pnl (close+partial+tp1) {retained:,.2f}   "
          f"cash-start {gap + retained:,.2f}   UNEXPLAINED {gap:,.2f}")

    # Work on a temp copy — the production file is never written.
    import shutil
    work = tmp / "paper_state.json"
    shutil.copyfile(state_path, work)
    old_state = paper_trading.STATE_FILE
    paper_trading.STATE_FILE = work
    paper_trading.PAPER_BROKER = None
    try:
        broker = PaperBroker(100_000.0, _StubClient(),
                             RiskEngine(RiskConfig(equity=100_000.0)))  # type: ignore[arg-type]
        check("WP3", "broker loads the real state file", broker.equity > 0,
              f"equity {broker.equity:,.2f}")
        check("WP3", "real state has no ledger_epoch yet -> epoch 1",
              getattr(broker, "ledger_epoch", 1) == 1)

        real_equity = float(src.get("equity") or broker.equity)
        summary = broker.start_ledger_epoch(real_equity, reason="verify-wp3")
        ok = (summary["ledger_epoch"] == 2
              and summary["new_start_equity"] == round(real_equity, 2)
              and abs(broker.start_equity - real_equity) < 1e-6
              and abs(broker.cash - real_equity) < 1e-6)
        check("WP3", "start_ledger_epoch re-bases start_equity to the real equity", ok,
              f"epoch {summary['ledger_epoch']}  prev {summary['previous_start_equity']} -> "
              f"{summary['new_start_equity']}")

        resets = [e for e in broker.orders if e.kind == "ledger-reset"]
        check("WP3", "a ledger-reset event records the old start and the reason",
              len(resets) == 1 and resets[0].extra.get("reason") == "verify-wp3"
              and abs(resets[0].extra.get("previous_start_equity", 0)
                      - float(src.get("start_equity") or 0)) < 1e-6)

        m = broker.metrics()
        check("WP3", "metrics() reports the new epoch",
              m.get("ledger_epoch") == 2
              and abs(m.get("start_equity", 0) - real_equity) < 0.01)

        # Persistence: a fresh broker from the same file sees epoch 2 + the event.
        paper_trading.PAPER_BROKER = None
        reloaded = PaperBroker(100_000.0, _StubClient(),
                               RiskEngine(RiskConfig(equity=100_000.0)))  # type: ignore[arg-type]
        check("WP3", "ledger_epoch survives a restart",
              reloaded.ledger_epoch == 2 and reloaded.metrics().get("ledger_epoch") == 2)
        check("WP3", "ledger-reset event is retained across a restart",
              any(e.kind == "ledger-reset" for e in reloaded.orders))

        bad = False
        try:
            broker.start_ledger_epoch(0.0)
        except ValueError:
            bad = True
        check("WP3", "a non-positive re-base is refused (fail-closed)", bad)
    finally:
        paper_trading.STATE_FILE = old_state
        paper_trading.PAPER_BROKER = None


# ---------------------------------------------------------------- ADR-0061
def section_proof_rule(db: sqlite3.Connection) -> None:
    print("\n=== ADR-0061 · 4h proof rule on real data (net R, real fees) ===")
    sigs = load_long_signals(db)
    for tf in ("1h", "4h"):
        sub = [s for s in sigs if s["tf"] == tf]
        nets = [s["r_net"] for s in sub if s["r_net"] is not None]
        if not nets:
            print(f"  {tf}: no H2 outcomes")
            continue
        net = mean(nets)
        verdict = "PASS (>= +0.15R)" if net >= 0.15 else "FAIL (< +0.15R) — observation-only"
        print(f"  {tf}: n={len(nets):4}  net R {net:+6.3f}   -> {verdict}")
        if tf == "4h":
            check("ADR-0061", "4h proof rule evaluated on real data", True,
                  f"net {net:+.3f}R -> {'PROVEN' if net >= 0.15 else 'NOT PROVEN'}")


# ---------------------------------------------------------------- WP4 fees on trades
def section_fee_drag(db: sqlite3.Connection, fees) -> None:
    print("\n=== WP4 · fee drag on real trades ===")
    rows = db.execute("""
        SELECT s.symbol, s.entry, s.stop, o.fee_pct, o.r_multiple, o.r_net
        FROM signal_log s JOIN signal_outcomes o ON o.signal_id = s.id
        WHERE s.direction = 'LONG' AND o.fee_pct IS NOT NULL
    """).fetchall()
    if not rows:
        check("WP4", "real trades with fee data available", False, "no rows")
        return
    fee_pcts, fee_r, d_pcts = [], [], []
    for r in rows:
        try:
            fp = float(r["fee_pct"])
            entry, stop = float(r["entry"]), float(r["stop"])
        except (TypeError, ValueError):
            continue
        if fp <= 0 or entry <= 0:
            continue
        d = (entry - stop) / entry * 100.0
        if d <= 0:
            continue
        fee_pcts.append(fp)
        d_pcts.append(d)
        fee_r.append(fp / d)  # fee as a fraction of the stop distance = fee in R
    print(f"  trades with fee data: {len(fee_pcts)}")
    print(f"  median fee_pct {med(fee_pcts) * 100:.3f} %   "
          f"median stop distance {med(d_pcts):.2f} %   median fee in R {med(fee_r):.3f}R")
    per_leg = fees.per_leg
    for market in ("USDT", "IRT"):
        taker = per_leg(market, "taker")
        print(f"  round-trip taker fee at the live rate: {market} "
              f"{2 * taker * 100:.3f} % of notional")
    check("WP4", "real trades carry a measurable fee drag", len(fee_pcts) > 0,
          f"median fee {med(fee_r):.3f}R")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=os.getenv("NBX_JOURNAL_DB", "journal.db"),
                    help="journal sqlite DB (full or compact slice — same schema)")
    ap.add_argument("--state", default=os.getenv("NBX_PAPER_STATE", "paper_state.json"),
                    help="paper_state.json path")
    ap.add_argument("--repo", default=None,
                    help="repo root holding server/ (required when the script "
                         "is run from outside the repo, e.g. /root)")
    ap.add_argument("--tmp", default=None,
                    help="temp dir for the WP3 copy (default: a mkdtemp)")
    a = ap.parse_args()

    global REPO
    if a.repo:
        repo = Path(a.repo).resolve()
        if not (repo / "server" / "queue_policy.py").exists():
            print(f"FATAL: {repo}/server/queue_policy.py not found — "
                  "--repo must point at the nobi checkout")
            return 1
        REPO = repo
        sys.path.insert(0, str(REPO / "server"))
    if REPO is None:
        print("FATAL: script must live in the repo's scripts/ dir, or pass "
              "--repo /path/to/nobi")
        return 1

    db_path = Path(a.db)
    state_path = Path(a.state)
    print(f"nobi change verification — {datetime.now(UTC).isoformat()}")
    print(f"  db    {db_path}")
    print(f"  state {state_path}")

    if not db_path.exists():
        print(f"FATAL: db not found: {db_path}")
        return 1
    if not state_path.exists():
        print(f"FATAL: state not found: {state_path}")
        return 1

    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for need in ("signal_log", "signal_outcomes"):
            if need not in tables:
                print(f"FATAL: table {need} missing from {db_path}")
                return 1

        fees = section_fees()
        section_atr_floor(db)
        section_limit_path(db)
        section_fee_drag(db, fees)
        section_ledger_epoch(state_path, _tmpdir(a.tmp))
        section_proof_rule(db)
    finally:
        db.close()

    print("\n=== VERDICT ===")
    fails = [r for r in _results if r[2] == FAIL]
    for wp, name, res in _results:
        if res == FAIL:
            print(f"  {res}  {wp}  {name}")
    print(f"  {len(_results) - len(fails)}/{len(_results)} checks passed")
    if fails:
        print("  OVERALL: FAIL")
        return 1
    print("  OVERALL: PASS")
    return 0


def _tmpdir(explicit: str | None):
    import tempfile
    return Path(explicit) if explicit else Path(tempfile.mkdtemp(prefix="nobi-wp3-"))


if __name__ == "__main__":
    sys.exit(main())
