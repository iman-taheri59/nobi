/* Offline ADR-0008 resume/backtest parity.  No network or real account. */
'use strict';
const assert = require('node:assert/strict');
const storage = new Map();
global.window = global;
global.localStorage = {
  getItem: (key) => storage.has(key) ? storage.get(key) : null,
  setItem: (key, value) => storage.set(key, String(value)),
  removeItem: (key) => storage.delete(key),
};
global.fetch = async () => { throw new Error('network forbidden in parity regression'); };
require(require('node:path').resolve(__dirname, '..', 'nbx-core.js'));
const NBX = global.NBX;
let checks = 0;
function ok(value, message) { assert.ok(value, message); checks += 1; }
function near(actual, expected, tolerance = 1e-6, message = '') {
  assert.ok(Math.abs(actual - expected) <= tolerance,
    message || `${actual} != ${expected} (delta=${actual - expected})`); checks += 1;
}
function resetPaper() {
  const p = NBX.Paper;
  p.start_equity = 100000;
  p.equity = 100000; p.cash = 100000; p.openHeat = 0; p.dailyPnl = 0; p.halted = false;
  p.positions = []; p.closed = []; p.riskEvents = [];
  p.resumeBaselines = {}; p.resumeBaselineAt = 0; p.resumeBaselineMigrated = false;
  p.cfg = Object.assign({}, p.cfg, { risk_pct: 0.75, daily_loss_pct: 0.1, weekly_loss_pct: 100 });
  p.risk = new NBX.RiskEngine({ equity: 100000, risk_pct: 0.75,
    daily_loss_pct: 0.1, weekly_loss_pct: 100, consecutive_sl: 3 });
  return p;
}
function openLeg(id = 'open') {
  return { id, symbol: 'BTCUSDT', side: 'buy', entry_price: 100, qty: 1000,
    size_quote: 100000, stop: 90, tp1: 110, tp2: 120, stop_pct: 10,
    opened_at: 1699999900, state: 'OPEN', filled_qty: 1000, requested_qty: 1000,
    last_price: 80, size_usd: 100000, quote_usd: 1, risk_pct: 0.001,
    client_order_id: 'parity-open' };
}

// The same reviewed resume must survive a browser-local reload without
// re-counting the old mark, while a subsequent adverse mark is still a trigger.
{
  const p = resetPaper();
  const now = 1700000000;
  p.positions = [openLeg()]; p.cash = 0; p.equity = 80000;
  let state = p.refreshRiskTriggers(now);
  ok(p.risk.halted && state.daily_pnl_pct < 0, 'open-leg loss must initially arm the gate');
  p.resume('owner reviewed browser leg', {}, now + 1);
  state = p.refreshRiskTriggers(now + 2);
  near(state.risk_unrealized_pnl_usd, 0);
  ok(!p.risk.halted, 'the pre-resume mark must not re-latch');
  p.save();
  ok(p.load(), 'browser state must reload from local storage');
  state = p.refreshRiskTriggers(now + 3);
  near(state.risk_unrealized_pnl_usd, 0);
  ok(!p.risk.halted, 'reload must retain the reviewed baseline');
  p.positions[0].last_price = 70; p.equity = 70000;
  state = p.refreshRiskTriggers(now + 4);
  near(state.risk_unrealized_pnl_usd, -10000);
  ok(p.risk.halted && state.daily_pnl_pct < 0, 'post-resume mark movement must count');
}

// Identical candles and signals produce the same daily trigger and tier state
// in the browser and server implementations (the Python regression pins the
// corresponding numeric result).
{
  const rows = [];
  for (let i = 0; i < 62; i++) {
    const close = i === 61 ? 95 : 100;
    rows.push({ t: 1700000000 + i * 3600, o: close, h: 100,
      l: Math.min(close, i === 61 ? 96 : 99), c: close, v: 100 });
  }
  const signals = Array(62).fill(null);
  signals[60] = { direction: 'LONG', score: 80, risk: { atr: 5 } };
  signals[61] = { direction: 'LONG', score: 80, risk: { atr: 5 } };
  const report = NBX.Backtest.runWindow(rows, 'XUSDT', '1h', {
    initial_equity: 100000, risk_pct: 1, slippage_bps: 0, fee_pct: 0,
    daily_loss_halt_pct: 0.1, weekly_loss_halt_pct: 100, _signals: signals,
  });
  near(report.risk_triggers.daily_pnl_pct, -0.502513);
  ok(report.risk_triggers.halted, 'browser backtest must latch the daily halt');
  ok(report.risk_triggers.latched_reasons.includes('daily-loss-halt'),
    'browser risk evidence must name the latch');
}

// Three initial stops drop exactly one tier and block the next entry.
{
  const rows = [];
  for (let i = 0; i < 66; i++) {
    rows.push({ t: 1700000000 + i * 3600, o: 100, h: 100,
      l: [61, 62, 63].includes(i) ? 95 : 100, c: 100, v: 100 });
  }
  const signals = Array.from({ length: 66 }, (_, i) => i >= 60 && i <= 64
    ? { direction: 'LONG', score: 80, risk: { atr: 1 } } : null);
  const report = NBX.Backtest.runWindow(rows, 'XUSDT', '1h', {
    initial_equity: 100000, risk_pct: 1, slippage_bps: 0, fee_pct: 0,
    daily_loss_halt_pct: 100, weekly_loss_halt_pct: 100, _signals: signals,
  });
  assert.equal(report.trades, 3); checks += 1;
  assert.equal(report.risk_triggers.risk_tier, 1); checks += 1;
  near(report.risk_triggers.effective_risk_pct, 0.75);
  ok(report.risk_triggers.consecutive_cooldown_until > 1700000000,
    'the cooldown timestamp must be exposed');
}

// Legacy browser saves may have closed positions but no portion events.  The
// synthesized event must still use the persisted resume baseline, including
// when the closed position is no longer in the open-position map.
{
  const p = resetPaper();
  const closed = Object.assign(openLeg('legacy'), {
    state: 'CLOSED', filled_qty: 0, qty: 1000, realized_pnl: -35000,
    opened_at: 100, closed_at: 300, close_reason: 'sl-hit',
  });
  storage.set('nbx_paper_state_v1', JSON.stringify({
    start_equity: 100000, equity: 65000, cash: 65000, positions: [], closed: [closed],
    risk: { resumed_at: 200 }, resumeBaselines: {
      legacy: { pnl_usd: -20000, filled_qty: 1000 },
    },
  }));
  ok(p.load(), 'legacy browser state must load');
  near(p._eventRiskPnl(p.riskEvents[0]), -15000, 1e-6,
    'legacy closed-leg risk PnL must exclude the pre-resume baseline');
}

// A local weekly latch is not silently released without the same review note
// required by the server; an explicit note releases and persists the window.
{
  const p = resetPaper();
  p.halted = true; p.risk.halted = true; p.risk.weekly_halt = true;
  p.risk.trigger_reasons = ['weekly-loss-halt'];
  assert.throws(() => p.resume(), /review-note-required/); checks += 1;
  p.resume('owner reviewed browser weekly halt');
  ok(!p.halted && !p.risk.halted && p.risk.review_note.includes('owner reviewed'),
    'reviewed local resume must clear and retain the audit note');
}

console.log(`Risk parity: ${checks} checks PASS`);
