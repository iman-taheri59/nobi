"""Observed signal-log contract labels: conservative seam checks for reports.

This is not candle provenance: an unobserved intermediate transition can never
be ruled out. Include ineligible, voided and non-live rows as seam observations;
they may warn about a change but are never thereby eligible price endpoints.
"""
from __future__ import annotations

import bisect
import sqlite3
from collections import defaultdict
from pathlib import Path


class ContractTimeline:
    def __init__(self, observations):
        self.by_symbol: dict[str, dict[str | None, list[int]]] = defaultdict(lambda: defaultdict(list))
        for symbol, ts, contract in observations:
            if symbol is not None and ts is not None:
                self.by_symbol[symbol][contract].append(int(ts))
        for contracts in self.by_symbol.values():
            for times in contracts.values():
                times.sort()

    def crosses(self, symbol: str, contract: str | None, start: int, end: int) -> bool:
        lo, hi = sorted((start, end))
        for other, times in self.by_symbol.get(symbol, {}).items():
            if other != contract:
                i = bisect.bisect_left(times, lo)
                if i < len(times) and times[i] <= hi:
                    return True
        return False


def from_rows(rows):
    return ContractTimeline((r['symbol'], r['ts'], r['contract']) for r in rows)


def from_connection(conn: sqlite3.Connection, tf: str):
    """Read all observations through the caller's existing snapshot."""
    cols = {r[1] for r in conn.execute('PRAGMA table_info(signal_log)')}
    contract = 'price_contract' if 'price_contract' in cols else 'NULL'
    rows = conn.execute(f'SELECT symbol, ts, {contract} FROM signal_log WHERE timeframe=?', (tf,)).fetchall()
    return ContractTimeline(rows)


def from_database(db: str | Path, tf: str):
    uri = Path(db).resolve().as_uri() + '?mode=ro'
    with sqlite3.connect(uri, uri=True) as conn:
        return from_connection(conn, tf)


def label(contract: str | None) -> str:
    # JSON representation distinguishes NULL from any literal string, including "<NULL>".
    import json
    return json.dumps(contract, ensure_ascii=False)
