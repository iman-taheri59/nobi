/* 3.3.1 — two places where a real number existed but the reader could not act on
 * it:
 *
 *   1. The Performance page's Stage strip printed "recorded at …" and nothing
 *      else. Nothing on that page re-evaluates the stage, so a week-old value
 *      looks exactly like a fresh one; the age is the only staleness signal the
 *      data supports.
 *   2. The Desk row showed `last_action` + `placed` + `last_error`, and
 *      `last_error` is only the final refusal of the final tick. One unlucky
 *      symbol therefore hid the code that dominated the day (production: 63 %
 *      `scan-too-old`). The server now counts every code; this row shows the
 *      heaviest.
 *
 * Both assertions are display-only: no network, no orders, no policy change.
 */
const fs = require('node:fs');
const assert = require('node:assert/strict');
const { JSDOM, VirtualConsole } = require('jsdom');

let checks = 0;
const eq = (a, b, m) => { assert.equal(a, b, m); checks++; };
const ok = (a, m) => { assert.ok(a, m); checks++; };
const turn = () => new Promise((r) => setImmediate(r));

const NOW = 1797000000;

(async () => {
  for (const lang of ['fa', 'en']) {
    const vc = new VirtualConsole();
    const errors = [];
    vc.on('jsdomError', (e) => errors.push(e.message));
    const dom = new JSDOM(fs.readFileSync('index.html', 'utf8'), {
      url: 'https://dashboard.test/',
      runScripts: 'dangerously',
      pretendToBeVisual: true,
      virtualConsole: vc,
      beforeParse(w) {
        w.setInterval = () => 0;
        w.scrollTo = () => {};
        w.HTMLElement.prototype.scrollIntoView = () => {};
        w.fetch = () => { throw Error('Network forbidden'); };
      },
    });
    const w = dom.window, d = w.document;
    try {
      if (d.readyState !== 'complete') await new Promise((r) => w.addEventListener('load', r, { once: true }));
      await turn();
      w.eval(`LANG='${lang}';PREFS.numFmt='en';applyStaticI18n();`);
      w.Date.now = () => NOW * 1000;
      const text = (id) => (d.getElementById(id).textContent || '').replace(/[\u2066-\u2069\u00a0]/g, ' ');

      // ---- Stage strip: age is shown, and an absent stage stays absent ------
      w.renderStage({ ok: true, read_only: true, evaluated: false, stage: 'run', recorded_at: NOW - 7200 });
      const why = text('stageWhy');
      ok(/2\.0/.test(why), 'stage age in hours is rendered: ' + why);
      ok(new RegExp(lang === 'fa' ? 'ساعت پیش' : 'h ago').test(why), 'stage age carries a unit: ' + why);
      eq(d.getElementById('stageNow').textContent.trim().length > 0, true, 'stage label still renders');

      // 60 days is not printed as "1440 h"; the unit switches to days.
      w.renderStage({ ok: true, read_only: true, evaluated: false, stage: 'watch', recorded_at: NOW - 60 * 86400 });
      const oldWhy = text('stageWhy');
      ok(new RegExp(lang === 'fa' ? 'روز پیش' : 'd ago').test(oldWhy), 'a very old stage reads in days: ' + oldWhy);

      // An unreadable stage must not borrow the age of the last good one.
      w.renderStage(null);
      const absent = text('stageWhy');
      ok(!/2\.0|d ago|h ago|ساعت پیش|روز پیش/.test(absent), 'an absent stage shows no age: ' + absent);

      // ---- Desk row: the heaviest refusal code, not just the last one ------
      // `autoApproveState` is a top-level `let` in the inline script, so it is a
      // lexical binding, not a window property: assign it in page scope.
      const setDesk = (state) => w.eval('autoApproveState = ' + JSON.stringify(state) + '; renderAutoApprove();');
      setDesk({
        loaded: true, error: null, enabled: true, default: 'paper', symbols: {},
        stats: {
          last_action: 'refused', last_symbol: 'ETHIRT', placed: 0, refused: 47,
          last_error: 'queue-phase-expired',
          refused_by_reason: { 'scan-too-old': 41, 'queue-phase-expired': 4, 'kill-switch-armed': 2 },
          counters_since: NOW - 86400,
        },
      });
      const note = text('autoApproveNote');
      ok(note.includes('scan-too-old'), 'heaviest refusal code is shown: ' + note);
      ok(note.includes('41'), 'its count is shown: ' + note);
      ok(!note.includes('queue-phase-expired ×'), 'the last code does not masquerade as the top one: ' + note);
      ok(note.includes('ETHIRT'), 'the last symbol is still shown: ' + note);

      // A hostile or oversized code is filtered, not injected into the row.
      setDesk({
        loaded: true, error: null, enabled: true, default: 'paper', symbols: {},
        stats: { last_action: 'refused', last_symbol: 'ETHIRT', placed: 0,
          refused_by_reason: { '<img src=x onerror=alert(1)>': 99, 'scan-too-old': 3 } },
      });
      const hostile = text('autoApproveNote');
      ok(!hostile.includes('onerror'), 'a non-code string is dropped: ' + hostile);
      ok(hostile.includes('scan-too-old'), 'the valid code survives filtering: ' + hostile);

      // No histogram at all (older server) = no invented line.
      setDesk({
        loaded: true, error: null, enabled: true, default: 'paper', symbols: {},
        stats: { last_action: 'placed', placed: 2, last_symbol: 'BTCIRT' },
      });
      const plain = text('autoApproveNote');
      ok(!/Top refusal|بیشترین دلیل/.test(plain), 'no histogram, no fabricated line: ' + plain);

      eq(errors.length, 0, 'no page errors (' + lang + '): ' + errors.join(' | '));
    } catch (e) {
      console.error('FAILED in ' + lang + ': ' + (e && e.message));
      throw e;
    }
    w.close();
  }
  console.log('ops visibility: ' + checks + ' checks passed');
})().catch((e) => { console.error(e); process.exitCode = 1; });
