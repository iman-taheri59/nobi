"""Independent synthetic review of phase-2 v7; no production data.

Set REVIEW_V7_REPO to a clean base checkout with combined v5 applied.
"""
from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(os.environ.get("REVIEW_V7_REPO", Path(__file__).resolve().parents[3]))
sys.path[:0] = [str(ROOT / "server"), str(ROOT / "scripts")]
import journal
import journal_diagnostic as jd
import pump_chase_backfill as pump
import shadow_backfill as sb


def db(path):
    conn = journal.connect(path)
    conn.execute("CREATE TABLE gate_shadow(symbol TEXT, ts INT, depth_usd REAL, timeframe TEXT)")
    return conn


def add(conn, symbol, ts, price=100, *, contract="v1", direction="LONG", origin="live", voided=None, feat=None, composite=None):
    return conn.execute(
        "INSERT INTO signal_log(ts,symbol,timeframe,direction,entry,features,origin,created_at,price_contract,voided_at,composite) "
        "VALUES(?,?,'15m',?,?,?,?,?,?,?,?)", (ts,symbol,direction,price,json.dumps(feat or {}),origin,ts,contract,voided,composite)
    ).lastrowid


def run(fn, argv):
    old = sys.argv
    sys.argv = argv
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fn()
    finally:
        sys.argv = old
    return code, out.getvalue(), err.getvalue()


def coverage_case(path):
    c=db(path)
    a=add(c,'AUSDT',1800000000,feat={'shadow_arms':{'B_fa_liq':{'direction':'LONG'}}})
    b=add(c,'BUSDT',1800000000)
    add(c,'CUSDT',1800000000,direction='NEUTRAL',feat={'shadow_arms':{'B_fa_liq':{'direction':'LONG'}}})
    for sid in (a,b):
        c.execute("INSERT INTO signal_outcomes(signal_id,horizon_key,r_multiple,hit_sl,r_net) VALUES(?,'H1',1,0,.8)",(sid,))
    c.commit(); c.close()
    code,out,err=run(jd.main,['journal_diagnostic',str(path)])
    assert code==0,err
    s=out.split('5) Shadow arms',1)[1]
    for term in ('eligible rows=3; with shadow_arms=2; without shadow_arms=1',
                 'B_fa_liq: verdict valid=2 missing=1 invalid=0',
                 'A_live: selected LONG=2',
                 'B_fa_liq: selected LONG=2 (live-LONG=1, shadow-only=1)'):
        assert term in s,term
    live=next(line for line in s.splitlines() if line.strip().startswith('A_live') and 'live-k-unknown' in line)
    assert 'records=2 missing=0' in live
    print('CONTROL arm coverage: 3 eligible, 1 missing arms; A_live 2/2; B 2 selections; live records=2, missing=0.')


def endpoint_and_seam(path):
    c=db(path)
    for sym in ('AUSDT','BUSDT','CUSDT'):
        add(c,sym,1800000000)
    add(c,'AUSDT',1800003600,110,origin='backfill',voided=1)
    add(c,'BUSDT',1800003600,102)
    add(c,'CUSDT',1800001800,0,contract='other',origin='backfill',voided=1)
    add(c,'CUSDT',1800003600,120)
    c.commit();c.close()
    code,out,err=run(jd.main,['journal_diagnostic',str(path)])
    assert code==0,err
    horizon=next(line for line in out.splitlines() if line.startswith('1h '))
    assert '+2.000% (n=1)' in horizon and '+20.000%' not in horizon and '+10.000%' not in horizon
    assert 'observed seam exclusions=1' in out
    print('CONTROL endpoints & seams:',horizon.strip(),'; non-live/void middle observation still rejects seam.')


def null_counts(path):
    c=db(path)
    add(c,'AUSDT',1800000000,contract=None)
    add(c,'BUSDT',1800000000,contract='<NULL>')
    c.commit();c.close()
    code,out,err=run(sb.main,['shadow_backfill',str(path),'--json'])
    assert code==0,err
    d=json.loads(out)
    counts=d['price_contract_quality']['contracts_before_filter']
    assert counts==[{'contract':'<NULL>','count':1},{'contract':None,'count':1}]
    assert {x['contract'] for x in d['by_contract']}=={None,'<NULL>'}
    print('CONTROL NULL counts:',json.dumps(counts))


def cutoff_case(path):
    c=db(path)
    add(c,'AUSDT',1799996401,contract=None)
    add(c,'BUSDT',1799996401,contract='v1')
    c.commit();c.close()
    class Clock(datetime.datetime):
        calls=0
        @classmethod
        def now(cls,tz=None):
            dt=datetime.datetime.fromtimestamp(1800000000+cls.calls,datetime.UTC)
            cls.calls+=1
            return dt
    old=jd.datetime; jd.datetime=Clock
    try:
        code,out,err=run(jd.main,['journal_diagnostic',str(path),'--last-hours','1'])
    finally:
        jd.datetime=old
    assert code==0 and not err and Clock.calls==1
    assert 'Contract-specific report: null' in out and 'Contract-specific report: "v1"' in out
    print('CONTROL cutoff: one clock read; both contract reports present; exit=0.')


def ic_population(path):
    c=db(path)
    for i in range(30):
        sym=f'S{i:02}USDT'
        add(c,sym,1800000000,100,direction='NEUTRAL',composite=10+i)
        add(c,sym,1800003600,100+i/10,direction='NEUTRAL',composite=None)
    c.commit();c.close()
    code,out,err=run(sb.main,['shadow_backfill',str(path),'--json'])
    assert code==0,err
    s=json.loads(out)['arms']['live']
    assert s['long']==0 and s['fwd']['1h']['n']==0 and s['ic_n']['1h']==30 and s['ic']['1h']==1.0
    code,md,err=run(sb.main,['shadow_backfill',str(path)])
    assert code==0,err
    line=next(x for x in md.splitlines() if x.startswith('| live |') and x.count('|')==12)
    print('FINDING IC population: all 60 rows NEUTRAL; only 30 have a score+return pair.')
    print(' ',line)
    print('  LONG selected=0; forward n=0; IC=1.0, n=30 (all scored directions).')


def sql_variable_limit(path):
    c=db(path)
    c.executemany("INSERT INTO signal_log(ts,symbol,timeframe,direction,entry,features,origin,created_at,price_contract) VALUES(?,?,'15m','LONG',100,'{}','live',?,'v1')",
                  [(1800000000,f'S{i:04}USDT',1800000000) for i in range(1000)])
    c.commit();c.close()
    real=jd.sqlite3.connect
    def constrained(*args,**kwargs):
        conn=real(*args,**kwargs)
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER,999)
        return conn
    jd.sqlite3.connect=constrained
    try:
        try:
            run(jd.main,['journal_diagnostic',str(path)])
        except sqlite3.OperationalError as exc:
            assert 'too many SQL variables' in str(exc)
            print('FINDING SQLite limit: 1000 selected LONGs with variable limit=999 ->',repr(str(exc)))
        else:
            raise AssertionError('expected too many SQL variables')
    finally:
        jd.sqlite3.connect=real


def broken_gate_and_subreport_failure(path):
    c=db(path)
    feat={'market_regime':'risk-off','shadow_arms':{'C_gate':{'direction':'LONG'}}}
    add(c,'AUSDT',1800000000,contract='v1',feat=feat)
    add(c,'BUSDT',1800000000,contract=None,feat=feat)
    c.commit();c.close()
    original=jd._report
    def forced_failure(args,conn,since,*,contract_slice=False,contract=None):
        if contract_slice:
            return 7
        return original(args,conn,since,contract_slice=contract_slice,contract=contract)
    jd._report=forced_failure
    try:
        try:
            run(jd.main,['journal_diagnostic',str(path)])
        except TypeError as exc:
            assert "'str' object is not callable" in str(exc)
            print('FINDING error path: gate verdict BROKEN and injected per-contract status=7 ->',repr(str(exc)))
        else:
            raise AssertionError('expected string label shadowing callable')
    finally:
        jd._report=original


def anchor_origin_case(path):
    c=db(path)
    add(c,'AUSDT',1800000000,100,origin='backfill')
    add(c,'AUSDT',1800003600,110,origin='live')
    c.commit();c.close()
    code,out,err=run(jd.main,['journal_diagnostic',str(path)])
    assert code==0,err
    horizon=next(line for line in out.splitlines() if line.startswith('1h '))
    assert '+10.000% (n=1)' in horizon
    print('KNOWN LIMITATION non-live anchor with live endpoint:',horizon.strip())


with tempfile.TemporaryDirectory() as tmp:
    p=Path(tmp)
    coverage_case(p/'arms.db'); endpoint_and_seam(p/'endpoint.db'); null_counts(p/'null.db')
    cutoff_case(p/'cutoff.db'); ic_population(p/'ic.db'); sql_variable_limit(p/'limit.db')
    broken_gate_and_subreport_failure(p/'failure.db'); anchor_origin_case(p/'anchor.db')
print('Completed with synthetic data only.')
