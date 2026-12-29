/* ============================================================
 * nobiTrader — Core (Phase 1–2 + Standalone Mobile Engine)
 * Implements per ADRs: 0003 API client, 0004 data store,
 * 0005 TA engine, 0006 FA engine, 0007 decision scoring,
 * 0008 risk engine, 0009 paper broker & walk-forward backtester.
 * Runs against the Python FastAPI backend; the "standalone" paths are a
 * degraded fallback, not a second product (ADR-0019, README).
 * ============================================================ */
(function () {
  'use strict';

  if (window.__NBX_CORE_LOADED) return;
  window.__NBX_CORE_LOADED = true;

  window.NBX = window.NBX || {};

  /* ----------------------------------------------------------
   * 0. Config & Seed Universe
   * --------------------------------------------------------- */
  const self = typeof window !== 'undefined' ? window : {};
  const isFileOrMobileLocal =
    typeof location === 'undefined' ||
    location.protocol === 'file:' ||
    location.protocol === 'content:' ||
    location.protocol === 'blob:' ||
    location.hostname === '';

  const defaultPythonApi = !isFileOrMobileLocal ? '/api' : 'http://localhost:8000/api';

  /* Symbol names only. The old table also carried last price / 24h volume /
   * change, and those numbers reached the screen whenever the exchange was
   * unreachable — indistinguishable from a live quote. */
  const SYMBOLS = [
    'BTCIRT', 'ETHIRT', 'USDTIRT', 'SOLIRT', 'TONIRT', 'TRXIRT', 'DOGEIRT',
    'XRPIRT', 'ADAIRT', 'AVAXIRT', 'LINKIRT', 'DOTIRT', 'LTCIRT', 'SHIBIRT',
    'BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'TONUSDT', 'TRXUSDT', 'DOGEUSDT',
    'XRPUSDT', 'ADAUSDT', 'AVAXUSDT', 'LINKUSDT',
  ];
  NBX.SYMBOLS = SYMBOLS;
  function DOC_LANG() {
    try {
      const l = (typeof document !== 'undefined' && document.documentElement.lang) || 'fa';
      return l.startsWith('en') ? 'en' : 'fa';
    } catch (_) { return 'fa'; }
  }
  NBX.UPSTREAM_MSG = {
    fa: 'دسترسی به سرور نوبیتکس امکان‌پذیر نیست؛ دادهٔ زنده دریافت نشد. اتصال شبکه یا فیلتر را بررسی کن و دوباره تلاش کن.',
    en: 'The Nobitex server is unreachable; no live data was received. Check the network or filtering and try again.',
  };

  const cfg = Object.assign(
    {
      baseUrl: 'https://apiv2.nobitex.ir',
      apiProxy: '',
      pythonApi: defaultPythonApi,
      preferPython: !isFileOrMobileLocal,
      timeoutMs: isFileOrMobileLocal ? 2500 : 5000,
      maxRetries: isFileOrMobileLocal ? 1 : 2,
      ratePerMinute: 120,
      userAgentNote: 'TraderBot/2.0 mobile-ready-client',
      timeframes: ['15m', '1h', '4h', 'D'],
      universeTopN: 40,
      maxCandles: 380,
      seedSymbols: SYMBOLS.slice(),
      // Optional shared secret for mutating endpoints. The server also accepts
      // local requests without it, so this is only needed when NBX_API_TOKEN
      // is configured server-side (or when the dashboard is hosted elsewhere).
      // A sandboxed preview iframe (sandbox="allow-scripts") throws on
      // localStorage; that crash used to take the whole app down with it.
      apiToken: (function () {
        try { return localStorage.getItem('nbx_api_token') || ''; } catch (e) { return ''; }
      })(),
    },
    self.__NBX_CONFIG || {}
  );
  NBX.config = cfg;

  /* Cookies are how the server remembers a signed-in person; the CSRF token has
   * to be echoed in a header because the session cookie itself is HttpOnly. */
  function readCookie(name) {
    try {
      const m = document.cookie.match(new RegExp('(?:^|; )' + name + '=([^;]*)'));
      return m ? decodeURIComponent(m[1]) : '';
    } catch (e) { return ''; }
  }

  const clamp = (v, a, b) => Math.min(Math.max(v, a), b);
  // Python's round() is ties-to-even; Number.toFixed() is not. Score direction
  // is based on the rounded value on the server, so mirror both details here.
  const _roundPy = (value, digits = 0) => {
    // toFixed already follows the exact binary value for non-ties (50.15 is
    // stored just below the decimal tie). Only an exactly representable tie,
    // such as 23.25, needs Python's even-digit adjustment.
    const fixed = Number(value.toFixed(digits));
    const factor = 10 ** digits;
    const scaled = value * factor;
    const floor = Math.floor(scaled);
    if (Math.abs(scaled - floor - 0.5) >= 1e-10) return fixed;
    if (!/0{6,}$/.test(value.toPrecision(17))) return fixed;
    return (floor % 2 === 0 ? floor : floor + 1) / factor;
  };
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const nowMs = () => Date.now();
  const normSymbol = (s) => (s || '').toUpperCase().replace(/\s+/g, '');
  /* Deterministic PRNG for consistent multi-regime candles across mobile/desktop */
  function hashSeed(str) {
    let h = 2166136261 >>> 0;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return h >>> 0;
  }


  const NBXError = class extends Error {
    constructor(code, message, meta) {
      super(message);
      this.name = 'NBXError';
      this.code = code;
      this.meta = meta || {};
    }
  };
  NBX.errors = { NBXError };

  /* ----------------------------------------------------------
   * 1. Token bucket
   * --------------------------------------------------------- */
  NBX.TokenBucket = class {
    constructor(perMin) {
      this.capacity = perMin;
      this.tokens = perMin;
      this.refillPerMs = perMin / 60000;
      this.lastTake = nowMs();
    }
    _refill() {
      const now = nowMs();
      const mins = (now - this.lastTake) * this.refillPerMs;
      this.tokens = Math.min(this.capacity, this.tokens + mins);
      this.lastTake = now;
    }
    allow(cost = 1) {
      this._refill();
      if (this.tokens >= cost) {
        this.tokens -= cost;
        return true;
      }
      return false;
    }
  };

  /* ----------------------------------------------------------
   * 2. TA engine (vectorized on array of candles, ADR-0005)
   * --------------------------------------------------------- */
  const TA = {};
  const _ema = (arr, len) => {
    const k = 2 / (len + 1);
    let e = arr[0];
    const out = new Array(arr.length);
    for (let i = 0; i < arr.length; i++) {
      e = i === 0 ? arr[0] : arr[i] * k + e * (1 - k);
      out[i] = e;
    }
    return out;
  };
  // Exact causal equivalent of pandas ewm(alpha=1/len, adjust=False), not the
  // common "seed with an SMA after len bars" variant. The old warm-up made ATR,
  // RSI and ADX diverge from the server for the entire life of the series.
  const _rma = (arr, len) => {
    const alpha = 1 / len;
    let s = null;
    const out = new Array(arr.length).fill(null);
    for (let i = 0; i < arr.length; i++) {
      const x = arr[i];
      if (x === null || x === undefined || !isFinite(x)) continue;
      s = s === null ? x : alpha * x + (1 - alpha) * s;
      out[i] = s;
    }
    return out;
  };

  TA.ema = (closes, len) => _ema(closes, len);
  TA.sma = (closes, len) => {
    const out = new Array(closes.length);
    let sum = 0;
    for (let i = 0; i < closes.length; i++) {
      sum += closes[i];
      if (i >= len) sum -= closes[i - len];
      out[i] = i >= len - 1 ? sum / len : null;
    }
    return out;
  };
  TA.rsi = (closes, len) => {
    // diff()[0] is NaN in pandas and is not part of the EWM seed.
    const gains = [null], losses = [null];
    for (let i = 1; i < closes.length; i++) {
      const d = closes[i] - closes[i - 1];
      gains.push(d > 0 ? d : 0);
      losses.push(d < 0 ? -d : 0);
    }
    const gE = _rma(gains, len), lE = _rma(losses, len);
    return closes.map((_, i) => {
      if (gE[i] === null || lE[i] === null || lE[i] === 0) return null;
      const rs = gE[i] / lE[i];
      return 100 - 100 / (1 + rs);
    });
  };
  TA.macd = (closes, f = 12, s = 26, sig = 9) => {
    const eF = _ema(closes, f), eS = _ema(closes, s);
    const macd = closes.map((_, i) => eF[i] - eS[i]);
    const signal = _ema(macd, sig);
    const hist = macd.map((v, i) => v - signal[i]);
    return { macd, signal, hist };
  };
  TA.tr = (candles) => {
    const out = candles.length ? [candles[0].h - candles[0].l] : [];
    for (let i = 1; i < candles.length; i++) {
      const c = candles[i], pc = candles[i - 1].c;
      out.push(Math.max(c.h - c.l, Math.abs(c.h - pc), Math.abs(c.l - pc)));
    }
    return out;
  };
  TA.atr = (candles, len = 14) => _rma(TA.tr(candles), len);
  TA.bollinger = (closes, len = 20, mult = 2) => {
    const mid = TA.sma(closes, len);
    const sd = closes.map((_, i) => {
      if (i < len - 1 || mid[i] === null) return null;
      let s = 0;
      for (let j = i - len + 1; j <= i; j++) s += (closes[j] - mid[i]) ** 2;
      return Math.sqrt(s / (len - 1)); // pandas rolling.std(): sample variance
    });
    return closes.map((_, i) => {
      if (mid[i] === null || sd[i] === null) return { mid: null, up: null, low: null, pctB: null };
      const up = mid[i] + mult * sd[i], low = mid[i] - mult * sd[i];
      const width = up - low;
      return { mid: mid[i], up, low, pctB: width ? (closes[i] - low) / width : null };
    });
  };
  TA.di_adx = (candles, len = 14) => {
    const tr = TA.tr(candles);
    const pDM = [0], nDM = [0];
    for (let i = 1; i < candles.length; i++) {
      const up = candles[i].h - candles[i - 1].h;
      const dn = candles[i - 1].l - candles[i].l;
      pDM.push(up > dn && up > 0 ? up : 0);
      nDM.push(dn > up && dn > 0 ? dn : 0);
    }
    const trS = _rma(tr, len), pS = _rma(pDM, len), nS = _rma(nDM, len);
    const pdi = candles.map((_, i) => (trS[i] ? (pS[i] / trS[i]) * 100 : null));
    const ndi = candles.map((_, i) => (trS[i] ? (nS[i] / trS[i]) * 100 : null));
    const dx = candles.map((_, i) => {
      if (pdi[i] === null || ndi[i] === null) return null;
      const sum = pdi[i] + ndi[i];
      return sum ? (Math.abs(pdi[i] - ndi[i]) / sum) * 100 : null;
    });
    const adx = _rma(dx, len);
    return { pdi, ndi, adx };
  };

  // The two bars that turn a score into a direction. Named once here so the
  // Python side can be compared with them (server/tests/test_single_source_constants.py)
  // and so a caller can ask "what if the bar were different?" without forking
  // this function. Defaults are the historical constants: unchanged behaviour.
  const LONG_SCORE_MIN = 68;
  const NEUTRAL_SCORE_MIN = 55;

  const _taIndicators = (candles) => {
    const closes = candles.map((x) => x.c);
    const vols = candles.map((x) => x.v || 0);
    return {
      closes,
      vols,
      e9: TA.ema(closes, 9),
      e21: TA.ema(closes, 21),
      e50: TA.ema(closes, 50),
      e200: TA.ema(closes, 200),
      rsi: TA.rsi(closes, 14),
      macd: TA.macd(closes),
      atr: TA.atr(candles, 14),
      bb: TA.bollinger(closes, 20, 2),
      di: TA.di_adx(candles, 14),
    };
  };

  const _taScoreAt = (candles, ind, i, longMin, neutralMin) => {
    const { closes, vols, e9, e21, e50, e200, rsi, macd, atr, bb, di } = ind;
    const comp = {};
    let trend = 0;
    if (closes[i] > e21[i]) trend += 20;
    if (e9[i] > e21[i]) trend += 20;
    if (e21[i] > e50[i]) trend += 25;
    if (e200[i] !== null && closes[i] > e200[i]) trend += 15;
    if (di.adx[i] !== null && di.adx[i] > 22 && di.pdi[i] > di.ndi[i]) trend += 20;
    comp.trend = clamp(trend, 0, 100);

    let mom = 50;
    const r = rsi[i], h = macd.hist;
    if (r !== null) {
      if (r > 55 && r < 72) mom += 20;
      else if (r < 45) mom -= 15;
      else if (r >= 72) mom += 5;
    }
    if (h[i] > h[i - 1] && h[i] > 0) mom += 25;
    else if (h[i] < h[i - 1] && h[i] < 0) mom -= 10;
    comp.momentum = clamp(mom, 0, 100);

    let vol = 50;
    const enoughHistory = i + 1 >= 31;
    const vSlice = vols.slice(enoughHistory ? Math.max(0, i - 29) : 0, enoughHistory ? i : i + 1);
    const vAvg = vSlice.reduce((a, b) => a + b, 0) / Math.max(vSlice.length, 1);
    const vNow = vols[i];
    if (vNow > vAvg * 1.4) vol += 30;
    else if (vNow < vAvg * 0.6) vol -= 15;
    if (closes[i] > closes[i - 1] && vNow > vAvg) vol += 10;
    comp.volume = clamp(vol, 0, 100);

    let strc = 50;
    const bbNow = bb[i];
    if (bbNow.pctB !== null) {
      if (bbNow.pctB > 0.7) strc += 25;
      else if (bbNow.pctB < 0.25) strc -= 15;
    }
    const recent = closes.slice(i + 1 >= 21 ? Math.max(0, i - 19) : 0, i + 1 >= 21 ? i : i + 1);
    if (closes[i] > Math.max(...recent)) strc += 10;
    comp.structure = clamp(strc, 0, 100);

    const regime = di.adx[i] !== null && di.adx[i] > 25 ? 'TREND' : 'RANGE';
    const gating = regime === 'TREND' ? 1 : 0.85;
    const raw = 0.4 * comp.trend + 0.25 * comp.momentum + 0.15 * comp.volume + 0.2 * comp.structure;
    const score = clamp(raw * gating, 0, 100);

    const roundedScore = _roundPy(score, 1);
    const direction = roundedScore >= longMin ? 'LONG' : roundedScore >= neutralMin ? 'NEUTRAL' : 'EXIT';
    const stopDist = atr[i] * 2;
    return {
      score: roundedScore,
      direction,
      regime,
      components: comp,
      risk: {
        atr: atr[i],
        stopDistance: stopDist,
        stopPct: _roundPy((stopDist / closes[i]) * 100, 2),
      },
      diagnostics: {
        rsi: r !== null ? _roundPy(r, 1) : null,
        adx: di.adx[i] !== null ? _roundPy(di.adx[i], 1) : null,
        pctB: bbNow.pctB !== null ? _roundPy(bbNow.pctB, 3) : null,
        hist: _roundPy(h[i], 5),
        macdHist: _roundPy(h[i], 5), // backwards-compatible browser alias
        e9: e9[i],
        e21: e21[i],
        e50: e50[i],
      },
      lastClose: closes[i],
    };
  };

  const _taBars = (opts) => {
    const longMin = opts && opts.longMin != null ? opts.longMin : LONG_SCORE_MIN;
    const neutralMin = opts && opts.neutralMin != null ? opts.neutralMin : NEUTRAL_SCORE_MIN;
    if (!(neutralMin < longMin)) {
      throw new Error(`neutralMin (${neutralMin}) must be below longMin (${longMin})`);
    }
    return { longMin, neutralMin };
  };

  TA.signalScore = function (candles, opts) {
    const { longMin, neutralMin } = _taBars(opts);
    if (!candles || candles.length < 60) {
      return { score: 0, direction: 'NEUTRAL', regime: 'UNKNOWN', components: {}, reason: 'insufficient_data' };
    }
    const ind = _taIndicators(candles);
    return _taScoreAt(candles, ind, candles.length - 1, longMin, neutralMin);
  };

  // Same growing-window result as signalScore(candles.slice(0, i + 1)), but the
  // causal indicators are computed once. `start` mirrors ta_score_series: the
  // default first scored row is index 60, while entries before it are null.
  TA.scoreSeries = function (candles, opts) {
    const { longMin, neutralMin } = _taBars(opts);
    const rows = candles || [];
    const out = new Array(rows.length).fill(null);
    if (!rows.length) return out;
    const start = Math.max(1, Math.floor(opts && opts.start != null ? opts.start : 60));
    const ind = _taIndicators(rows);
    for (let i = start; i < rows.length; i++) out[i] = _taScoreAt(rows, ind, i, longMin, neutralMin);
    return out;
  };

  NBX.TA = TA;

  /* ----------------------------------------------------------
   * 2b. Freshness — "how many bars old is the newest candle" (1.0.21)
   * --------------------------------------------------------- */
  /* The Python side has answered this since 1.0.18 (`server/freshness.py`); the
   * market scan computes its numbers *here*, so the browser needs the same
   * answer for the same reason: a ranking built on a series that stopped three
   * days ago is a claim about three days ago, and the card must say so instead
   * of wearing a present-tense header.
   *
   * Two constants, one division, and one named reason. They are compared with
   * the server's in `server/tests/test_single_source_constants.py`, because a
   * duplicated threshold is how the fee and the starting equity drifted before.
   */
  const TF_MINUTES = {
    '5m': 5, '15m': 15, '30m': 30, '1h': 60, '2h': 120, '4h': 240, '1d': 1440, D: 1440,
  };
  NBX.TF_MINUTES = TF_MINUTES;

  const FRESH_TOLERANCE_BARS = 2;      // mirrors freshness.DEFAULT_TOLERANCE_BARS
  const FRESH_AHEAD_BARS = 1;          // mirrors freshness.AHEAD_TOLERANCE_BARS

  NBX.freshness = {
    TOLERANCE_BARS: FRESH_TOLERANCE_BARS,
    AHEAD_TOLERANCE_BARS: FRESH_AHEAD_BARS,

    tfMinutes(tf) {
      const key = String(tf == null ? '' : tf).trim();
      return Object.prototype.hasOwnProperty.call(TF_MINUTES, key) ? TF_MINUTES[key] : null;
    },

    /* Freshness for a list of symbols: the worst one decides (mirrors
     * `scan_freshness_block` in server/main.py). Same block shape the cards
     * already read, plus `symbols` and `worst`. */
    assessScan(bars, tf, opts) {
      const map = bars || {};
      const syms = Object.keys(map);
      if (!syms.length) {
        const empty = this.assessBar(null, tf, opts);
        empty.symbols = { count: 0, current: 0, stale: 0, no_candles: 0 };
        empty.worst = null;
        return empty;
      }
      const per = {};
      syms.forEach((sym) => { per[sym] = this.assessBar(map[sym], tf, opts); });
      const staleSyms = syms.filter((sym) => per[sym].stale);
      const rank = (sym) => {
        const age = per[sym].age_bars;
        return (typeof age === 'number' && isFinite(age)) ? Math.abs(age) : Infinity;
      };
      const pool = staleSyms.length ? staleSyms : syms;
      const worstSym = pool.reduce((a, b) => (rank(b) > rank(a) ? b : a), pool[0]);
      const worst = per[worstSym];
      return {
        ...worst,
        symbols: {
          count: syms.length,
          current: syms.length - staleSyms.length,
          stale: staleSyms.length,
          no_candles: syms.filter((sym) => per[sym].reason === 'no-candles').length,
        },
        worst: staleSyms.length
          ? { symbol: worstSym, age_bars: worst.age_bars, reason: worst.reason }
          : null,
      };
    },

    /* `barAt` is the open time of the newest candle, in epoch seconds — the same
     * unit candles carry in `t`. An unknown timeframe or a missing bar is a
     * *named answer*, never a throw: a card that disappears because its age
     * check failed is worse than a card that says "no candles". */
    assessBar(barAt, tf, opts) {
      const o = opts || {};
      const minutes = this.tfMinutes(tf);
      const nowMs = o.now == null ? Date.now() : (o.now instanceof Date ? o.now.getTime() : Number(o.now));
      const asOf = new Date(nowMs).toISOString();
      if (minutes === null || !isFinite(minutes) || minutes <= 0) {
        return { stale: true, reason: 'bad-timeframe', bars: null, bar_seconds: null,
                 tolerance_bars: FRESH_TOLERANCE_BARS, age_bars: null, age_seconds: null,
                 last_bar: null, as_of: asOf };
      }
      const barSeconds = minutes * 60;
      const tolerance = o.toleranceBars == null ? FRESH_TOLERANCE_BARS : Number(o.toleranceBars);
      const stamp = barAt == null ? null : Number(barAt);
      if (stamp === null || !isFinite(stamp) || stamp <= 0) {
        return { stale: true, reason: 'no-candles', bars: null, bar_seconds: barSeconds,
                 tolerance_bars: tolerance, age_bars: null, age_seconds: null,
                 last_bar: null, as_of: asOf };
      }
      const ageSeconds = nowMs / 1000 - stamp;
      const ageBars = ageSeconds / barSeconds;
      let reason = 'current';
      if (ageBars < -FRESH_AHEAD_BARS) reason = 'ahead-of-clock';
      else if (ageBars > tolerance) reason = 'behind';
      return {
        stale: reason !== 'current',
        reason,
        bars: null,
        bar_seconds: barSeconds,
        tolerance_bars: tolerance,
        age_bars: Math.round(ageBars * 100) / 100,
        age_seconds: Math.round(ageSeconds * 10) / 10,
        last_bar: new Date(stamp * 1000).toISOString(),
        as_of: asOf,
      };
    },
  };

  /* ----------------------------------------------------------
   * 3. Standalone FA Engine (ADR-0006 parity in JS)
   * --------------------------------------------------------- */
  NBX.FA = {
    /* The static market-cap table is gone. `scoreSymbol` now reports that no
     * fundamentals are available; the pages render that sentence instead of a
     * score derived from a table that stopped being true years ago. */
    scoreSymbol(symbol) {
      return { ok: false, unavailable: true, symbol: normSymbol(symbol),
               score: null, vetoes: [], evidence: {},
               message: NBX.UPSTREAM_MSG[DOC_LANG()] };
    }

  };

  /* ----------------------------------------------------------
   * 3b. Units and exchange rules (ADR-0015)
   *
   * The backend converts Rial→Toman, rounds to the market's tick and enforces
   * the exchange minimum at its API boundary. The standalone bundle has no
   * backend, so it needs the same rules in the same place — otherwise the two
   * brokers admit different orders and the one on the phone is the permissive
   * one.
   *
   * Table values come from the Nobitex docs (`amountPrecisions`,
   * `pricePrecisions`, `minOrders` on /v2/options, SmallOrder = 3,000,000 Rial
   * or 11 USDT). `scripts/js_broker_test.js` checks the table against
   * `server/units.py`, so the two cannot drift apart silently.
   * --------------------------------------------------------- */
  const RIAL_PER_TOMAN = 10;
  const AMOUNT_STEP = {
    BTCIRT: 0.000001, BTCUSDT: 0.000001,
    ETHIRT: 0.00001, ETHUSDT: 0.0001,
    SOLIRT: 0.0001, SOLUSDT: 0.0001,
    XRPIRT: 1, XRPUSDT: 0.1,
    ADAIRT: 1, ADAUSDT: 1,
    DOGEIRT: 1, DOGEUSDT: 1,
    TONIRT: 0.001, TONUSDT: 0.001,
    TRXIRT: 1, TRXUSDT: 1,
    USDTIRT: 0.1,
  };
  // Normalized Toman/USDT ticks, not raw Rial ticks.
  const PRICE_STEP = { rls: 1, usdt: 0.01 };
  const MIN_NOTIONAL_QUOTE = { rls: 3000000, usdt: 11 };

  // Decimal-string arithmetic avoids binary ties such as 1.005 / 0.01.
  // No source-unit inference: px and step must already share a quote unit.
  function roundDecimalStep(px, step) {
    const parts = (value) => {
      const [mantissa, exponent = '0'] = String(Math.abs(value)).toLowerCase().split('e');
      const [whole, fraction = ''] = mantissa.split('.');
      return { n: BigInt(whole + fraction), e: Number(exponent) - fraction.length };
    };
    const p = parts(px), s = parts(step), e = Math.min(p.e, s.e);
    const numerator = p.n * (10n ** BigInt(p.e - e));
    const denominator = s.n * (10n ** BigInt(s.e - e));
    const count = (2n * numerator + denominator) / (2n * denominator);
    return Number(String(count * denominator) + 'e' + e) * (px < 0 ? -1 : 1);
  }

  const Units = {
    RIAL_PER_TOMAN,
    isRial: (sym) => /IRT$/.test(String(sym || '').toUpperCase()),
    /** `btc-rls` → `BTCIRT`, `btc-usdt` → `BTCUSDT`; `global` → null. */
    marketSymbol(key) {
      const s = String(key || '').trim().toLowerCase();
      if (!s || s === 'global') return null;
      if (s.indexOf('-') === -1) return s.toUpperCase();
      const parts = s.split('-');
      if (parts.length !== 2 || !parts[0] || !parts[1]) return null;
      const dst = parts[1] === 'rls' || parts[1] === 'irt' ? 'IRT' : parts[1].toUpperCase();
      return parts[0].toUpperCase() + dst;
    },
    quoteOf: (sym) => (Units.isRial(sym) ? 'rls' : 'usdt'),
    amountStep: (sym) => AMOUNT_STEP[String(sym || '').toUpperCase()] || 0.00000001,
    priceStep: (sym) => PRICE_STEP[String(sym || '').toUpperCase()]
                        || PRICE_STEP[Units.quoteOf(sym)],
    // Amounts truncate toward zero; prices round half-up (docs §precision).
    truncateAmount(qty, sym) {
      const step = Units.amountStep(sym);
      if (!(step > 0) || !isFinite(qty)) return 0;
      return Math.floor(Math.max(0, qty) / step) * step;
    },
    roundPrice(px, sym) {
      const step = Units.priceStep(sym);
      if (!(step > 0) || !Number.isFinite(step) || !Number.isFinite(px)) return 0;
      return roundDecimalStep(px, step);
    },
    // Quoted in the market's own quote currency (Rial for IRT pairs).
    minNotionalQuote: (sym) => MIN_NOTIONAL_QUOTE[Units.quoteOf(sym)],
    // Same expression as `units.min_notional_usd`: 3,000,000 Rial = 300,000
    // Toman, divided by the Toman-per-USD rate.
    minNotionalUsd(sym, usdtIrtToman) {
      const q = Units.quoteOf(sym);
      if (q === 'usdt') return MIN_NOTIONAL_QUOTE.usdt;
      if (!(usdtIrtToman > 0)) return 0;
      return MIN_NOTIONAL_QUOTE.rls / RIAL_PER_TOMAN / usdtIrtToman;
    },
    applyPriceOptions(payload) {
      const nb = (payload && payload.nobitex) || {};
      let changed = 0;
      for (const [key, raw] of Object.entries(nb.pricePrecisions || {})) {
        const symbol = Units.marketSymbol(key), value = Number(raw);
        if (!symbol || !(value > 0) || !Number.isFinite(value)) continue;
        const [mantissa, exponent = '0'] = String(value).toLowerCase().split('e');
        const step = Units.isRial(symbol) ? Number(mantissa + 'e' + (Number(exponent) - 1)) : value;
        if (!(step > 0)) continue;
        PRICE_STEP[symbol] = step;
        changed += 1;
      }
      return changed;
    },
    _tables() { return { AMOUNT_STEP, PRICE_STEP, MIN_NOTIONAL_QUOTE }; },
  };
  NBX.Units = Units;

  /* ----------------------------------------------------------
   * 3c. preflight — a port of `risk_engine.preflight`
   *
   * Same gates, same order, same arithmetic, same ids. The backend runs the
   * Python function before it fills anything; this runs here before the
   * standalone broker fills anything. `scripts/js_broker_test.js` feeds the
   * same inputs to both and fails if a single gate disagrees.
   *
   * All amounts are USD, exactly as in Python: the caller converts from the
   * pair's quote currency first. Mixing quote currency into a USD ledger is
   * what let a 9-billion-Toman BTC order look like 9 billion dollars.
   * --------------------------------------------------------- */
  const RISK_DEFAULTS = {
    risk_pct: 0.75,
    max_concurrent: 5,
    max_single_asset_pct: 25.0,
    max_heat_pct: 6.0,
    min_cash_pct: 10.0,
  };
  NBX.RISK_DEFAULTS = RISK_DEFAULTS;

  function preflight(opts) {
    const o = opts || {};
    const equity = Math.max(+(o.equity || 0), 1e-9);
    const cash = +(o.cash || 0);
    const notional = +(o.notional_usd || 0);
    const fee = +(o.fee_usd || 0);
    const riskUsd = +(o.risk_usd || 0);
    const minNotional = +(o.min_notional_usd || 0);
    const openHeat = +(o.open_heat || 0);
    const openPositions = +(o.open_positions || 0);
    const concurrentLimit = +(o.concurrent_limit || 0);
    const maxHeat = +(o.max_heat_pct || 0);
    const maxSingle = +(o.max_single_asset_pct || 0);
    const riskCap = +(o.risk_pct_cap || 0);
    const minCashPct = +(o.min_cash_pct || 0);
    const halted = !!o.halted;
    const closed = !!o.market_closed;

    const riskPct = riskUsd / equity * 100;
    const heatBefore = openHeat;
    const heatAfter = heatBefore + riskPct;
    const minCash = minCashPct / 100 * equity;
    const cashAfter = cash - (notional + fee);
    // 1e-9 absorbes the float overshoot of `size = exactly the cap`.
    const EPS = 1e-9;

    const g = (id, ok, value, limit, detail) => ({
      id, ok: !!ok,
      value: value === null || value === undefined ? null : +value,
      limit: limit === null || limit === undefined ? null : +limit,
      detail: detail || '',
    });
    const money = (v) => '$' + Number(v).toLocaleString('en-US',
      { minimumFractionDigits: 2, maximumFractionDigits: 2 });

    const gates = [
      g('halted', !halted, null, null, halted ? 'kill switch is armed' : ''),
      g('market-closed', !closed, null, null,
        closed ? 'the exchange reports this market as closed' : ''),
      g('concurrent-cap', openPositions < concurrentLimit, openPositions, concurrentLimit,
        openPositions + ' of ' + concurrentLimit + ' slots in use'),
      g('cash-present', cash > 0, cash, 0, cash <= 0 ? 'paper account is empty' : ''),
      g('single-asset-cap', notional <= maxSingle / 100 * equity * (1 + EPS),
        notional / equity * 100, maxSingle,
        'notional ' + (notional / equity * 100).toFixed(2) + '% of equity'),
      g('min-notional', notional >= minNotional - EPS, notional, minNotional,
        (minNotional && notional < minNotional - EPS)
          ? money(notional) + ' is below the exchange minimum (' + money(minNotional) + ')'
          : ''),
      g('risk-cap', riskPct <= riskCap * 1.05, riskPct, riskCap,
        'this order risks ' + riskPct.toFixed(2) + '% of equity'),
      g('heat-cap', heatAfter <= maxHeat, heatAfter, maxHeat,
        'heat ' + heatBefore.toFixed(2) + '% + ' + riskPct.toFixed(2) + '% = ' + heatAfter.toFixed(2) + '%'),
      g('min-cash', cashAfter >= minCash, cashAfter, minCash,
        'cash after the order ' + money(cashAfter) + ', floor ' + money(minCash)),
      g('funds', cashAfter >= 0, cashAfter, 0,
        'needs ' + money(notional + fee) + ', available ' + money(cash)),
    ];
    const firstBlock = gates.find((x) => !x.ok) || null;
    return {
      equity, notional_usd: notional, fee_usd: fee, risk_usd: riskUsd,
      risk_pct: +riskPct.toFixed(6),
      heat_before: heatBefore, heat_after: +heatAfter.toFixed(6),
      max_heat: maxHeat, open_positions: openPositions,
      max_concurrent: concurrentLimit, cash_before: cash, cash_after: cashAfter,
      min_cash: minCash,
      loss_at_stop_usd: riskUsd + fee,
      blocked: gates.some((x) => !x.ok),
      blocked_by: firstBlock ? firstBlock.id : null,
      gates,
    };
  }
  const MIN_RR = 1.5; // parity-tested against risk_engine.MIN_RR
  function executionPlanError(side, entry, stop, tp1, tp2) {
    /* 3.3.5 — same four outcomes, same names as server/paper_trading.py.  One
     * sentence for four faults made production read "execution-plan-invalid"
     * for a stop on the wrong side, an inverted ladder and a fill that walked
     * through TP1; the last one is drift, not a malformed plan. */
    if (!['buy', 'sell'].includes(side) ||
        [entry, stop, tp1, tp2].some(v => !Number.isFinite(v) || v <= 0)) {
      return { error: 'execution-plan-invalid', rr: null };
    }
    const direction = side === 'buy' ? 1 : -1;
    const distance = direction * (entry - stop);
    const reward1 = direction * (tp1 - entry), reward2 = direction * (tp2 - entry);
    if (distance <= 0) return { error: 'execution-stop-behind-fill', rr: null };
    if (reward1 <= 0) return { error: 'execution-fill-past-tp1', rr: null };
    if (reward2 < reward1) return { error: 'execution-targets-inverted', rr: null };
    const rr = reward2 / distance;
    const close = Math.abs(rr - MIN_RR) <= Math.max(1e-12 * Math.max(Math.abs(rr), MIN_RR), 1e-12);
    return { error: rr < MIN_RR && !close ? 'execution-rr-too-low' : null, rr };
  }
  NBX.Risk = { preflight, DEFAULTS: RISK_DEFAULTS, MIN_RR, executionPlanError };
  NBX.preflight = preflight;

  /* A JavaScript port of server/risk_engine.py's §2.4 state machine.  The
   * offline paper book and offline backtest both use this object; keeping a
   * second set of threshold literals here would make the two fallbacks drift. */
  const RISK_TIER_MULTIPLIERS = [1.0, 0.75, 0.5, 0.25];
  const DAILY_HALT_S = 24 * 60 * 60;
  const CONSECUTIVE_COOLDOWN_S = 48 * 60 * 60;
  const MIN_RISK_PCT = 0.25;
  const RISK_POLICY_VERSION = 'adr0008-2.4-resume-baseline-v1';

  class RiskEngine {
    constructor(cfg = {}) {
      this.cfg = Object.assign({
        equity: 100000, risk_pct: 0.75, daily_loss_pct: 3.0,
        weekly_loss_pct: 6.0, consecutive_sl: 3,
      }, cfg || {});
      this.open_heat = 0;
      this._reset();
    }

    _reset() {
      this.daily_pnl = 0;
      this.weekly_pnl = 0;
      this.consecutive_sl = 0;
      this.trigger_reasons = [];
      this.halted = false;
      this.resumed_at = 0;
      this.manual_halt = false;
      this.daily_halt_until = 0;
      this.weekly_halt = false;
      this.weekly_halt_at = 0;
      this.consecutive_cooldown_until = 0;
      this.consecutive_floor = 0;
      this.last_risk_tier_drop_at = 0;
      this.risk_tier = 0;
      this.review_note = '';
      this.reviewed_at = 0;
      this._last_daily_input = null;
      this._last_weekly_input = null;
      this._last_consecutive_input = null;
    }

    get risk_tier_multiplier() {
      const index = Math.max(0, Math.min(Math.trunc(this.risk_tier) || 0,
        RISK_TIER_MULTIPLIERS.length - 1));
      return RISK_TIER_MULTIPLIERS[index];
    }

    get effective_risk_pct() {
      const base = Math.max(0, +this.cfg.risk_pct || 0);
      const floor = Math.min(base, MIN_RISK_PCT);
      return Math.max(floor, base * this.risk_tier_multiplier);
    }

    drop_risk_tier(now) {
      const stamp = now == null ? Date.now() / 1000 : +now;
      if (this.risk_tier < RISK_TIER_MULTIPLIERS.length - 1) {
        this.risk_tier += 1;
        this.last_risk_tier_drop_at = stamp;
      }
      return this.risk_tier;
    }

    _sync_halt(now) {
      const old = new Set(this.trigger_reasons || []);
      if (old.has('weekly-loss-halt')) this.weekly_halt = true;
      const legacyManual = !!this.halted && old.size === 0;
      if (this.manual_halt || old.has('manual-halt') || legacyManual) this.manual_halt = true;
      const reasons = [];
      if (this.manual_halt) reasons.push('manual-halt');
      if (this.daily_halt_until > now) reasons.push('daily-loss-halt');
      if (this.weekly_halt) reasons.push('weekly-loss-halt');
      if (this.consecutive_cooldown_until > now) reasons.push('consecutive-stop-halt');
      const known = new Set(['manual-halt', 'daily-loss-halt', 'weekly-loss-halt',
        'consecutive-stop-halt']);
      for (const reason of old) if (!known.has(reason)) reasons.push(reason);
      this.trigger_reasons = Array.from(new Set(reasons)).sort();
      this.halted = this.trigger_reasons.length > 0;
      return this.trigger_reasons;
    }

    triggers(portfolioPnlToday, weekly, consecutive, now) {
      const stamp = now == null ? Date.now() / 1000 : +now;
      const old = new Set(this.trigger_reasons || []);
      const daily = +portfolioPnlToday || 0;
      const week = +weekly || 0;
      const streak = Math.trunc(+consecutive || 0);
      const dailyLimit = Number.isFinite(+this.cfg.daily_loss_pct) ? +this.cfg.daily_loss_pct : 3.0;
      const weeklyLimit = Number.isFinite(+this.cfg.weekly_loss_pct) ? +this.cfg.weekly_loss_pct : 6.0;
      const consecutiveLimit = Number.isFinite(+this.cfg.consecutive_sl)
        ? Math.trunc(+this.cfg.consecutive_sl) : 3;
      const first = this._last_daily_input === null && this._last_weekly_input === null
        && this._last_consecutive_input === null;
      let dailyChanged = this._last_daily_input !== daily;
      let weeklyChanged = this._last_weekly_input !== week;
      let consecutiveChanged = this._last_consecutive_input !== streak;
      if (first) {
        if (this.daily_halt_until || old.has('daily-loss-halt')) dailyChanged = false;
        if (this.weekly_halt || old.has('weekly-loss-halt')) weeklyChanged = false;
        if (this.consecutive_cooldown_until || old.has('consecutive-stop-halt')) consecutiveChanged = false;
      }
      this._last_daily_input = daily;
      this._last_weekly_input = week;
      this._last_consecutive_input = streak;
      if (old.has('daily-loss-halt') && this.daily_halt_until === 0) this.daily_halt_until = stamp + DAILY_HALT_S;
      if (old.has('weekly-loss-halt')) {
        this.weekly_halt = true;
        if (!this.weekly_halt_at) this.weekly_halt_at = stamp;
      }
      if (old.has('consecutive-stop-halt') && this.consecutive_cooldown_until === 0) {
        this.consecutive_cooldown_until = stamp + CONSECUTIVE_COOLDOWN_S;
      }
      if (old.has('manual-halt')) this.manual_halt = true;
      this.daily_pnl = daily;
      this.weekly_pnl = week;
      this.consecutive_sl = streak;
      if (dailyChanged && daily <= -dailyLimit
          && this.daily_halt_until <= stamp) this.daily_halt_until = stamp + DAILY_HALT_S;
      if (weeklyChanged && week <= -weeklyLimit) {
        if (!this.weekly_halt) this.weekly_halt_at = stamp;
        this.weekly_halt = true;
      }
      if (consecutiveChanged && streak >= consecutiveLimit
          && this.consecutive_cooldown_until <= stamp) {
        this.consecutive_cooldown_until = stamp + CONSECUTIVE_COOLDOWN_S;
        this.consecutive_floor = stamp;
        this.drop_risk_tier(stamp);
      }
      this._sync_halt(stamp);
      const reasons = [];
      if (daily <= -dailyLimit) reasons.push('daily-loss-halt');
      if (week <= -weeklyLimit) reasons.push('weekly-loss-halt');
      if (streak >= consecutiveLimit) reasons.push('consecutive-stop-halt');
      return reasons;
    }

    resume(note = '', options = {}, now) {
      const stamp = now == null ? Date.now() / 1000 : +now;
      const opts = options || {};
      const text = String(note || '').trim();
      const weeklyActive = this.weekly_halt || (this.trigger_reasons || []).includes('weekly-loss-halt');
      if ((weeklyActive || opts.restore_risk_tier === true) && !text) {
        throw new Error('review-note-required');
      }
      this.manual_halt = false;
      this.daily_halt_until = 0;
      this.weekly_halt = false;
      this.weekly_halt_at = 0;
      this.consecutive_cooldown_until = 0;
      this.consecutive_floor = stamp;
      this.resumed_at = stamp;
      this.trigger_reasons = [];
      this.halted = false;
      this.daily_pnl = 0;
      this.weekly_pnl = 0;
      this.consecutive_sl = 0;
      this._last_daily_input = 0;
      this._last_weekly_input = 0;
      this._last_consecutive_input = 0;
      if (text) { this.review_note = text; this.reviewed_at = stamp; }
      if (opts.restore_risk_tier === true) {
        this.risk_tier = 0;
        this.last_risk_tier_drop_at = 0;
      }
      return {
        resumed_at: stamp, review_note_recorded: !!text, risk_tier: this.risk_tier,
        effective_risk_pct: this.effective_risk_pct,
        risk_tier_restored: opts.restore_risk_tier === true,
      };
    }
  }

  NBX.RiskEngine = RiskEngine;
  NBX.RISK_TIER_MULTIPLIERS = RISK_TIER_MULTIPLIERS;
  NBX.RISK_POLICY_VERSION = RISK_POLICY_VERSION;

  /* ----------------------------------------------------------
   * 4. Standalone Risk & Paper Broker Engine (ADR-0008/0009)
   * --------------------------------------------------------- */
  const PAPER_START_EQUITY = 100000;
  /** Per-leg fee, same 0.2 % the Python broker charges (FEE_PCT). */
  // Per-leg fee for the USDT book at the base tier (Nobitex's published
  // schedule, 2026-12-27: 0.10 % maker / 0.13 % taker). The server charges
  // the toman book 0.25 %/leg; this browser preview models USDT only and
  // `server/tests/test_single_source_constants.py` keeps it equal to
  // `fees.FEE_PCT` (the USDT taker default).
  const PAPER_FEE_PCT = 0.0013;

  /*: The ladder used when a payload names no stop/targets — i.e. the page is
   * running without a backend, because with one the server always sends all
   * three. These are the live plan's multiples (`rr_levels` in
   * server/risk_engine.py), not the backtester's: the same numbers the Python
   * engine applies, expressed against the same 3.8 % stop, instead of the three
   * percentages that happened to approximate them. */
  const PAPER_STOP_PCT = 0.038;
  const PAPER_RR_LEVELS = [1.2, 2.0];

  /** Stop and take-profits for a side, derived from the stop distance. */
  function fallbackExits(px, side) {
    const dir = side === 'buy' ? 1 : -1;
    const dist = px * PAPER_STOP_PCT;
    return {
      stop: px - dir * dist,
      tp1: px + dir * dist * PAPER_RR_LEVELS[0],
      tp2: px + dir * dist * PAPER_RR_LEVELS[PAPER_RR_LEVELS.length - 1],
    };
  }

  /*: Quote units per USD, exactly like `PaperBroker._quote_rate`: 1 for USDT
   * pairs, USDTIRT for IRT pairs. Everything the gates see is then in USD, so
   * a 9-billion-Toman BTC order is compared with a 100,000-dollar balance
   * instead of being called 9 billion. */
  function quoteRate(symbol) {
    if (!Units.isRial(symbol)) return 1;
    const eng = NBX.core && NBX.core.engine;
    const rows = (eng && eng.universe) || [];
    const row = rows.find((r) => r && r.symbol === 'USDTIRT');
    const px = row ? +row.last : 0;
    if (px > 0) return px;
    // The engine may have a premium figure even when the universe is partial.
    const p = eng && +eng.premium;
    return p > 0 ? p : 0;
  }

  NBX.Paper = {
    start_equity: PAPER_START_EQUITY,
    equity: PAPER_START_EQUITY,
    cash: PAPER_START_EQUITY,
    openHeat: 0,
    dailyPnl: 0,
    halted: false,
    positions: [],
    closed: [],
    /** Betas for markets the exchange has closed, e.g. new Set(['DOGEIRT']). */
    closedMarkets: new Set(),
    /** Risk limits, identical to `risk_engine.RiskConfig` defaults. */
    cfg: Object.assign({}, RISK_DEFAULTS, {
      daily_loss_pct: 3.0, weekly_loss_pct: 6.0, consecutive_sl: 3,
    }),
    risk: new RiskEngine({
      equity: PAPER_START_EQUITY, risk_pct: 0.75,
      daily_loss_pct: 3.0, weekly_loss_pct: 6.0, consecutive_sl: 3,
    }),
    /** Portion-level exits are retained for the same daily/weekly accounting
     * as the server.  A position snapshot alone cannot represent TP1/partial. */
    riskEvents: [],
    resumeBaselines: {},
    resumeBaselineAt: 0,
    resumeBaselineMigrated: false,
    quoteRate,
    halt() {
      this.halted = true;
      this.risk.manual_halt = true;
      this.risk.halted = true;
      if (!this.risk.trigger_reasons.includes('manual-halt')) this.risk.trigger_reasons.push('manual-halt');
      this.risk.trigger_reasons.sort();
      this.save();
      return this.getMetrics();
    },
    resume(note = '', options = {}, now) {
      const stamp = now == null ? Date.now() / 1000 : +now;
      this.risk.resume(note, options || {}, stamp);
      this.halted = false;
      this.captureResumeBaseline(stamp);
      this.save();
      return this.getMetrics();
    },

    _open() { return this.positions.filter((p) => p.state !== 'CLOSED'); },

    save() {
      const riskFields = [
        'daily_pnl', 'weekly_pnl', 'consecutive_sl', 'trigger_reasons', 'halted',
        'resumed_at', 'manual_halt', 'daily_halt_until', 'weekly_halt', 'weekly_halt_at',
        'consecutive_cooldown_until', 'consecutive_floor', 'last_risk_tier_drop_at',
        'risk_tier', 'review_note', 'reviewed_at', '_last_daily_input',
        '_last_weekly_input', '_last_consecutive_input',
      ];
      const risk = {};
      for (const key of riskFields) risk[key] = this.risk[key];
      try {
        localStorage.setItem('nbx_paper_state_v1', JSON.stringify({
          start_equity: this.start_equity, equity: this.equity, cash: this.cash,
          openHeat: this.openHeat, dailyPnl: this.dailyPnl, halted: this.halted,
          positions: this.positions, closed: this.closed, riskEvents: this.riskEvents,
          resumeBaselines: this.resumeBaselines, resumeBaselineAt: this.resumeBaselineAt,
          resumeBaselineMigrated: this.resumeBaselineMigrated,
          cfg: this.cfg, risk,
        }));
        return true;
      } catch (_) { return false; }
    },

    load() {
      try {
        const raw = localStorage.getItem('nbx_paper_state_v1');
        if (!raw) return false;
        const value = JSON.parse(raw);
        if (!value || !Array.isArray(value.positions) || !Array.isArray(value.closed)) return false;
        this.start_equity = +value.start_equity || PAPER_START_EQUITY;
        this.equity = +value.equity || this.start_equity;
        this.cash = +value.cash || 0;
        this.openHeat = +value.openHeat || 0;
        this.dailyPnl = +value.dailyPnl || 0;
        this.halted = !!value.halted;
        this.positions = value.positions;
        const byId = new Map(this.positions.map((p) => [p.id, p]));
        this.closed = value.closed.map((p) => byId.get(p.id) || p);
        this.riskEvents = Array.isArray(value.riskEvents) ? value.riskEvents : this.closed
          .filter((p) => p.state === 'CLOSED' && Number.isFinite(+(p.realized_pnl || 0)))
          .map((p) => ({
            ts: +(p.closed_at || p.opened_at || 0), kind: 'close', position_id: p.id,
            qty: +p.filled_qty || +p.qty || +p.requested_qty || 0,
            pnl: +(p.realized_pnl || 0), reason: p.close_reason || 'legacy-close',
            clientOrderId: p.client_order_id,
          }));
        this.resumeBaselines = value.resumeBaselines && typeof value.resumeBaselines === 'object'
          ? value.resumeBaselines : {};
        this.resumeBaselineAt = +value.resumeBaselineAt || 0;
        this.resumeBaselineMigrated = !!value.resumeBaselineMigrated;
        this.cfg = Object.assign({}, this.cfg, value.cfg || {});
        const savedRisk = value.risk || {};
        this.risk = new RiskEngine({
          equity: this.equity, risk_pct: this.cfg.risk_pct,
          daily_loss_pct: this.cfg.daily_loss_pct, weekly_loss_pct: this.cfg.weekly_loss_pct,
          consecutive_sl: this.cfg.consecutive_sl,
        });
        for (const key of Object.keys(savedRisk)) {
          if (key in this.risk && savedRisk[key] != null) this.risk[key] = savedRisk[key];
        }
        this.risk.trigger_reasons = Array.isArray(this.risk.trigger_reasons)
          ? this.risk.trigger_reasons : [];
        this.risk.open_heat = this.openHeat;
        return true;
      } catch (_) { return false; }
    },

    _syncRiskConfig() {
      this.risk.cfg.equity = this.equity;
      this.risk.cfg.risk_pct = +(this.cfg.risk_pct == null ? 0.75 : this.cfg.risk_pct);
      this.risk.cfg.daily_loss_pct = +(this.cfg.daily_loss_pct == null ? 3 : this.cfg.daily_loss_pct);
      this.risk.cfg.weekly_loss_pct = +(this.cfg.weekly_loss_pct == null ? 6 : this.cfg.weekly_loss_pct);
      this.risk.cfg.consecutive_sl = Math.trunc(+(this.cfg.consecutive_sl == null ? 3 : this.cfg.consecutive_sl));
      this.risk.open_heat = this.openHeat;
    },

    _positionUnrealized(pos, mark) {
      if (!pos || pos.state === 'CLOSED' || !(+(pos.filled_qty || 0) > 0)) return null;
      const rate = +(pos.quote_usd || 0) > 0 ? +pos.quote_usd : 1;
      const qty = +pos.filled_qty;
      const px = +(mark || pos.last_price || pos.entry_price || 0);
      let cost = +(pos.size_usd || 0);
      if (!(cost > 0) && +(pos.size_quote || 0) > 0) cost = +pos.size_quote / rate;
      if (!(cost > 0)) cost = +pos.entry_price * qty / rate;
      if (!(rate > 0) || !(px > 0) || !(cost > 0)) return null;
      const value = qty * px / rate;
      const pnl = pos.side === 'sell' ? cost - value : value - cost;
      return Number.isFinite(pnl) ? pnl : null;
    },

    _rawUnrealized() {
      return this._open().reduce((sum, p) => {
        const pnl = this._positionUnrealized(p, p.last_price || p.entry_price);
        return sum + (pnl == null ? 0 : pnl);
      }, 0);
    },

    _baselineFor(pos) {
      if (!(this.risk.resumed_at > 0)) return null;
      const value = this.resumeBaselines[pos.id];
      if (!value) return null;
      const pnl = +value.pnl_usd, qty = +value.filled_qty;
      return Number.isFinite(pnl) && Number.isFinite(qty) && qty > 0 ? [pnl, qty] : null;
    },

    _remainingBaseline(pos) {
      const value = this._baselineFor(pos);
      if (!value) return null;
      const ratio = Math.min(1, Math.max(0, +pos.filled_qty / value[1]));
      return [value[0] * ratio, value[1]];
    },

    _riskUnrealized() {
      return this._open().reduce((sum, p) => {
        const raw = this._positionUnrealized(p, p.last_price || p.entry_price);
        if (raw == null) return sum;
        const baseline = this._remainingBaseline(p);
        return sum + (baseline ? raw - baseline[0] : raw);
      }, 0);
    },

    captureResumeBaseline(now, migrate = false) {
      const floor = this.risk.resumed_at;
      this.resumeBaselineAt = now;
      this.resumeBaselineMigrated = !!migrate;
      this.resumeBaselines = {};
      for (const p of this._open()) {
        if (migrate && floor > 0 && +(p.opened_at || 0) >= floor) continue;
        const pnl = this._positionUnrealized(p, p.last_price || p.entry_price);
        if (pnl != null) this.resumeBaselines[p.id] = { pnl_usd: pnl, filled_qty: +p.filled_qty };
      }
    },

    _ensureResumeBaseline(now) {
      if (this.risk.resumed_at > 0 && this.resumeBaselineAt !== this.risk.resumed_at) {
        this.captureResumeBaseline(this.risk.resumed_at, true);
      }
    },

    _riskExitPnl(pos, qty, pnl) {
      const baseline = this._baselineFor(pos);
      if (!baseline || !(qty > 0)) return [pnl, 0];
      const allocated = baseline[0] * Math.min(1, qty / baseline[1]);
      return [pnl - allocated, allocated];
    },

    _eventRiskPnl(event) {
      const raw = +(event.pnl || 0);
      if (!(this.risk.resumed_at > 0)) return raw;
      if (event.risk_pnl != null && Number.isFinite(+event.risk_pnl)) return +event.risk_pnl;
      const pos = [...this.positions, ...this.closed].find((p) => p.id === event.position_id
        || (event.clientOrderId && p.client_order_id === event.clientOrderId));
      if (!pos) return raw;
      const baseline = this._baselineFor(pos);
      return baseline ? raw - baseline[0] * Math.min(1, +event.qty / baseline[1]) : raw;
    },

    refreshRiskTriggers(now) {
      const stamp = now == null ? Date.now() / 1000 : +now;
      this._syncRiskConfig();
      this._ensureResumeBaseline(stamp);
      const date = new Date(stamp * 1000);
      const dayStart = Date.UTC(date.getUTCFullYear(), date.getUTCMonth(), date.getUTCDate()) / 1000;
      const weekStart = dayStart - ((date.getUTCDay() + 6) % 7) * 86400;
      const floor = this.risk.resumed_at || 0;
      const dailyStart = Math.max(dayStart, floor), weeklyStart = Math.max(weekStart, floor);
      let dailyRaw = 0, weeklyRaw = 0, dailyRisk = 0, weeklyRisk = 0;
      for (const event of this.riskEvents || []) {
        const ts = +event.ts, raw = +(event.pnl || 0), risk = this._eventRiskPnl(event);
        if (ts >= dailyStart) { dailyRaw += raw; dailyRisk += risk; }
        if (ts >= weeklyStart) { weeklyRaw += raw; weeklyRisk += risk; }
      }
      const rawUnrealized = this._rawUnrealized(), riskUnrealized = this._riskUnrealized();
      const equity = Math.max(+this.equity || 0, 1e-9);
      const dailyPct = (dailyRisk + riskUnrealized) / equity * 100;
      const weeklyPct = (weeklyRisk + riskUnrealized) / equity * 100;
      const cooldownActive = this.risk.consecutive_cooldown_until > stamp;
      let closed = this.positions.filter((p) => p.state === 'CLOSED' && +p.closed_at >= floor)
        .sort((a, b) => +a.closed_at - +b.closed_at);
      if (!cooldownActive && this.risk.consecutive_floor > floor) {
        closed = closed.filter((p) => +p.closed_at > this.risk.consecutive_floor);
      }
      let streak = 0;
      for (const p of closed) streak = p.close_reason === 'sl-hit' ? streak + 1 : 0;
      this.risk.triggers(dailyPct, weeklyPct, streak, stamp);
      if (this.halted && !this.risk.manual_halt && !this.risk.trigger_reasons.length) {
        this.risk.manual_halt = true;
        this.risk._sync_halt(stamp);
      }
      this.dailyPnl = this.risk.daily_pnl;
      this.lastRiskState = {
        daily_pnl_pct: dailyPct, weekly_pnl_pct: weeklyPct,
        realized_daily_pnl_usd: dailyRaw, realized_weekly_pnl_usd: weeklyRaw,
        risk_realized_daily_pnl_usd: dailyRisk, risk_realized_weekly_pnl_usd: weeklyRisk,
        unrealized_pnl_usd: rawUnrealized, risk_unrealized_pnl_usd: riskUnrealized,
        consecutive_sl: streak, reasons: this.risk.trigger_reasons.slice(),
        risk_tier: this.risk.risk_tier, effective_risk_pct: this.risk.effective_risk_pct,
        resume_baseline_at: this.resumeBaselineAt,
      };
      this.save();
      return this.lastRiskState;
    },

    _markEquity() {
      const openVal = this._open().reduce((a, p) => {
        const rate = p.quote_usd > 0 ? p.quote_usd : 1;
        return a + (p.filled_qty * (p.last_price || p.entry_price)) / rate;
      }, 0);
      this.equity = this.cash + openVal;
      return this.equity;
    },

    /*: The offline bundle has no event stream to read, so it derives the same
     * shape from its own positions. Same fields, so the table renders one way;
     * anything it cannot know (`fee`, slippage) stays null instead of 0. */
    orderRows() {
      return this.positions.map((p) => ({
        clientOrderId: p.client_order_id || null, symbol: p.symbol, side: p.side,
        type: p.execution || 'unknown', price: p.entry_price, amount: p.qty,
        requested: p.requested_qty > 0 ? p.requested_qty : null,
        filled: p.qty, entry_filled: p.qty,
        filled_pct: p.requested_qty > 0 ? +(p.qty / p.requested_qty * 100).toFixed(1) : null,
        remaining_open: p.state === 'CLOSED' ? 0 : p.filled_qty,
        retained_exit_qty: null, fee: null, slip_bps: null, adverse_slip_bps: null,
        pnl_usd: p.realized_pnl ?? null, pnl_usd_basis: 'browser-position-snapshot',
        state: p.state, position_state: p.state, reason: null, source: 'browser',
        record_kind: 'position-snapshot', position_link: 'browser-position', event_details: [],
        opened_at: p.opened_at, opened_at_basis: 'position-opened-at',
        opened_at_iso: new Date(p.opened_at * 1000).toISOString(),
        closed_at_iso: null, close_reason: null,
      }));
    },

    getMetrics() {
      const open = this._open();
      const pnls = this.closed.map((p) => p.realized_pnl || 0);
      const wins = pnls.filter((v) => v > 0);
      const losses = pnls.filter((v) => v <= 0);
      const gp = wins.reduce((a, b) => a + b, 0);
      const gl = Math.abs(losses.reduce((a, b) => a + b, 0));
      return {
        trades: pnls.length,
        start_equity: this.start_equity,
        openPositions: open.length,
        cash: +this.cash.toFixed(2),
        equity: +this.equity.toFixed(2),
        hit_rate: pnls.length ? +((wins.length / pnls.length) * 100).toFixed(1) : 0,
        profit_factor: gl > 0 ? Math.min(99.99, +(gp / gl).toFixed(2)) : gp > 0 ? 99.99 : 0,
        expectancy: pnls.length ? +(pnls.reduce((a, b) => a + b, 0) / pnls.length).toFixed(2) : 0,
        expectancy_r: 0,
        max_drawdown: 0,
        daily_pnl: this.dailyPnl,
      };
    },

    /*: What the broker would do with this order, without doing it. Same ten
     * gates, same order of evaluation, as `/api/risk/whatif`. */
    preflightOrder(payload) {
      const sym = normSymbol(payload.symbol || 'BTCIRT');
      const side = (payload.side || 'buy').toLowerCase();
      const px = Units.roundPrice(+(payload.price || 0), sym);
      const qty = Units.truncateAmount(+(payload.qty || 0), sym);
      const rate = quoteRate(sym);
      const empty = {
        ok: false, symbol: sym, side, qty, price: px, rate,
        gates: [], blocked: true, blocked_by: null,
      };
      if (!(px > 0) || !(qty > 0)) return Object.assign({}, empty, { error: 'precision' });
      /* A limit order is not a promise to fill. The standalone broker has no
       * book, only the last traded price it is given, so the honest test is
       * whether the given price is reachable at all: a buy limit above the
       * last trade is marketable, a buy limit below it is not. This mirrors
       * `PaperBroker._execution_price(..., limit=price)` on the server, which
       * checks the same condition against real depth. Without it the browser
       * accepted orders the server refuses, and the parity test said so. */
      const last = +((NBX.core && NBX.core.engine && NBX.core.engine.universe || [])
        .find((u) => u && u.symbol === sym) || {}).last || 0;
      if (last > 0) {
        const crosses = side === 'buy' ? px >= last : px <= last;
        if (!crosses) {
          return Object.assign({}, empty, {
            error: 'no-cross',
            blocked_by: 'no-cross',
            message: 'no-cross: book did not trade through the limit ' + px +
                     ' for ' + side + '; nothing filled',
          });
        }
      }
      const exits = fallbackExits(px, side);
      const stop = +(payload.stop ?? exits.stop);
      const tp1 = +(payload.tp1 ?? exits.tp1), tp2 = +(payload.tp2 ?? exits.tp2);
      const plan = executionPlanError(side, px, stop, tp1, tp2);
      if (plan.error) {
        return Object.assign({}, empty, { error: plan.error, blocked_by: plan.error });
      }
      if (!(rate > 0)) {
        return Object.assign({}, empty, {
          error: 'no-fx-rate',
          message: 'USDTIRT price unavailable; an IRT order cannot be valued in USD',
        });
      }
      const notionalQuote = px * qty;
      const notionalUsd = notionalQuote / rate;
      const feeUsd = notionalQuote * PAPER_FEE_PCT / rate;
      const riskUsd = Math.abs(px - stop) * qty / rate;
      this._syncRiskConfig();
      const pf = preflight({
        equity: this.equity, cash: this.cash,
        open_heat: this.openHeat, open_positions: this._open().length,
        concurrent_limit: this.cfg.max_concurrent,
        max_heat_pct: this.cfg.max_heat_pct,
        min_cash_pct: this.cfg.min_cash_pct,
        max_single_asset_pct: this.cfg.max_single_asset_pct,
        risk_pct_cap: this.risk.effective_risk_pct,
        halted: !!(this.halted || this.risk.halted),
        notional_usd: notionalUsd, fee_usd: feeUsd, risk_usd: riskUsd,
        min_notional_usd: Units.minNotionalUsd(sym, rate),
        market_closed: this.closedMarkets.has(sym),
      });
      return { ok: !pf.blocked, symbol: sym, side, qty, price: px, rate,
               notional_quote: notionalQuote, notional_usd: notionalUsd,
               projected: pf };
    },

    placeOrder(payload) {
      const sym = normSymbol(payload.symbol || 'BTCIRT');
      const side = (payload.side || 'buy').toLowerCase();
      if (!+(payload.price || 0)) {
        return { ok: false, unavailable: true,
                 error: 'price unavailable: the exchange is unreachable — pass the last traded price explicitly' };
      }
      if (!+(payload.qty || 0)) return { ok: false, error: 'qty is required' };

      this.refreshRiskTriggers();
      const pf = this.preflightOrder(payload);
      if (pf.error) {
        return { ok: false, error: pf.error, blocked_by: pf.blocked_by, message: pf.message, projection: null };
      }
      if (pf.projected.blocked) {
        // The id and the sentence, exactly as the backend refuses: the two
        // brokers must not describe the same rejection differently.
        const gate = pf.projected.gates.find((g) => !g.ok);
        return {
          ok: false,
          error: pf.projected.blocked_by + ': ' + (gate ? gate.detail : ''),
          blocked_by: pf.projected.blocked_by,
          projection: pf.projected,
        };
      }

      const px = pf.price;
      const qty = pf.qty;
      const notional = pf.notional_quote;
      const exits = fallbackExits(px, side);
      const stop = +(payload.stop ?? exits.stop);
      const tp1 = +(payload.tp1 ?? exits.tp1);
      const tp2 = +(payload.tp2 ?? exits.tp2);
      const pos = {
        id: 'pp-' + Date.now() + '-' + sym,
        symbol: sym,
        side,
        entry_price: px,
        qty,
        size_quote: notional,
        stop,
        tp1,
        tp2,
        stop_pct: +((Math.abs(px - stop) / Math.max(px, 1e-6)) * 100).toFixed(2),
        opened_at: Date.now() / 1000,
        state: 'OPEN',
        realized_pnl: 0,
        filled_qty: qty,
        tp1_filled: false,
        last_price: px,
        quote: Units.isRial(sym) ? 'IRT' : 'USDT',
        quote_usd: pf.rate,
        size_usd: pf.notional_usd,
        risk_usd: pf.projected.risk_usd,
        risk_pct: pf.projected.risk_pct,
        client_order_id: 'nobi-' + Date.now() + '-' + Math.random().toString(16).slice(2, 10),
      };
      this.positions.unshift(pos);
      this.cash -= pf.notional_usd + pf.projected.fee_usd;
      this.openHeat = +(this.openHeat + pf.projected.risk_pct).toFixed(4);
      this.risk.open_heat = this.openHeat;
      this._markEquity();
      this.save();
      return { ok: true, position: pos, projection: pf.projected, metrics: this.getMetrics() };
    },

    closePosition(id, exitPrice) {
      const pos = this.positions.find((p) => p.id === id && p.state !== 'CLOSED');
      if (!pos) return { ok: false, error: 'position not found' };
      const px = Units.roundPrice(+(exitPrice || pos.last_price || 0), pos.symbol);
      if (!(px > 0)) return { ok: false, error: 'exit price is required' };
      const rate = pos.quote_usd > 0 ? pos.quote_usd : 1;
      const soldQty = +pos.filled_qty;
      const outQuote = px * soldQty;
      const feeQuote = outQuote * PAPER_FEE_PCT;
      const pnl = (outQuote - pos.size_quote) / rate - feeQuote / rate;
      const now = Date.now() / 1000;
      const riskPnl = this._riskExitPnl(pos, soldQty, pnl);
      this.riskEvents.push({
        ts: now, kind: 'close', position_id: pos.id, qty: soldQty,
        pnl, risk_pnl: riskPnl[0], risk_resume_baseline_pnl: riskPnl[1],
        clientOrderId: pos.client_order_id, reason: 'manual',
      });
      this.cash += pos.size_usd || (pos.size_quote / rate);
      this.cash += pnl;
      pos.realized_pnl = pnl;
      pos.state = 'CLOSED';
      pos.last_price = px;
      pos.closed_at = now;
      pos.close_reason = 'manual';
      this.closed.unshift(pos);
      this.openHeat = Math.max(0, +(this.openHeat - (pos.risk_pct || 0)).toFixed(4));
      this.risk.open_heat = this.openHeat;
      this._markEquity();
      this.refreshRiskTriggers(now);
      return { ok: true, position: pos, metrics: this.getMetrics() };
    },
  };
  // Restore only the offline ledger.  Server mode never reads or writes this
  // browser-local state; storage denial simply leaves the in-memory book.
  NBX.Paper.load();

  /* ----------------------------------------------------------
   * 5. Standalone Walk-Forward Backtest & Grid Engine (ADR-0009)
   * --------------------------------------------------------- */
  NBX.Backtest = {
    /** The per-leg fee a run uses when it names no `fee_pct` — one number, one
     *  home (see PAPER_FEE_PCT above). Exposed so a caller or a test can derive
     *  the cost model instead of repeating a literal that goes stale. */
    FEE_PCT: PAPER_FEE_PCT,
    runWindow(candles, symbol, tf, cfg) {
      const initEq = +(cfg.initial_equity || cfg.equity || 50000);
      let equity;
      let cash = initEq;
      const baseRiskPct = +(cfg.risk_pct || 0.75);
      const stopK = +(cfg.atr_stop_k || 2.0);
      const maxOpen = +(cfg.max_concurrent || 5);
      const maxSingleAssetPct = +(cfg.max_single_asset_pct == null ? 25 : cfg.max_single_asset_pct);
      const feePct = cfg.fee_pct == null ? PAPER_FEE_PCT : +cfg.fee_pct;
      if (!isFinite(feePct) || feePct < 0 || feePct >= 0.10) throw new Error('fee_pct must be finite and in [0, 0.10)');
      // Same cost model as the server: an offline backtest that fills at the
      // exact price is not a cheaper backtest, it is a different one. 0 is
      // accepted, and then `costs_modeled` below refuses to certify the run.
      const slipBps = cfg.slippage_bps == null ? 6 : Math.max(0, +cfg.slippage_bps);
      const slip = slipBps / 10000;
      const tp1R = +(cfg.tp1_r == null ? 1.2 : cfg.tp1_r);
      const tp2R = +(cfg.tp2_r == null ? 2.0 : cfg.tp2_r);
      if (!isFinite(tp1R) || !isFinite(tp2R) || tp1R <= 0 || tp2R <= tp1R) {
        throw new Error('require finite 0 < tp1_r < tp2_r');
      }
      const openPos = [];
      const closed = [];
      const equityCurve = [];
      const signalSeries = cfg._signals || TA.scoreSeries(candles, cfg);
      let ambiguous = 0;
      const riskTriggersEnabled = cfg.risk_triggers !== false;
      const dailyLossLimit = Math.abs(+(cfg.daily_loss_halt_pct == null ? 3 : cfg.daily_loss_halt_pct));
      const weeklyLossLimit = Math.abs(+(cfg.weekly_loss_halt_pct == null ? 6 : cfg.weekly_loss_halt_pct));
      const consecutiveLimit = Math.max(1, Math.floor(+(cfg.consecutive_sl_halt == null ? 3 : cfg.consecutive_sl_halt)));
      const riskEngine = new RiskEngine({
        equity: initEq, risk_pct: baseRiskPct, daily_loss_pct: dailyLossLimit,
        weekly_loss_pct: weeklyLossLimit, consecutive_sl: consecutiveLimit,
      });
      const riskEvents = [];
      let triggerHalted = false;
      const triggerReasons = new Set();
      let triggerDaily = 0, triggerWeekly = 0, triggerConsecutive = 0;
      let tradeSeq = 0, lastRiskEvidence = {};

      const positionUnrealized = (tr, mark) => {
        if (!(tr.qty > 0) || !(tr.entry > 0) || !(mark > 0)) return null;
        const pnl = (mark - tr.entry) * tr.qty - tr.entry * tr.qty * feePct;
        return Number.isFinite(pnl) ? pnl : null;
      };
      const rawUnrealized = (mark) => openPos.reduce((sum, tr) => {
        const pnl = positionUnrealized(tr, mark);
        return sum + (pnl == null ? 0 : pnl);
      }, 0);
      const eventRiskPnl = (event) => event.risk_pnl == null ? +(event.pnl || 0) : +event.risk_pnl;
      const refreshRisk = (stamp, mark, currentEquity) => {
        if (!riskTriggersEnabled) {
          triggerHalted = false; triggerReasons.clear();
          return;
        }
        const date = new Date(stamp * 1000);
        const dayStart = Date.UTC(date.getUTCFullYear(), date.getUTCMonth(), date.getUTCDate()) / 1000;
        const weekStart = dayStart - ((date.getUTCDay() + 6) % 7) * 86400;
        const floor = riskEngine.resumed_at || 0;
        const dailyStart = Math.max(dayStart, floor), weeklyStart = Math.max(weekStart, floor);
        let dailyRaw = 0, weeklyRaw = 0, dailyRisk = 0, weeklyRisk = 0;
        for (const event of riskEvents) {
          const ts = +event.ts, raw = +(event.pnl || 0), risk = eventRiskPnl(event);
          if (ts >= dailyStart) { dailyRaw += raw; dailyRisk += risk; }
          if (ts >= weeklyStart) { weeklyRaw += raw; weeklyRisk += risk; }
        }
        const rawUPnl = rawUnrealized(mark), riskUPnl = rawUPnl;
        const dailyPct = (dailyRisk + riskUPnl) / Math.max(currentEquity, 1e-9) * 100;
        const weeklyPct = (weeklyRisk + riskUPnl) / Math.max(currentEquity, 1e-9) * 100;
        const cooldownActive = riskEngine.consecutive_cooldown_until > stamp;
        let closedForStreak = closed.filter((tr) => tr.exit_t != null && +tr.exit_t >= floor);
        if (!cooldownActive && riskEngine.consecutive_floor > floor) {
          closedForStreak = closedForStreak.filter((tr) => +tr.exit_t > riskEngine.consecutive_floor);
        }
        closedForStreak.sort((a, b) => +a.exit_t - +b.exit_t);
        let streak = 0;
        for (const tr of closedForStreak) streak = tr.reason === 'sl' || tr.reason === 'sl-ambiguous' ? streak + 1 : 0;
        const thresholdReasons = riskEngine.triggers(dailyPct, weeklyPct, streak, stamp);
        triggerHalted = riskEngine.halted;
        triggerReasons.clear();
        for (const reason of riskEngine.trigger_reasons) triggerReasons.add(reason);
        triggerDaily = dailyPct; triggerWeekly = weeklyPct;
        triggerConsecutive = streak;
        lastRiskEvidence = {
          realized_daily_pnl_usd: dailyRaw, realized_weekly_pnl_usd: weeklyRaw,
          unrealized_pnl_usd: rawUPnl, risk_unrealized_pnl_usd: riskUPnl,
          threshold_reasons: thresholdReasons,
        };
      };

      const closePart = (tr, candle, rawPrice, fraction, reason, markAmbiguous = false) => {
        const qty = fraction < 1 ? tr.qty * fraction : tr.qty;
        if (!(qty > 0)) return;
        const fill = rawPrice * (1 - slip);
        const notionalIn = tr.entry * qty;
        const notionalOut = fill * qty;
        const pnl = notionalOut - notionalIn - (notionalIn + notionalOut) * feePct;
        const fullExit = tr.qty - qty <= 1e-12;
        if (!tr.id) tr.id = `trade-${candle.t}-${tradeSeq++}`;
        riskEvents.push({
          ts: candle.t, kind: reason === 'tp1' ? 'tp1' : fullExit ? 'close' : 'partial',
          position_id: tr.id, qty, pnl, risk_pnl: pnl, reason,
        });
        tr.realized_pnl = (tr.realized_pnl || 0) + pnl;
        tr.qty -= qty;
        tr.exit = fill;
        tr.exit_t = candle.t;
        tr.reason = reason;
        tr.ambiguous = tr.ambiguous || markAmbiguous;
        cash += notionalOut * (1 - feePct);
        if (fullExit) {
          tr.qty = 0;
          tr.r_multiple = tr.risk_amount > 0 ? tr.realized_pnl / tr.risk_amount : 0;
          const index = openPos.indexOf(tr);
          if (index >= 0) openPos.splice(index, 1);
          closed.push(tr);
          if (tr.ambiguous) ambiguous += 1;
        }
      };

      for (let i = 60; i < candles.length; i++) {
        const c = candles[i];
        // Same hook the Python engine has (`signals=`): a caller may hand in a
        // signal series to isolate the execution rules from the scoring ones.
        const sig = signalSeries[i];

        for (let pIdx = openPos.length - 1; pIdx >= 0; pIdx--) {
          const tr = openPos[pIdx];
          if (!tr.tp1_done) {
            const hitTp = c.h >= tr.tp1;
            const hitSl = c.l <= tr.stop;
            if (hitSl) {
              // Stop-first, and a gap through the stop cannot fill at the old
              // level. This is the same adverse rule as the Python engine.
              closePart(tr, c, Math.min(c.o, tr.stop), 1,
                hitTp ? 'sl-ambiguous' : 'sl', hitTp);
              continue;
            }
            if (hitTp) {
              closePart(tr, c, tr.tp1, 0.5, 'tp1');
              tr.tp1_done = true;
              tr.stop = tr.entry * (1 + feePct);
              if (c.l <= tr.stop) {
                // TP1 and the new stop are both inside this candle. Assuming
                // the low came first is favourable and unknowable.
                closePart(tr, c, tr.stop, 1, 'sl-tp1-ambiguous', true);
              } else if (c.h >= tr.tp2) {
                closePart(tr, c, tr.tp2, 1, 'tp2');
              }
              continue;
            }
          } else {
            const hitSl = c.l <= tr.stop;
            const hitTp2 = c.h >= tr.tp2;
            if (hitSl) {
              closePart(tr, c, Math.min(c.o, tr.stop), 1,
                hitTp2 ? 'sl-ambiguous' : 'stop-after-tp1', hitTp2);
              continue;
            }
            if (hitTp2) closePart(tr, c, tr.tp2, 1, 'tp2');
          }
        }

        // Evaluate the post-exit book before admitting this candle's entry.
        equity = cash + openPos.reduce((sum, tr) => sum + c.c * tr.qty, 0);
        refreshRisk(c.t, c.c, equity);

        // This engine evaluates one symbol per run. Repeated LONG labels must
        // not open independent positions in that same symbol.
        if (sig && sig.direction === 'LONG' && !triggerHalted && openPos.length === 0 && openPos.length < maxOpen) {
          const entry = c.c;
          const atrV = sig.risk.atr || entry * 0.015;
          const stop = entry - stopK * atrV;
          const stopDist = entry - stop;
          const tp1 = entry + tp1R * stopDist;
          const tp2 = entry + tp2R * stopDist;
          const effectiveRiskPct = riskTriggersEnabled ? riskEngine.effective_risk_pct : baseRiskPct;
          const riskAmt = (equity * effectiveRiskPct) / 100;
          const riskQty = stopDist > 0 ? riskAmt / stopDist : 0;
          const capQty = stopDist > 0 ? (equity * maxSingleAssetPct / 100) / entry : 0;
          const qty = Math.min(riskQty, capQty);
          const cost = qty * entry * (1 + slip) * (1 + feePct);
          if (qty > 0 && cost < cash) {
            cash -= cost;
            openPos.push({
              id: `trade-${c.t}-${tradeSeq++}`,
              side: 'buy', entry_t: c.t, entry: entry * (1 + slip), stop, tp1, tp2,
              qty, initial_qty: qty, risk_amount: stopDist * qty,
              realized_pnl: 0, tp1_done: false, ambiguous: false,
            });
          }
        }

        const openVal = openPos.reduce((acc, tr) => acc + c.c * tr.qty, 0);
        equity = cash + openVal;
        equityCurve.push([c.t * 1000, +equity.toFixed(2)]);
      }

      if (candles.length) {
        const lastC = candles[candles.length - 1];
        while (openPos.length) closePart(openPos[openPos.length - 1], lastC, lastC.c, 1, 'eod');
        equity = cash;
        refreshRisk(lastC.t, lastC.c, equity);
      }

      // Keep every intrawindow point for chained MDD; truncate only the final
      // display curve, after accounting for interwindow peaks and losses.
      if (equityCurve.length) equityCurve[equityCurve.length - 1][1] = +cash.toFixed(2);
      const wins = closed.filter((t) => t.realized_pnl > 0);
      const losses = closed.filter((t) => t.realized_pnl <= 0);
      const total = closed.length;
      const hitRate = total ? (wins.length / total) * 100 : 0;
      const sumWin = wins.reduce((a, b) => a + b.realized_pnl, 0);
      const sumLoss = Math.abs(losses.reduce((a, b) => a + b.realized_pnl, 0));
      const pf = total && losses.length ? Math.min(99.99, sumWin / Math.max(sumLoss, 1e-9)) : wins.length ? 99.99 : 0;
      const expR = total ? closed.reduce((a, b) => a + (b.r_multiple || 0), 0) / total : 0;

      let peak = initEq, mdd = 0;
      for (const [, v] of equityCurve) {
        if (v > peak) peak = v;
        const dd = ((peak - v) / Math.max(peak, 1)) * 100;
        if (dd > mdd) mdd = dd;
      }

      const fmtIso = (ts) => new Date(ts * 1000).toISOString();
      return {
        symbol,
        tf,
        window_start: candles.length ? fmtIso(candles[0].t) : '',
        window_end: candles.length ? fmtIso(candles[candles.length - 1].t) : '',
        trades: total,
        wins: wins.length,
        losses: losses.length,
        hit_rate: +hitRate.toFixed(1),
        profit_factor: +pf.toFixed(2),
        expectancy_r: +expR.toFixed(3),
        max_drawdown: +mdd.toFixed(1),
        gross_profit: +sumWin.toFixed(2),
        gross_loss: +sumLoss.toFixed(2),
        initial_equity: initEq,
        final_equity: equityCurve.length ? equityCurve[equityCurve.length - 1][1] : initEq,
        ambiguous_exits: ambiguous,
        risk_triggers: {
          enabled: riskTriggersEnabled,
          policy_version: RISK_POLICY_VERSION,
          halted: triggerHalted,
          reasons: Array.from(triggerReasons).sort(),
          threshold_reasons: lastRiskEvidence.threshold_reasons || [],
          latched_reasons: Array.from(triggerReasons).sort(),
          daily_pnl_pct: +triggerDaily.toFixed(6),
          weekly_pnl_pct: +triggerWeekly.toFixed(6),
          consecutive_sl: triggerConsecutive,
          unrealized_pnl_usd: +(lastRiskEvidence.unrealized_pnl_usd || 0).toFixed(6),
          risk_unrealized_pnl_usd: +(lastRiskEvidence.risk_unrealized_pnl_usd || 0).toFixed(6),
          realized_daily_pnl_usd: +(lastRiskEvidence.realized_daily_pnl_usd || 0).toFixed(6),
          realized_weekly_pnl_usd: +(lastRiskEvidence.realized_weekly_pnl_usd || 0).toFixed(6),
          daily_halt_until: riskEngine.daily_halt_until,
          weekly_halt: riskEngine.weekly_halt,
          consecutive_cooldown_until: riskEngine.consecutive_cooldown_until,
          risk_tier: riskEngine.risk_tier,
          effective_risk_pct: riskEngine.effective_risk_pct,
          resumed_at: riskEngine.resumed_at,
          limits: {
            daily_loss_pct: dailyLossLimit,
            weekly_loss_pct: weeklyLossLimit,
            consecutive_sl: consecutiveLimit,
          },
          basis: 'retained-exit-events+last-mark-unrealized-pnl',
        },
        equity_curve: equityCurve,
        sample_trades: closed.slice(-8).map((t) => ({
          entry_t: fmtIso(t.entry_t),
          exit_t: fmtIso(t.exit_t),
          entry: t.entry,
          exit: t.exit,
          reason: t.reason,
          pnl: +t.realized_pnl.toFixed(2),
          r: +(t.r_multiple || 0).toFixed(2),
          ambiguous: !!t.ambiguous,
        })),
      };
    },

    runWalkForward(candles, symbol, tf, cfg = {}) {
      // Browser-only fallback. It does NOT optimise parameters on the train
      // slice (the backend walk-forward does); it only shows how the rules
      // behave on simulated candles, so every report is stamped as such.
      let tb = +(cfg.train_bars || 200);
      let eb = +(cfg.eval_bars || 120);
      const slipBps = cfg.slippage_bps == null ? 6 : Math.max(0, +cfg.slippage_bps);
      const feePct = cfg.fee_pct == null ? PAPER_FEE_PCT : +cfg.fee_pct;
      if (!isFinite(feePct) || feePct < 0 || feePct >= 0.10) throw new Error('fee_pct must be finite and in [0, 0.10)');
      let windowMode = 'manual';
      const fits = (t, e) => e > 0 && Math.floor((candles.length - t) / e);
      if (fits(tb, eb) < 2) {
        eb = Math.max(48, Math.min(240, Math.floor(candles.length / 7)));
        tb = 3 * eb;
        if (tb + eb > candles.length) tb = Math.max(84, candles.length - eb - 1);
        windowMode = 'auto';
      }
      const windows = [];
      let start = 0;
      let idx = 0;
      while (start + tb + eb <= candles.length) {
        const evalSlice = candles.slice(start + tb - 60, start + tb + eb);
        const w = this.runWindow(evalSlice, symbol, tf, cfg);
        const params = {
          atr_stop_k: +(cfg.atr_stop_k || 2),
          tp1_r: +(cfg.tp1_r == null ? 1.2 : cfg.tp1_r),
          tp2_r: +(cfg.tp2_r == null ? 2.0 : cfg.tp2_r),
        };
        const evalStart = candles[start + tb] ? new Date(candles[start + tb].t * 1000).toISOString() : '';
        const evalEnd = candles[Math.min(start + tb + eb - 1, candles.length - 1)]
          ? new Date(candles[Math.min(start + tb + eb - 1, candles.length - 1)].t * 1000).toISOString()
          : '';
        windows.push({
          ...w,
          index: ++idx,
          train_start: null,
          train_end: null,
          eval_start: evalStart,
          eval_end: evalEnd,
          window_start: w.window_start,
          window_end: w.window_end,
          params,
          params_used: params,
          params_optimised: false,
          is: { trades: 0, expectancy_r: 0, profit_factor: 0, hit_rate: 0, max_drawdown: 0 },
          oos: {
            trades: w.trades,
            wins: w.wins,
            hit_rate: w.hit_rate,
            profit_factor: w.profit_factor,
            expectancy_r: w.expectancy_r,
            max_drawdown: w.max_drawdown,
            final_equity: w.final_equity,
          },
        });
        start += eb;
      }
      if (!windows.length) {
        const w = this.runWindow(candles, symbol, tf, cfg);
        windows.push({
          ...w,
          index: 1,
          params: {
            atr_stop_k: +(cfg.atr_stop_k || 2),
            tp1_r: +(cfg.tp1_r == null ? 1.2 : cfg.tp1_r),
            tp2_r: +(cfg.tp2_r == null ? 2.0 : cfg.tp2_r),
          },
          params_used: {
            atr_stop_k: +(cfg.atr_stop_k || 2),
            tp1_r: +(cfg.tp1_r == null ? 1.2 : cfg.tp1_r),
            tp2_r: +(cfg.tp2_r == null ? 2.0 : cfg.tp2_r),
            risk_triggers: cfg.risk_triggers !== false,
            daily_loss_halt_pct: Math.abs(+(cfg.daily_loss_halt_pct == null ? 3 : cfg.daily_loss_halt_pct)),
            weekly_loss_halt_pct: Math.abs(+(cfg.weekly_loss_halt_pct == null ? 6 : cfg.weekly_loss_halt_pct)),
            consecutive_sl_halt: Math.max(1, Math.floor(+(cfg.consecutive_sl_halt == null ? 3 : cfg.consecutive_sl_halt))),
          },
          params_optimised: false,
          is: { trades: 0, expectancy_r: 0, profit_factor: 0, hit_rate: 0, max_drawdown: 0 },
          oos: { trades: w.trades, hit_rate: w.hit_rate, profit_factor: w.profit_factor, expectancy_r: w.expectancy_r, max_drawdown: w.max_drawdown },
        });
      }

      const totalTrades = windows.reduce((a, w) => a + w.trades, 0);
      const totalWins = windows.reduce((a, w) => a + w.wins, 0);
      const grossP = windows.reduce((a, w) => a + (w.gross_profit || 0), 0);
      const grossL = windows.reduce((a, w) => a + (w.gross_loss || 0), 0);
      const pooledPf = grossL > 0 ? Math.min(99.99, grossP / grossL) : (grossP > 0 ? 99.99 : 0);
      const denom = Math.max(1, totalTrades);
      const expR = windows.reduce((a, w) => a + w.expectancy_r * w.trades, 0) / denom;
      let mdd = 0;
      const ambiguousTotal = windows.reduce((a, w) => a + (w.ambiguous_exits || 0), 0);
      const ambiguousShare = totalTrades ? +((ambiguousTotal / totalTrades) * 100).toFixed(1) : 0;
      const profitable = windows.filter((w) => (w.final_equity || 0) > (w.initial_equity || 0)).length;
      const consistency = windows.length ? (profitable / windows.length) * 100 : 0;

      // chain the per-window curves so the chart shows one OOS line
      const initialEquity = +(cfg.equity || cfg.initial_equity || 50000);
      let eq = initialEquity, peak = initialEquity;
      const curve = [];
      for (const w of windows) {
        const wStart = w.initial_equity || initialEquity;
        const scale = eq / Math.max(wStart, 1e-9);
        for (const [ts, v] of (w.equity_curve || [])) {
          const value = +(+v * scale).toFixed(2);
          curve.push([ts, value]);
          peak = Math.max(peak, value);
          if (peak > 0) mdd = Math.max(mdd, (peak - value) / peak * 100);
        }
        const wEnd = w.final_equity == null ? wStart : w.final_equity;
        eq = eq * (wEnd / Math.max(wStart, 1e-9));
      }

      const checks = {
        windows_ge_3: { value: windows.length, pass: windows.length >= 3, required: 3 },
        oos_trades_ge_min: { value: totalTrades, pass: totalTrades >= 30, required: 30 },
        profit_factor_ge_1_3: { value: +pooledPf.toFixed(2), pass: pooledPf >= 1.3, required: 1.3 },
        max_drawdown_lt_15: { value: +mdd.toFixed(1), pass: mdd < 15, required: 15 },
        expectancy_r_positive: { value: +expR.toFixed(3), pass: expR > 0, required: 0 },
        profitable_windows_ge_50: { value: +consistency.toFixed(1), pass: consistency >= 50, required: 50 },
        ambiguous_share_le_10: { value: ambiguousShare, pass: ambiguousShare <= 10, required: '<= 10 %' },
        costs_modeled: {
          value: slipBps, fee_pct: feePct,
          pass: slipBps > 0 && feePct > 0,
          required: '> 0 bps slippage and > 0 fee',
        },
      };
      const dataShort = windows.length < 3 || totalTrades < 30;
      const wouldBe = dataShort ? 'INSUFFICIENT_DATA' : (Object.values(checks).every((c) => c.pass) ? 'PASS' : 'FAIL');
      const hash = hashSeed(JSON.stringify({
        symbol, tf, cfg, risk_policy_version: RISK_POLICY_VERSION,
      })).toString(16).slice(0, 8);

      return {
        config_hash: hash,
        generated_at: new Date().toISOString(),
        engine: 'browser-experimental',
        symbol,
        tf,
        mode: 'wf',
        source: 'synthetic',
        bars: candles.length,
        window_mode: windowMode,
        train_bars: tb,
        eval_bars: eb,
        param_grid_size: 1,
        initial_equity: initialEquity,
        slippage_bps: slipBps,
        costs: {
          slippage_bps: slipBps,
          fee_pct: feePct,
          fee_source: cfg.fee_pct == null ? 'default-assumption-unverified-account-tier' : 'caller-configured-scenario',
          account_tier_verified: false,
          maker_taker_split: false,
          modeled: slipBps > 0 && feePct > 0,
        },
        // Same disclosure as the server: this engine replays the TA rules only,
        // while the live decision also weights liquidity/fundamentals and can be
        // capped by vetoes. Saying nothing would make the report look complete.
        decision_basis: {
          components: ['ta'], weights: { ta: 1 }, vetoes: false,
          live_composite: 'ta+fa+liq', live_weights: { ta: 0.55, fa: 0.25, liq: 0.2 },
          matches_live: false,
        },
        aggregate: {
          trades: totalTrades,
          total_wins: totalWins,
          hit_rate: totalTrades ? +((totalWins / totalTrades) * 100).toFixed(1) : 0,
          profit_factor: +pooledPf.toFixed(2),
          expectancy_r: +expR.toFixed(3),
          max_drawdown: +mdd.toFixed(1),
          windows: windows.length,
          profitable_windows: profitable,
          initial_equity: initialEquity,
          final_equity: +eq.toFixed(2),
          ambiguous_exits: ambiguousTotal,
          ambiguous_share: ambiguousShare,
          equity_curve: curve.slice(-400),
        },
        aggregate_is: { trades: 0, expectancy_r: 0, profit_factor: 0 },
        degradation: { is_expectancy_r: 0, oos_expectancy_r: +expR.toFixed(3), retention: null },
        param_stability: { distinct_param_sets: 1, most_common_share: 100 },
        gate: {
          state: 'SYNTHETIC_DATA',
          would_be: wouldBe,
          data_source: 'synthetic',
          checks,
          failed: Object.keys(checks).filter((k) => !checks[k].pass),
          message: ((typeof LANG !== 'undefined' && LANG === 'fa')
            ? 'شمع‌ها از موتور مرورگر (شبیه‌سازی) آمده‌اند؛ دروازه ارتقا روی داده مصنوعی مجوز نمی‌دهد.'
            : 'Candles come from the browser engine (simulated); the gate never certifies simulated data.')
            + ' ' + ((typeof LANG !== 'undefined' && LANG === 'fa')
              ? 'این گزارش فقط جزء تکنیکال را می‌سنجد؛ تصمیم زنده وزن نقدینگی/فاندامنتال و وتو هم دارد.'
              : 'This report measures the technical component only; the live decision also weights liquidity/fundamentals and can be vetoed.'),
          bars_needed: tb + 3 * eb,
        },
        details: windows.slice(-12),
      };
    },

    gridSearch(candles, symbol, tf, customGrid) {
      const t0 = performance.now();
      const grid = customGrid || { risk_pct: [0.5, 1.0, 1.5], atr_stop_k: [1.5, 2.0, 2.5] };
      const xax = grid.risk_pct || [0.5, 1.0, 1.5];
      const yax = grid.atr_stop_k || [1.5, 2.0, 2.5];
      const paths = [];
      let best = null;

      for (const r of xax) {
        for (const k of yax) {
          const params = { risk_pct: r, atr_stop_k: k };
          const wf = this.runWalkForward(candles, symbol, tf, params);
          const a = wf.aggregate;
          const score = a.profit_factor * 0.5 + a.expectancy_r + (a.hit_rate / 100) * 0.2 - (a.max_drawdown / 100) * 0.5;
          const item = { params, aggregate: a, _score: score };
          paths.push(item);
          if (!best || score > best._score) best = item;
        }
      }

      const values = xax.map((x) =>
        yax.map((y) => {
          const found = paths.find((p) => p.params.risk_pct === x && p.params.atr_stop_k === y);
          return Object.assign({ risk_pct: x, atr_stop_k: y }, found ? found.aggregate : {});
        })
      );

      return {
        ok: true,
        symbol,
        tf,
        combo_count: xax.length * yax.length,
        elapsed_s: +((performance.now() - t0) / 1000).toFixed(2),
        best: {
          params: best ? best.params : {},
          aggregate: best ? best.aggregate : {},
          score: best ? +best._score.toFixed(3) : 0,
        },
        heatmap: { x: xax, y: yax, values },
      };
    },
  };

  /* ----------------------------------------------------------
   * 6. API client (browser-safe, with full mobile fallback)
   * --------------------------------------------------------- */
  class NobitexApi {
    constructor(options) {
      this.opts = Object.assign({}, cfg, options || {});
      this.bucket = new NBX.TokenBucket(this.opts.ratePerMinute);
      this.connected = false;
      this.standaloneMobile = isFileOrMobileLocal;
      this.circuitOpenUntil = 0;
      this.stats = { total: 0, ok: 0, fail: 0, lastLatencyMs: 18 };
      this._healthListeners = [];
    }

    _url(path) {
      if (/^https?:\/\//i.test(path) || path.startsWith('/api/') || path === '/api') {
        return path;
      }
      return this.opts.baseUrl + path;
    }

    onHealth(fn) {
      this._healthListeners.push(fn);
      return () => (this._healthListeners = this._healthListeners.filter((x) => x !== fn));
    }
    _emitHealth(h) {
      this.connected = h.ok;
      this._healthListeners.forEach((fn) => {
        try { fn(h); } catch (e) {}
      });
    }

    async _fetch(path) {
      const url = this._url(path);
      const isBackendUrl = url.startsWith('/api/') || url === '/api' || (cfg.pythonApi && url.startsWith(cfg.pythonApi));
      if (!isBackendUrl && Date.now() < this.circuitOpenUntil) {
        throw new NBXError('NETWORK', 'circuit-open');
      }
      const proxy = !isBackendUrl && this.opts.apiProxy ? this.opts.apiProxy : '';
      const finalUrl = proxy ? proxy + encodeURIComponent(url) : url;
      const t0 = performance.now();
      const controller = new AbortController();
      const to = setTimeout(() => controller.abort(), this.opts.timeoutMs);
      try {
        const res = await fetch(finalUrl, { signal: controller.signal, mode: 'cors' });
        clearTimeout(to);
        const latency = performance.now() - t0;
        this.stats.total++;
        this.stats.lastLatencyMs = latency;
        if (!res.ok) {
          this.stats.fail++;
          if (res.status === 429) throw new NBXError('RATE', 'rate limited', { status: res.status });
          throw new NBXError('HTTP', 'bad status ' + res.status, { status: res.status });
        }
        const data = await res.json();
        this.stats.ok++;
        this._emitHealth({ ok: true, latency });
        return data;
      } catch (e) {
        clearTimeout(to);
        this.stats.fail++;
        if (!isBackendUrl) {
          this.circuitOpenUntil = Date.now() + 120000;
        }
        this._emitHealth({ ok: false, error: e });
        if (e instanceof NBXError) throw e;
        throw new NBXError('NETWORK', e.message || 'fetch failed', { error: e });
      }
    }

    async get(path, attempts) {
      const tries = attempts !== undefined ? attempts : this.opts.maxRetries;
      let lastErr;
      for (let i = 0; i < tries; i++) {
        try {
          if (!this.bucket.allow()) await sleep(80);
          return await this._fetch(path);
        } catch (e) {
          lastErr = e;
          if (e.code === 'RATE') await sleep(800 * (i + 1));
          else break;
        }
      }
      throw lastErr;
    }

    async healthCheck() {
      if (this.standaloneMobile) {
        return { ok: false, mobileStandalone: true, latency: 12 };
      }
      try {
        const r = await this.get('/v3/orderbook/BTCIRT', 1);
        return { ok: !!(r && r.status === 'ok'), latency: this.stats.lastLatencyMs };
      } catch (e) {
        return { ok: false, error: e.code };
      }
    }

    async checkBackend() {
      if (!cfg.preferPython) return null;
      try {
        const r = await this.get(cfg.pythonApi + '/health', 1);
        return r && r.backend ? r : null;
      } catch (e) {
        return null;
      }
    }

    async getBackendSignals(tf, refresh = false) {
      // 2.5.2 — `refresh=true` is the queue's «rescan» button; the server
      // bounds how often it may actually trigger a rescan.
      const r = await this.get(cfg.pythonApi + '/signals?tf=' + encodeURIComponent(tf) + (refresh ? '&refresh=true' : ''), 1);
      if (r && r.scored) return r;
      throw new NBXError('DATA', 'bad backend signals');
    }

    async getBackendUniverse() {
      const r = await this.get(cfg.pythonApi + '/universe', 1);
      if (r && Array.isArray(r.symbols)) return r;
      throw new NBXError('DATA', 'bad backend universe');
    }

    async getBackendCandles(symbol, tf) {
      let why = 'backend unreachable';
      try {
        const r = await this.get(cfg.pythonApi + '/candles/' + encodeURIComponent(symbol) + '?tf=' + encodeURIComponent(tf), 1);
        if (r && Array.isArray(r.rows) && r.rows.length) return r;
        if (r && r.unavailable) why = r.message || why;
      } catch (e) {
        why = (e && e.message) || why;
      }
      /* No synthetic series here on purpose. Returning [] makes every caller
       * show the "exchange unreachable" state instead of a plausible chart. */
      return { ok: false, unavailable: true, symbol: normSymbol(symbol), tf: tf || '15m',
               count: 0, rows: [], error: 'upstream_unavailable',
               message: NBX.UPSTREAM_MSG[DOC_LANG()], detail: String(why).slice(0, 200) };
    }

    async getBackendFA(symbol) {
      const sym=normSymbol(symbol);
      const failure=(error,extra)=>Object.assign({ok:false,unavailable:true,symbol:sym,score:null,error},extra||{});
      if(this.standaloneMobile) return failure('fa-backend-required');
      try{
        const r=await this.get(cfg.pythonApi+'/fa/'+encodeURIComponent(sym),1);
        if(r && r.ok!==false && !r.unavailable && r.symbol===sym && typeof r.score==='number' && Number.isFinite(r.score) && r.score>=0 && r.score<=100) return r;
        return failure('invalid-fa-response');
      }catch(e){
        const status=e && e.meta && e.meta.status;
        return status===401 || status===403 ? failure('auth-required',{auth_error:true}) : failure('fa-request-failed');
      }
    }

    async getBackendRiskState() {
      if (!this.standaloneMobile) {
        try {
          const r = await this.get(cfg.pythonApi + '/risk/state', 1);
          if (r && r.ok !== false && !r.unavailable && r.equity != null && typeof r.equity !== 'boolean' && String(r.equity).trim() !== '' && Number.isFinite(Number(r.equity)) && r.openHeat != null && typeof r.openHeat !== 'boolean' && Number.isFinite(Number(r.openHeat))) return Object.assign({}, r, { source: 'server', received_at: Date.now() });
        } catch (e) {}
      }
      // A failed server read is not permission to substitute a browser account.
      if (!this.standaloneMobile) return null;
      NBX.Paper.refreshRiskTriggers();
      return {
        source: 'browser-local', received_at: Date.now(),
        equity: NBX.Paper.equity,
        openHeat: NBX.Paper.openHeat,
        dailyPnl: NBX.Paper.dailyPnl,
        halted: !!(NBX.Paper.halted || NBX.Paper.risk.halted),
        weeklyHalt: NBX.Paper.risk.weekly_halt,
        triggerReasons: NBX.Paper.risk.trigger_reasons.slice(),
        riskTier: NBX.Paper.risk.risk_tier,
        effectiveRiskPct: NBX.Paper.risk.effective_risk_pct,
        riskPolicyVersion: RISK_POLICY_VERSION,
        resumeBaselineAt: NBX.Paper.resumeBaselineAt,
        resumeBaselineMigrated: NBX.Paper.resumeBaselineMigrated,
        caps: { riskPct: NBX.Paper.risk.effective_risk_pct, maxConcurrent: 5, maxSingleAssetPct: 25, maxHeatPct: 6, minCashPct: 10 },
      };
    }

    async postWhatIf(body) {
      // The server owns the risk rules; the ticket must ask it rather than
      // repeat the caps in JavaScript (they drifted once already: 0.75 / 25
      // were hard-coded in the page).
      if (this.standaloneMobile) return null;
      const res = await fetch(cfg.pythonApi + '/risk/whatif', {
        method: 'POST',
        headers: this._authHeaders(),
        body: JSON.stringify(body || {}),
      });
      const r = await res.json();
      if (!res.ok) throw new NBXError('DATA', (r && r.detail) || 'whatif failed');
      return r;
    }

    async postAllocate(body) {
      // A3: splitting the heat budget is the server's arithmetic — correlations
      // come from the candle cache, and the caps live in risk_engine.
      if (this.standaloneMobile) return null;
      const res = await fetch(cfg.pythonApi + '/portfolio/allocate', {
        method: 'POST',
        headers: this._authHeaders(),
        body: JSON.stringify(body || {}),
      });
      const r = await res.json();
      if (!res.ok) throw new NBXError('DATA', (r && r.detail) || 'allocate failed');
      return r;
    }

    async getMarketOverview(tf) {
      // A6: breadth/dispersion are computed server-side — the page only prints
      // them. Turnover has to be converted to USD before any of it means
      // anything, and that conversion lives next to the exchange client.
      if (this.standaloneMobile) return null;
      const wanted = ['15m', '1h', '4h', 'D'].includes(tf) ? tf : '15m';
      const res = await fetch(cfg.pythonApi + '/market/overview?tf=' + encodeURIComponent(wanted),
                             { headers: this._authHeaders(), cache: 'no-store' });
      const r = await res.json().catch(() => null);
      if (!res.ok) throw new NBXError('DATA', (r && (r.detail || r.message || r.error)) || ('HTTP ' + res.status));
      if (!r || typeof r !== 'object') throw new NBXError('DATA', 'market overview malformed');
      return r;
    }

    async postBenchmark(body) {
      // A7: beta/alpha are computed server-side from the candle cache; the
      // page must not re-derive them from its own price samples.
      if (this.standaloneMobile) return null;
      const res = await fetch(cfg.pythonApi + '/benchmark/relative', {
        method: 'POST',
        headers: this._authHeaders(),
        body: JSON.stringify(body || {}),
      });
      const r = await res.json();
      if (!res.ok) throw new NBXError('DATA', (r && r.detail) || 'benchmark failed');
      return r;
    }

    async getBackendRiskPlan(symbol, side, tf = '15m', approval = false) {
      if (!this.standaloneMobile) {
        try {
          const r = await this.get(cfg.pythonApi + '/risk/plan?symbol=' + encodeURIComponent(symbol) + '&side=' + encodeURIComponent(side || 'buy') + '&tf=' + encodeURIComponent(tf) + (approval ? '&approval=true' : ''), 1);
          if (r && (r.action || r.error || r.ok === false)) return r;
        } catch (e) {
          const status = e && e.meta && e.meta.status;
          return { ok: false, blocked: true, unavailable: true,
                   error: status === 401 || status === 403 ? 'auth-required' : 'plan-request-failed' };
        }
      }
      const sym = normSymbol(symbol);
      const engine = NBX.core && NBX.core.engine;
      const rows = engine && (engine.candles[sym + ':' + tf] || engine.candles[sym]);
      const entry = rows && rows.length ? +rows[rows.length - 1].c : 0;
      if (!entry) {
        return { ok: false, unavailable: true, symbol: sym, side: side || 'buy',
                 error: 'upstream_unavailable', message: NBX.UPSTREAM_MSG[DOC_LANG()],
                 warnings: [], blocked: true };
      }
      // No local plan. This used to answer with `size_quote: 18500`, a 3.6%
      // stop and `blocked: false` — numbers that came from nowhere and that the
      // broker's ten gates had never seen. A ticket built on them promised an
      // order the backend would refuse. If the backend cannot size the trade,
      // the ticket must say so.
      return { ok: false, unavailable: true, symbol: sym, side: side || 'buy',
               error: 'risk_plan_unavailable',
               message: NBX.UPSTREAM_MSG[DOC_LANG()],
               warnings: [], blocked: true };
    }

    _authHeaders() {
      const h = { 'Content-Type': 'application/json' };
      if (cfg.apiToken) h['X-API-Token'] = cfg.apiToken;
      const csrf = readCookie('nbx_csrf');
      if (csrf) h['X-CSRF-Token'] = csrf;
      return h;
    }

    async getSignalEvidence(params) {
      if (this.standaloneMobile) throw new NBXError('DATA', 'Signal evidence requires the backend');
      const res = await fetch(cfg.pythonApi + '/v1/signal-intelligence/evidence?' + String(params), {
        headers: this._authHeaders(), cache: 'no-store',
      });
      if (!res.ok) throw new NBXError('HTTP', 'HTTP ' + res.status);
      return res.json();
    }

    async postPaperOrder(payload) {
      if (this.standaloneMobile) return NBX.Paper.placeOrder(payload || {});
      const unknown = { ok: false, outcome_unknown: true, error: 'paper_order_outcome_unknown',
        message: DOC_LANG() === 'fa'
          ? 'نتیجهٔ ارسال نامشخص است؛ ممکن است درخواست به سرور رسیده باشد. خودکار تکرار نکنید؛ سفارش‌ها را بررسی کنید.'
          : 'Submission outcome unknown; the request may have reached the server. Do not automatically retry; inspect Orders.' };
      try {
        const res = await fetch(cfg.pythonApi + '/paper/order', {
          method: 'POST', headers: this._authHeaders(), body: JSON.stringify(payload),
        });
        let body = null;
        try { body = await res.json(); } catch (_) {}
        if (res.status === 401 || res.status === 403) return {
          ok: false, auth_error: true, error: (body && body.detail) || 'withheld by server policy (auth)',
        };
        if (res.ok && body && body.ok === true && body.position && body.position.id) return body;
        if (res.ok && body && body.ok === false) return body;
        return unknown;
      } catch (_) { return unknown; }
    }

    async _postPaperControl(arm, options={}) {
      const unknown={ok:false,halted:null,outcome_unknown:true,error:'paper-control-outcome-unknown'};
      if(this.standaloneMobile){
        try{
          const method=arm?'halt':'resume';
          if(!NBX.Paper || typeof NBX.Paper[method]!=='function') return {ok:false,halted:null,error:'local-control-unavailable'};
          // Local resume uses the same reviewed-resume policy as the server;
          // callers can supply a note explicitly, while a manual local halt
          // still resumes with the existing no-note behavior.
          if (arm) NBX.Paper.halt();
          else NBX.Paper.resume(options.review_note || '', {
            restore_risk_tier: options.restore_risk_tier === true,
          });
          return (NBX.Paper.halted || NBX.Paper.risk.halted)===arm
            ? {ok:true,halted:arm,standalone:true} : unknown;
        }catch(error){
          if(!arm && error && error.message==='review-note-required') {
            return {ok:false,halted:null,error:'review-note-required'};
          }
          return unknown;
        }
      }
      try{
        const res=await fetch(cfg.pythonApi+(arm?'/paper/halt':'/paper/resume'),{
          method:'POST',headers:this._authHeaders(),body:JSON.stringify(options||{}),
        });
        if(res.status===401 || res.status===403) return {ok:false,halted:null,auth_error:true,error:'auth-required'};
        let r;try{r=await res.json();}catch(_){return unknown;}
        if(!res.ok){
          // A named 400 policy refusal is actionable; upstream 5xx and malformed
          // responses remain unknown, never a manufactured final state.
          if(res.status===400 && r && (r.error||r.detail)) return {ok:false,halted:null,error:(r.error||r.detail),status:res.status};
          return unknown;
        }
        if(r && r.ok===false && !r.outcome_unknown && !r.network_error) return {ok:false,halted:null,error:(r.error||'server-declined')};
        if(!r || r.error || r.outcome_unknown || r.network_error || r.halted!==arm) return unknown;
        return Object.assign({},r,{ok:true});
      }catch(_){return unknown;}
    }
    async postResume(options={}){return this._postPaperControl(false,options||{});}
    async postHalt(flat){
      if(flat) return {ok:false,halted:null,error:'flatten-unsupported'};
      return this._postPaperControl(true);
    }

    /* The order log. `null` means "the server did not answer" — distinct from
       `[]`, which means "it answered and the desk has placed nothing". The
       Orders page needs that distinction to avoid blaming the exchange for an
       empty table (ADR-0014). */
    async getPaperOrders(limit) {
      if (this.standaloneMobile) {
        return { ok: true, rows: NBX.Paper.orderRows(), counts: null, offline: true };
      }
      try {
        const r = await this.get(cfg.pythonApi + '/paper/orders?limit=' + (limit || 100), 1);
        if (r && Array.isArray(r.rows) && r.rows.every(o => o && typeof o.symbol === 'string' && typeof o.state === 'string')) return r;
        return null;
      } catch (e) {
        return null;
      }
    }

    async getPaperPositions() {
      if (!this.standaloneMobile) {
        try {
          const r = await this.get(cfg.pythonApi + '/paper/positions', 1);
          if (r && Array.isArray(r.positions) && r.positions.every(p => p && typeof p.symbol === 'string' && p.symbol.length > 0 && Number.isFinite(Number(p.entry_price)) && Number(p.entry_price) > 0 && ['OPEN','PARTIAL','CLOSED'].includes(p.state))) return Object.assign({}, r, { source: 'server', received_at: Date.now() });
        } catch (e) {}
        return { unavailable: true, source: 'server', positions: null, metrics: null };
      }
      return { source: 'browser-local', received_at: Date.now(), positions: NBX.Paper.positions, metrics: NBX.Paper.getMetrics() };
    }

    /* Depth is only meaningful from the exchange: a locally synthesised book
       would look exactly like a traded one. On failure this returns null and the
       panel says why, rather than returning an empty object that reads as data. */
    async getBackendOrderbook(symbol) {
      if (this.standaloneMobile) return null;
      try {
        const r = await this.get(cfg.pythonApi + '/orderbook/' + encodeURIComponent(symbol), 1);
        if (r && r.ok && (r.bids || r.asks)) return r;
        return null;
      } catch (e) {
        return null;
      }
    }

    async getPaperMetrics() {
      if (!this.standaloneMobile) {
        try {
          const r = await this.get(cfg.pythonApi + '/paper/metrics', 1);
          if (r && r.metrics && r.metrics.equity != null && typeof r.metrics.equity !== 'boolean' && String(r.metrics.equity).trim() !== '' && Number.isFinite(Number(r.metrics.equity))) return Object.assign({}, r, { source: 'server', received_at: Date.now() });
        } catch (e) {}
        return { unavailable: true, source: 'server', metrics: null, curve: [] };
      }
      return { source: 'browser-local', received_at: Date.now(), metrics: NBX.Paper.getMetrics(), curve: [] };
    }

    async getWsStatus() {
      if (!this.standaloneMobile) {
        try {
          const r = await this.get(cfg.pythonApi + '/ws/status', 1);
          if (r && r.books) return r;
        } catch (e) {}
      }
      return { enabled: false, subscriptions: [], books: {}, standalone: true };
    }

    async getExecMode() {
      // Who pulls the trigger is server state, not a local variable: the
      // executor reads the same object this returns.
      if (this.standaloneMobile) return null;
      const r = await this.get(cfg.pythonApi + '/exec/mode', 1);
      return r || null;
    }

    async postExecMode(body) {
      // Changing it has consequences the executor acts on, so it is a POST and
      // the server answers with the state that is now in force — the page
      // renders that answer instead of assuming the change landed.
      if (this.standaloneMobile) return { ok: false, standalone: true, error: 'no-server' };
      const res = await fetch(cfg.pythonApi + '/exec/mode', {
        method: 'POST',
        headers: this._authHeaders(),
        body: JSON.stringify(body || {}),
      });
      const r = await res.json();
      if (!res.ok) throw new NBXError('DATA', (r && r.detail) || 'exec mode failed');
      return r;
    }

    async getAutoApprove() {
      // Who presses the Approve button is server state, not a local variable:
      // the auto-approval loop reads the same object this returns.
      if (this.standaloneMobile) return null;
      const r = await this.get(cfg.pythonApi + '/auto/approve', 1);
      return r || null;
    }

    async postAutoApprove(body) {
      // A control with consequences, so it is a POST; the server answers with
      // the state that is now in force — the page renders that answer.
      if (this.standaloneMobile) return { ok: false, standalone: true, error: 'no-server' };
      const res = await fetch(cfg.pythonApi + '/auto/approve', {
        method: 'POST',
        headers: this._authHeaders(),
        body: JSON.stringify(body || {}),
      });
      const r = await res.json();
      if (!res.ok) throw new NBXError('DATA', (r && r.detail) || 'auto approve failed');
      return r;
    }

    async getJournalSummary(opts) {
      const o = opts || {}, qs = new URLSearchParams();
      qs.set('days', String(o.days || 90)); qs.set('limit', String(o.limit || 60));
      for (const k of ['tf', 'source', 'origin', 'window']) if (o[k]) qs.set(k, o[k]);
      if (this.standaloneMobile) return { ok: false, standalone: true, error: 'requires-server' };
      try {
        const r = await this.get(cfg.pythonApi + '/journal/summary?' + qs.toString(), 1);
        if (r && !r.error && r.ok !== false && r.kpi &&
            ['sig', 'res', 'void'].every(k => Number.isInteger(r.kpi[k]) && r.kpi[k] >= 0) &&
            r.kpi.res <= r.kpi.sig &&
            ['horizons', 'families', 'calibration', 'signals'].every(k => Array.isArray(r[k]))) return r;
      } catch (e) {}
      return { ok: false, unavailable: true, error: 'unavailable' };
    }

    async getJournalStage(opts) {
      // Older servers evaluate and write on this GET. Never probe them blindly.
      if (!opts || opts.readOnlyContract !== true) return { ok: false, error: 'readonly-contract-required' };
      if (this.standaloneMobile) return { ok: false, standalone: true };
      try {
        const r = await this.get(cfg.pythonApi + '/journal/stage', 1);
        if (r && r.ok === true && r.read_only === true && r.evaluated === false &&
            (r.stage === null || ['train', 'run', 'watch', 'retire'].includes(r.stage))) return r;
      } catch (e) {}
      return { ok: false, unavailable: true };
    }

    async getJournalSignal(id) {
      if (this.standaloneMobile) return { error: 'detail needs the python backend' };
      try {
        const r = await this.get(cfg.pythonApi + '/journal/signal/' + encodeURIComponent(id), 1);
        if (r && r.signal) return r;
        return { error: (r && r.detail) || 'not found' };
      } catch (e) {
        return { error: String((e && e.message) || e) };
      }
    }

    async getJournalExport(opts) {
      const o = opts || {};
      const qs = new URLSearchParams();
      qs.set('format', o.format || 'csv');
      if (o.days) qs.set('days', String(o.days));
      if (o.origin) qs.set('origin', o.origin);
      if (o.tf) qs.set('tf', o.tf);
      const res = await fetch(cfg.pythonApi + '/journal/export?' + qs.toString(),
                             { headers: this._authHeaders() });
      if (!res.ok) throw new Error('export failed: HTTP ' + res.status);
      const text = await res.text();
      const rows = res.headers.get('X-Rows');
      return { text, rows: rows === null ? null : Number(rows),
               filename: (res.headers.get('Content-Disposition') || '')
                 .split('filename="')[1]?.replace('"', '') || ('nobi-journal.' + (o.format || 'csv')) };
    }

    async getSettings() {
      if (this.standaloneMobile) return { read_only: true, standalone: true };
      try {
        const r = await this.get(cfg.pythonApi + '/settings', 1);
        if (r && typeof r.read_only === 'boolean') return r;
      } catch (e) {}
      return { error: 'unavailable' };
    }

    async testTelegram() {
      // Asks the server "is the configured bot token real?". The token itself
      // is never sent to — or readable from — the browser.
      if (this.standaloneMobile) return { standalone: true, has_token: false };
      try {
        const res = await fetch(cfg.pythonApi + '/settings/telegram/test', {
          method: 'POST', headers: this._authHeaders(),
        });
        return await res.json();
      } catch (e) {
        return { error: 'unreachable', detail: String(e && e.message || e).slice(0, 80) };
      }
    }

    async getErrors(opts) {
      const o = opts || {}, qs = new URLSearchParams();
      if (this.standaloneMobile) return { ok: false, standalone: true, error: 'requires-server' };
      qs.set('limit', String(o.limit || 200));
      for (const key of ['level', 'source', 'hours', 'q']) if (o[key]) qs.set(key, String(o[key]));
      try {
        const r = await this.get(cfg.pythonApi + '/errors?' + qs.toString(), 1);
        if (r && !r.error && r.ok !== false && Array.isArray(r.errors) &&
            r.errors.every(x => x && typeof x === 'object' && !Array.isArray(x)) &&
            r.counts && ['total', 'error', 'critical', 'last_24h'].every(k => Number.isInteger(r.counts[k]) && r.counts[k] >= 0) && r.counts.error+r.counts.critical<=r.counts.total && r.counts.last_24h<=r.counts.total) return r;
      } catch (e) {}
      return { ok: false, unavailable: true, error: 'unavailable' };
    }

    async postError(payload) {
      /* Fire-and-forget: a failed error report must never raise, or reporting
         one bug would create another. */
      if (this.standaloneMobile) return { ok: false, standalone: true };
      try {
        const res = await fetch(cfg.pythonApi + '/errors', {
          method: 'POST', headers: this._authHeaders(), body: JSON.stringify(payload),
        });
        return await res.json();
      } catch (e) { return { ok: false }; }
    }

    async clearErrors() {
      if (this.standaloneMobile) return { ok: false, standalone: true };
      try {
        const res = await fetch(cfg.pythonApi + '/errors/clear', {
          method: 'POST', headers: this._authHeaders(),
        });
        const r = await res.json();
        return res.ok ? r : { ok: false, error: 'HTTP ' + res.status };
      } catch (e) { return { ok: false, error: 'unavailable' }; }
    }

    async selfTestErrors() {
      if (this.standaloneMobile) return { ok: false, standalone: true };
      try {
        const res = await fetch(cfg.pythonApi + '/errors/selftest', {
          method: 'POST', headers: this._authHeaders(),
        });
        const r = await res.json();
        return res.ok ? r : { ok: false, error: 'HTTP ' + res.status };
      } catch (e) { return { ok: false, error: 'unavailable' }; }
    }

    async getDiagnostics() {
      // What can be checked. No results — a catalogue is not a result set.
      if (this.standaloneMobile) return { checks: [], devsuite: { available: false, reason: 'offline' } };
      try {
        const r = await this.get(cfg.pythonApi + '/diagnostics', 1);
        return r && !r.error && Array.isArray(r.checks) ? r : { error: 'unavailable', checks: [], devsuite: { available: false } };
      } catch (e) {
        return { checks: [], devsuite: { available: false }, error: 'unavailable' };
      }
    }

    async runDiagnostics(opts) {
      // The exchange checks are the slow ones, so the caller decides whether
      // to include them rather than the default being a 3x20s wait.
      const body = { kinds: (opts && opts.kinds) || null, only: (opts && opts.only) || null };
      if (this.standaloneMobile) return { standalone: true, overall: 'skip', results: [] };
      try {
        const res = await fetch(cfg.pythonApi + '/diagnostics/run', {
          method: 'POST', headers: this._authHeaders(), body: JSON.stringify(body),
        });
        const data = await res.json();
        if (!res.ok) return { error: (data && data.detail) || ('HTTP ' + res.status), results: [] };
        return data;
      } catch (e) {
        return { error: 'unreachable', detail: String(e && e.message || e).slice(0, 120), results: [] };
      }
    }

    async getDevSuite() {
      if (this.standaloneMobile) return { available: false, reason: 'offline', gates: [], last: null };
      try {
        return await this.get(cfg.pythonApi + '/devsuite', 1);
      } catch (e) {
        return { available: false, reason: 'unreachable', gates: [], last: null };
      }
    }

    async runDevSuite(gates) {
      if (this.standaloneMobile) return { error: 'offline' };
      try {
        const res = await fetch(cfg.pythonApi + '/devsuite/run', {
          method: 'POST', headers: this._authHeaders(),
          body: JSON.stringify({ gates: gates || null }),
        });
        const data = await res.json();
        if (!res.ok) return { error: (data && data.detail && data.detail.message) || ('HTTP ' + res.status),
                            busy: res.status === 409 };
        return data;
      } catch (e) {
        return { error: 'unreachable', detail: String(e && e.message || e).slice(0, 120) };
      }
    }

    async getDevSuiteRun(runId) {
      try {
        return await this.get(cfg.pythonApi + '/devsuite/' + encodeURIComponent(runId), 1);
      } catch (e) {
        return { error: 'unreachable' };
      }
    }

    async getOperations() {
      if (this.standaloneMobile) return { error: 'offline', archives: [] };
      try { return await this.get(cfg.pythonApi + '/operations', 1); }
      catch (e) { return { error: 'unreachable', archives: [] }; }
    }

    async runOperation(action, body) {
      if (this.standaloneMobile) return { error: 'offline' };
      try {
        const res = await fetch(cfg.pythonApi + '/operations/' + encodeURIComponent(action), {
          method: 'POST', headers: this._authHeaders(), body: JSON.stringify(body || {}),
        });
        const data = await res.json();
        if (!res.ok) return { error: (data && data.detail) || ('HTTP ' + res.status) };
        return data;
      } catch (e) { return { error: 'unreachable' }; }
    }

    async getAudit(opts) {
      const o = opts || {};
      if (this.standaloneMobile) return { ok: false, standalone: true, unavailable: true, events: null, counts: null };
      try {
        const qs = new URLSearchParams({ limit: String(o.limit || 25) });
        if (o.days) qs.set('days', String(o.days));
        if (o.scope) qs.set('scope', String(o.scope));
        if (o.action) qs.set('action', String(o.action));
        const res = await fetch(cfg.pythonApi + '/audit?' + qs.toString(), {
          headers: this._authHeaders(), cache: 'no-store',
        });
        let r = null;
        try { r = await res.json(); } catch (_) {}
        if (res.status === 401 || res.status === 403) {
          return { ok: false, auth_error: true, unavailable: true, events: null, counts: null, error: (r && r.detail) || 'auth-required' };
        }
        if (res.ok && r && r.ok !== false && !r.unavailable && Array.isArray(r.events)) {
          return Object.assign({ ok: true }, r);
        }
        return { ok: false, unavailable: true, events: null, counts: null, error: (r && (r.error || r.detail)) || ('HTTP ' + res.status) };
      } catch (e) {}
      return { ok: false, unavailable: true, events: null, counts: null, error: 'unavailable' };
    }

    async getNotifyStatus() {
      if (this.standaloneMobile) return { ok: false, standalone: true, unavailable: true, configured: null, transport: 'standalone' };
      try {
        const res = await fetch(cfg.pythonApi + '/notify/status', {
          headers: this._authHeaders(), cache: 'no-store',
        });
        let r = null;
        try { r = await res.json(); } catch (_) {}
        if (res.status === 401 || res.status === 403) {
          return { ok: false, auth_error: true, unavailable: true, configured: null, transport: 'unknown', error: (r && r.detail) || 'auth-required' };
        }
        if (res.ok && r && r.ok !== false && !r.unavailable && typeof r.configured === 'boolean') {
          return Object.assign({ ok: true }, r);
        }
      } catch (e) {}
      return { ok: false, unavailable: true, configured: null, transport: 'unknown', error: 'unavailable' };
    }

    async postMsiBaseline(opts) {
      const o = opts || {};
      if (this.standaloneMobile) return { error: 'baseline needs the python backend' };
      try {
        const res = await fetch(cfg.pythonApi + '/journal/msi/baseline?tf=' + encodeURIComponent(o.tf || '15m')
          + '&symbols=' + encodeURIComponent(o.symbols || 10)
          + '&bars=' + encodeURIComponent(o.bars || 1200),
          { method: 'POST', headers: this._authHeaders() });
        const r = await res.json();
        if (res.status === 401 || res.status === 403) return { error: r.detail || 'auth required' };
        return r;
      } catch (e) {
        return { error: String(e) };
      }
    }

    async postJournalBackfill(opts) {
      const o = opts || {};
      if (this.standaloneMobile) return { error: 'backfill needs the python backend' };
      try {
        const res = await fetch(cfg.pythonApi + '/journal/backfill?tf=' + encodeURIComponent(o.tf || '15m')
          + '&symbols=' + encodeURIComponent(o.symbols || 10)
          + '&bars=' + encodeURIComponent(o.bars || 800),
          { method: 'POST', headers: this._authHeaders() });
        const r = await res.json();
        if (res.status === 401 || res.status === 403) return { error: r.detail || 'auth required' };
        return r;
      } catch (e) {
        return { error: String(e) };
      }
    }

    async getJournalSignals(opts) {
      const o = opts || {};
      const qs = new URLSearchParams();
      ['tf', 'symbol', 'direction', 'source'].forEach(k => { if (o[k]) qs.set(k, o[k]); });
      qs.set('days', String(o.days || 90));
      qs.set('limit', String(o.limit || 200));
      try {
        const r = await this.get(cfg.pythonApi + '/journal/signals?' + qs.toString(), 1);
        return r && r.signals ? r : { count: 0, signals: [] };
      } catch (e) {
        return { count: 0, signals: [], error: String(e) };
      }
    }

    _getCandlesForBacktest(symbol, tf, bars) {
      const sym = normSymbol(symbol);
      const engine = NBX.core && NBX.core.engine;
      const existing = engine && (engine.candles[sym + ':' + tf] || engine.candles[sym]);
      if (existing && existing.length >= 200) {
        // 2.5.4: the chart series now ends on the bar that is still forming.
        // A backtest is closed bars only, like the server's — drop the live one.
        const tfSec = { '15m': 900, '1h': 3600, '4h': 14400, D: 86400 }[tf] || 900;
        const last = existing[existing.length - 1];
        const closed = last && Number(last.t) + tfSec > Date.now() / 1000 ? existing.slice(0, -1) : existing;
        return closed.length >= 200 ? closed : [];
      }
      // Nothing local to run on: the caller decides how to tell the user.
      return [];
    }

    /* The dashboard can fall back to local computation when the server is
     * unreachable, but a fallback that nobody is told about is indistinguishable
     * from a working server. One warning row per failure keeps it honest and
     * never throws (postError is fire-and-forget). */
    _reportFallback(what, err, context) {
      const msg = String((err && err.message) || err || 'unknown error');
      try {
        if (typeof this.postError === 'function') {
          this.postError({ level: 'warning', source: 'api.' + what + '-fallback',
                           message: 'server ' + what + ' failed; no local replacement: ' + msg,
                           stack: err && err.stack, context: context });
        }
      } catch (_) { /* logging must never break the feature */ }
    }

    async runBacktest(symbol, tf, btCfg) {
      let reason = null;
      if (!this.standaloneMobile) {
        try {
          const res = await fetch(cfg.pythonApi + '/backtest/run', {
            method: 'POST',
            headers: this._authHeaders(),
            body: JSON.stringify({ symbol, tf, ...btCfg }),
          });
          const r = await res.json().catch(() => ({}));
          if (res.ok && r && (r.ok === false || typeof r.error === 'string')) return { ...r, ok: false };
          if (res.ok && r && r.ok === true && r.report && typeof r.report === 'object' && r.report.aggregate && typeof r.report.aggregate === 'object') return r;
          reason = new Error(res.ok ? 'invalid-backend-response' : 'HTTP ' + res.status);
        } catch (e) { reason = e; }
        this._reportFallback('backtest', reason, (symbol || '') + ' ' + (tf || ''));
        return { ok: false, unavailable: true, error: 'backend_result_unavailable',
          message: DOC_LANG() === 'fa' ? 'نتیجهٔ بک‌اند در دسترس نیست؛ محاسبهٔ محلی جایگزین نشد.' : 'Backend result unavailable; no local replacement was computed.',
          detail: String(reason && reason.message || reason) };
      }
      await sleep(60);
      const sym = normSymbol(symbol || 'BTCIRT');
      const rows = this._getCandlesForBacktest(sym, tf || '1h', btCfg && btCfg.bars);
      if (!rows || rows.length < 120) {
        return { ok: false, unavailable: true, error: 'upstream_unavailable',
                 message: NBX.UPSTREAM_MSG[DOC_LANG()],
                 detail: reason ? String(reason.message || reason) : 'no candles' };
      }
      const report = NBX.Backtest.runWalkForward(rows, sym, tf || '1h', btCfg || {});
      return { ok: true, report, standalone: true, fallback: !!reason,
               fallback_reason: reason ? String(reason.message || reason) : null };
    }

    async runGridSearch(symbol, tf, grid, bars) {
      let reason = null;
      if (!this.standaloneMobile) {
        try {
          const res = await fetch(cfg.pythonApi + '/backtest/grid', {
            method: 'POST',
            headers: this._authHeaders(),
            body: JSON.stringify({ symbol, tf, grid: grid || undefined, bars: bars || 600 }),
          });
          const r = await res.json().catch(() => ({}));
          if (res.ok && r && (r.ok === false || typeof r.error === 'string')) return { ...r, ok: false };
          if (res.ok && r && r.ok === true && r.heatmap && Array.isArray(r.heatmap.values) && r.best) return r;
          reason = new Error(res.ok ? 'invalid-backend-response' : 'HTTP ' + res.status);
        } catch (e) { reason = e; }
        this._reportFallback('grid', reason, (symbol || '') + ' ' + (tf || ''));
        return { ok: false, unavailable: true, error: 'backend_result_unavailable',
          message: DOC_LANG() === 'fa' ? 'نتیجهٔ بک‌اند در دسترس نیست؛ محاسبهٔ محلی جایگزین نشد.' : 'Backend result unavailable; no local replacement was computed.',
          detail: String(reason && reason.message || reason) };
      }
      await sleep(80);
      const sym = normSymbol(symbol || 'BTCIRT');
      const rows = this._getCandlesForBacktest(sym, tf || '1h', bars || 600);
      if (!rows || rows.length < 120) {
        return { ok: false, unavailable: true, error: 'upstream_unavailable',
                 message: NBX.UPSTREAM_MSG[DOC_LANG()],
                 detail: reason ? String(reason.message || reason) : 'no candles' };
      }
      const out = NBX.Backtest.gridSearch(rows, sym, tf || '1h', grid);
      return Object.assign({}, out, { standalone: true, engine: 'browser-experimental' });
    }

    async runGridMulti(symbols, tf, grid, bars) {
      let reason = null;
      if (!this.standaloneMobile) {
        try {
          const res = await fetch(cfg.pythonApi + '/grid-multi', {
            method: 'POST',
            headers: this._authHeaders(),
            body: JSON.stringify({ symbols, tf, grid: grid || undefined }),
          });
          const r = await res.json().catch(() => ({}));
          if (res.ok && r && (r.ok === false || typeof r.error === 'string')) return { ...r, ok: false };
          if (res.ok && r && r.ok === true && Array.isArray(r.results)) return r;
          reason = new Error(res.ok ? 'invalid-backend-response' : 'HTTP ' + res.status);
        } catch (e) { reason = e; }
        this._reportFallback('grid-multi', reason, (symbols || []).join(','));
        return { ok: false, unavailable: true, error: 'backend_result_unavailable',
          message: DOC_LANG() === 'fa' ? 'نتیجهٔ بک‌اند در دسترس نیست؛ محاسبهٔ محلی جایگزین نشد.' : 'Backend result unavailable; no local replacement was computed.',
          detail: String(reason && reason.message || reason) };
      }
      await sleep(100);
      const syms = (symbols || ['BTCIRT', 'ETHIRT', 'TONIRT', 'SOLIRT', 'BTCUSDT', 'ETHUSDT']).slice(0, 8);
      const syms_no_data = [];
      const results = syms.map((s) => {
        const sym = normSymbol(s);
        const rows = this._getCandlesForBacktest(sym, tf || '1h', bars || 400);
        if (!rows || rows.length < 120) {
          syms_no_data.push(sym);
          return { symbol: sym, unavailable: true, error: 'upstream_unavailable' };
        }
        const g = NBX.Backtest.gridSearch(rows, sym, tf || '1h', grid);
        return { symbol: sym, best: g.best, elapsed_s: g.elapsed_s, combo_count: g.combo_count };
      });
      if (syms_no_data.length) {
        return { ok: false, unavailable: true, error: 'upstream_unavailable',
                 message: NBX.UPSTREAM_MSG[DOC_LANG()], symbols: syms_no_data,
                 detail: reason ? String(reason.message || reason) : 'no candles' };
      }
      const out = { ok: true, standalone: true, engine: 'browser-experimental', tf: tf || '1h', results };
      if (reason) { out.fallback = true; out.fallback_reason = String(reason.message || reason); }
      return out;
    }

    async getBacktestQuick(symbol, tf) {
      return this.runBacktest(symbol || 'BTCIRT', tf || '1h', {});
    }

    async getStats() {
      return this.get('/market/stats');
    }

    async getOrderbook(symbol) {
      return this.get('/v3/orderbook/' + normSymbol(symbol));
    }

    async getOrderbookAll() {
      return this.get('/v3/orderbook/all');
    }

    async getCandles(symbol, timeframe, count) {
      if (this.standaloneMobile || Date.now() < this.circuitOpenUntil) {
        throw new NBXError('UPSTREAM', NBX.UPSTREAM_MSG[DOC_LANG()], { symbol });
      }
      const tfs = { '1m': 60, '5m': 300, '15m': 900, '30m': 1800, '1h': 3600, '4h': 14400, D: 86400 };
      const tfSec = tfs[timeframe] || 900;
      const to = Math.floor(Date.now() / 1000);
      const from = to - Math.min(count || 260, 300) * tfSec;
      const res = timeframe === 'D' ? 'D' : tfSec === 3600 ? '60' : tfSec === 240 * 60 ? '240' : String(tfSec / 60);
      const q = new URLSearchParams({
        symbol: normSymbol(symbol),
        resolution: String(res),
        from: String(from),
        to: String(to),
      });
      const raw = await this.get('/market/udf/history?' + q.toString(), 1);
      if (!raw || raw.s !== 'ok' || !Array.isArray(raw.c) || raw.c.length === 0) {
        throw new NBXError('DATA', 'bad candles payload for ' + symbol, { raw });
      }
      const rows = raw.t.map((t, i) => ({
        t,
        o: +raw.o[i],
        h: +raw.h[i],
        l: +raw.l[i],
        c: +raw.c[i],
        v: +raw.v[i],
      }));
      rows.sort((a, b) => a.t - b.t);
      return rows;
    }
  }
  NBX.NobitexApi = NobitexApi;

  /* ----------------------------------------------------------
   * 7. Market store + scanner (ADR-0004/0007)
   * --------------------------------------------------------- */
  class MarketEngine {
    constructor(api) {
      this.api = api;
      this.universe = [];
      this.books = {};
      this.candles = {};
      this.signals = {};
      this.premium = null;
      this.premium_pct = null;
      this.onUpdate = [];
      this.scanning = false;
      //: Newest candle open (epoch seconds) **per symbol** in the last scan, and
      //: the timeframe it belongs to. A single `max()` across symbols is what let a
      //: dead feed hide behind twenty-three healthy ones, so the map is kept.
      this.scanBars = {};
      this.scanTf = null;
    }
    subscribe(fn) {
      this.onUpdate.push(fn);
      return () => (this.onUpdate = this.onUpdate.filter((x) => x !== fn));
    }
    emit(type, payload) {
      this.onUpdate.forEach((f) => {
        try { f(type, payload); } catch (e) {}
      });
    }

    async loadUniverse() {
      this.unavailable = false;
      this.unavailable_reason = null;
      if (this.api.standaloneMobile) {
        // No backend and no exchange: say so instead of listing invented coins.
        this.unavailable = true;
        this.unavailable_reason = 'standalone';
        this.universe = [];
        this.emit('universe', []);
        return [];
      }
      try {
        const stats = await this.api.getStats();
        if (stats && stats.stats) {
          // `/market/stats` keys markets `btc-rls`, and quotes rial markets in
          // Rial. `normSymbol` alone turned that into `BTC-RLS` — a market the
          // order book and the chart have never heard of — and left every price
          // ten times its Toman label. Same conversion the backend does
          // (server/units.py), applied here because this path talks to the
          // exchange directly when the backend is down.
          const rows = Object.entries(stats.stats).map(([key, d]) => {
            const symbol = Units.marketSymbol(key);
            if (!symbol) return null;                    // deprecated `global`
            const scale = Units.isRial(symbol) ? 1 / RIAL_PER_TOMAN : 1;
            return {
              symbol,
              last: (+d.latest || +d.last || 0) * scale,
              vol24: (+d.volumeDst || +d.valueDst || +d['24h_volume'] || 0) * scale,
              change24: +d.dayChange || 0,               // a ratio: never scaled
              closed: !!d.isClosed,
            };
          }).filter(Boolean);
          this.universe = rows.filter((r) => r.symbol && r.last > 0);
          this.premium = (rows.find((x) => x.symbol === 'USDTIRT') || {}).last || null;
        }
      } catch (e) {
        this.universe = [];
        this.unavailable = true;
        this.unavailable_reason = (e && e.message) || 'exchange unreachable';
      }
      if (!this.universe.length) {
        this.unavailable = true;
        this.unavailable_reason = this.unavailable_reason || 'exchange returned no rows';
      }
      this.universe = this.universe.sort((a, b) => b.vol24 - a.vol24).slice(0, cfg.universeTopN);
      this._computePremium();
      this.emit('universe', this.universe);
      return this.universe;
    }

    _computePremium() {
      const d = {};
      this.universe.forEach((r) => (d[r.symbol] = r.last));
      if (d.BTCIRT > 0 && d.BTCUSDT > 0 && d.USDTIRT > 0) {
        const implied = d.BTCIRT / d.BTCUSDT;
        if (implied > 0) this.premium_pct = +(((d.USDTIRT / implied) - 1) * 100).toFixed(3);
      }
      return this.premium_pct;
    }

    async scan(timeframe) {
      if (this.scanning) return;
      this.scanning = true;
      const tf = timeframe || cfg.timeframes[0];
      if (!this.universe.length) await this.loadUniverse();
      const failed = [];
      // A scan is a claim about the candles it read, so each symbol's newest stamp
      // is kept: the rows themselves are not (260 per symbol).
      const seen = {};
      for (const u of this.universe) {
        const sym = u.symbol;
        try {
          const rows = await this.api.getCandles(sym, tf, cfg.maxCandles);
          if (!rows || !rows.length) throw new Error('empty candle series');
          this.candles[sym] = rows;
          this.candles[sym + ':' + tf] = rows;
          const lastT = +rows[rows.length - 1].t;
          if (isFinite(lastT)) seen[sym] = lastT;
          this.signals[sym] = NBX.TA.signalScore(rows);
        } catch (e) {
          failed.push(sym);
          delete this.signals[sym];
        }
      }
      this.unavailable = failed.length > 0 && Object.keys(this.signals).length === 0;
      this.unavailable_reason = failed.length ? `${failed.length} symbol(s) had no candles` : null;
      this.scanTf = tf;
      this.scanBars = seen;
      this.scanning = false;
      this.emit('signals', this.rankSignals());
    }

    /* Where the numbers just emitted stand against the clock, in bars of the
     * timeframe they were computed on. Same rule and same vocabulary as the
     * server: `behind`, `ahead-of-clock`, `no-candles`, `current` — and the same
     * aggregation: the worst symbol decides, because a stale row in the list makes
     * the list stale. */
    freshness(tf) {
      const use = tf || this.scanTf || cfg.timeframes[0];
      return NBX.freshness.assessScan(this.scanBars, use);
    }

    rankSignals() {
      // Symbols without a real candle series are absent, not scored at zero:
      // a 0.0 "score" next to a real one reads as a genuine weak signal.
      return this.universe
        .filter((u) => this.signals[u.symbol])
        .map((u) => {
          const s = this.signals[u.symbol];
          const liq = Math.round(clamp(50 + Math.log10((u.vol24 || 1) + 1) * 4, 0, 100));
          // Mirrors python composite_score(ta, liq, fa=None): the two weights
          // are renormalised over their own sum (0.55 + 0.20 = 0.75), not left
          // as fractions of a 1.0 that no longer has four terms.
          const composite = clamp((0.55 * s.score + 0.2 * liq) / 0.75, 0, 100);
          return {
            ...u,
            ...s,
            liquidity_score: liq,
            fa_score: null,
            fa: null,
            composite_basis: 'ta+liq',
            composite: +composite.toFixed(1),
          };
        })
        .sort((a, b) => b.composite - a.composite);
    }
  }
  NBX.MarketEngine = MarketEngine;

  /* ----------------------------------------------------------
   * 8. Facade helpers
   * --------------------------------------------------------- */
  NBX.createCore = function (overrides) {
    const api = new NobitexApi(overrides);
    const engine = new MarketEngine(api);
    return { api, engine };
  };

  NBX.state = { ready: false };
  NBX.boot = async function () {
    if (NBX.state.ready) return NBX.core;
    const core = NBX.createCore();
    NBX.core = core;
    const backend = await core.api.checkBackend();
    if (!backend || !backend.ok) {
      await core.engine.loadUniverse();
      await core.engine.scan(cfg.timeframes[0]);
    }
    NBX.state.ready = true;
    return core;
  };
})();
