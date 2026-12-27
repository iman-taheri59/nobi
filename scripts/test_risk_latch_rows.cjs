/* 3.3.1 — Risk page: "Armed" is not an answer.
 *
 * /api/risk/state has always returned *which* latches are armed
 * (`triggerReasons`), *when* they expire (`consecutiveCooldownUntil`,
 * `dailyHaltUntil`, `weeklyHalt`) and how far the risk tier was cut
 * (`riskTier`, `riskTierMultiplier`, `effectiveRiskPct`). None of it was
 * rendered anywhere in index.html, so an operator could see that entries were
 * halted but not why or for how long — the only way to read the expiry of the
 * 48-hour consecutive-stop latch was to call the endpoint by hand.
 *
 * This test drives the real paint path (NBX_APP.refreshPaperBook →
 * paintPaperState → renderKills) and asserts:
 *   · every latch row names its reason and its expiry, in the active language;
 *   · an expired latch reads as expired, an active one as blocking;
 *   · a server that did not answer reads "unknown", never "off";
 *   · the risk tier row exposes the multiplier and the effective risk percent.
 * No network, no orders, no policy change: it only reads the numbers the
 * server already sends.
 */
const fs = require('node:fs');
const assert = require('node:assert/strict');
const { JSDOM, VirtualConsole } = require('jsdom');

let checks = 0;
const eq = (a, b, m) => { assert.equal(a, b, m); checks++; };
const ok = (a, m) => { assert.ok(a, m); checks++; };
const turn = () => new Promise((r) => setImmediate(r));

const app = fs.readFileSync('nbx-app.js', 'utf8').replace(
  "  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);\n  else start();",
  ''
);

const NOW = 1797000000; // 2026-12-11T…Z, fixed so "hours left" is exact
const rows = (d) => [...d.getElementById('killList').querySelectorAll('div.rounded-xl')];

(async () => {
  for (const lang of ['fa', 'en']) {
    const html = fs.readFileSync('index.html', 'utf8')
      .replace(/<script id="nbx-inline-nbx-app-js">[\s\S]*?<\/script>/, '');
    const errors = [];
    const vc = new VirtualConsole();
    vc.on('jsdomError', (e) => errors.push(e.message));
    const dom = new JSDOM(html, {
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
      w.eval(fs.readFileSync('nbx-core.js', 'utf8'));
      w.NBX.core = w.NBX.createCore();
      const api = w.NBX.core.api;
      api.standaloneMobile = false;
      w.eval(app);
      w.eval(`LANG='${lang}';PREFS.numFmt='en';applyStaticI18n();`);
      await turn();
      w.Date.now = () => NOW * 1000;

      const paint = async (riskState) => {
        api.getPaperPositions = async () => ({ ok: true, positions: [] });
        api.getPaperMetrics = async () => ({ ok: true, metrics: { cash: 1000, equity: 4000 }, curve: [] });
        api.getBackendRiskState = async () => riskState;
        await w.NBX_APP.refreshPaperBook();
        await turn();
      };

      const text = (el) => (el ? el.textContent.replace(/[\u2066-\u2069\u00a0]/g, ' ') : '');
      // lucide replaces the <i data-lucide> placeholder in place and keeps the
      // icon name as data-icon, so the assertion reads the rendered element.
      const icon = (el) => {
        const node = el && el.querySelector('[data-icon],[data-lucide]');
        return node ? (node.getAttribute('data-icon') || node.getAttribute('data-lucide')) : null;
      };
      const findRow = (label) => rows(d).find((r) => text(r).includes(label));

      // ---- 1. a 48-hour consecutive-stop latch, armed, with a reason --------
      await paint({
        ok: true, source: 'server', equity: 79000, openHeat: 0, dailyPnl: -0.008,
        halted: true,
        triggerReasons: ['consecutive-stop-halt'],
        consecutiveCooldownUntil: NOW + 30 * 3600,
        consecutiveSL: 3, consecutiveFloor: 3,
        dailyHaltUntil: null, weeklyHalt: false,
        riskTier: 1, riskTierMultiplier: 0.5, effectiveRiskPct: 0.375,
        caps: { maxConcurrent: 5, maxHeatPct: 6, maxSingleAssetPct: 25, minCashPct: 10, riskPct: 0.375, minRR: 1.5 },
      });
      const list = d.getElementById('killList');
      ok(rows(d).length >= 5, 'kill list renders the latch rows: ' + rows(d).length);
      const reasonLabel = lang === 'fa' ? 'علت توقف' : 'Halt reason';
      const reasonRow = findRow(reasonLabel);
      ok(reasonRow, 'reason row exists');
      ok(text(reasonRow).includes('consecutive-stop-halt'), 'reason code is shown: ' + text(reasonRow));

      const untilLabel = lang === 'fa' ? 'توقف متوالی تا' : 'Consecutive-stop until';
      const untilRow = findRow(untilLabel);
      ok(untilRow, 'cooldown row exists');
      ok(/30\.0/.test(text(untilRow)), 'hours left is shown: ' + text(untilRow));
      ok(/Z/.test(text(untilRow)), 'expiry is an absolute UTC stamp: ' + text(untilRow));
      eq(icon(untilRow), 'shield-alert', 'an active latch is not painted green');

      const weeklyLabel = lang === 'fa' ? 'توقف روزانه / هفتگی' : 'Daily / weekly halt';
      const weeklyRow = findRow(weeklyLabel);
      ok(weeklyRow, 'daily/weekly row exists');
      eq(icon(weeklyRow), 'shield-check',
        'inactive weekly halt reads as off, not blocked: ' + text(weeklyRow));

      const tierLabel = lang === 'fa' ? 'ردهٔ ریسک' : 'Risk tier';
      const tierRow = findRow(tierLabel);
      ok(tierRow, 'risk tier row exists');
      ok(text(tierRow).includes('0.5') && text(tierRow).includes('0.375'),
        'tier shows the multiplier and the effective risk: ' + text(tierRow));

      // ---- 2. the same latch after its expiry ------------------------------
      await paint({
        ok: true, source: 'server', equity: 79000, openHeat: 0, halted: false,
        triggerReasons: [], consecutiveCooldownUntil: NOW - 60,
        dailyHaltUntil: null, weeklyHalt: false,
        riskTier: 0, riskTierMultiplier: 1, effectiveRiskPct: 0.75,
        caps: { maxConcurrent: 5, maxHeatPct: 6, maxSingleAssetPct: 25, minCashPct: 10, riskPct: 0.75, minRR: 1.5 },
      });
      const expiredRow = findRow(untilLabel);
      ok(expiredRow, 'cooldown row survives expiry');
      const expiredText = text(expiredRow);
      ok(new RegExp(lang === 'fa' ? 'منقضی' : 'expired').test(expiredText), 'expired is stated: ' + expiredText);
      eq(icon(expiredRow), 'shield-check', 'an expired latch is clear');
      const noReason = findRow(reasonLabel);
      ok(noReason, 'reason row still present when nothing is armed');
      eq(icon(noReason), 'shield-check',
        'no reason + halt off is clear, not blocked: ' + text(noReason));

      // ---- 3. a weekly halt -------------------------------------------------
      await paint({
        ok: true, source: 'server', equity: 79000, openHeat: 0, halted: true,
        triggerReasons: ['weekly-stop'], consecutiveCooldownUntil: 0,
        dailyHaltUntil: null, weeklyHalt: true, weeklyHaltAt: NOW - 7200,
        riskTier: 0, riskTierMultiplier: 1, effectiveRiskPct: 0.75,
        caps: { maxConcurrent: 5, maxHeatPct: 6, maxSingleAssetPct: 25, minCashPct: 10, riskPct: 0.75, minRR: 1.5 },
      });
      const weeklyOn = findRow(weeklyLabel);
      ok(new RegExp(lang === 'fa' ? 'هفتگی فعال' : 'weekly halt active').test(text(weeklyOn)),
        'weekly halt is named: ' + text(weeklyOn));
      eq(icon(weeklyOn), 'shield-alert', 'weekly halt blocks entries');

      // ---- 4. the server did not answer ------------------------------------
      await paint(null);
      const unknownRow = findRow(reasonLabel);
      ok(unknownRow, 'reason row exists with no server answer');
      ok(new RegExp(lang === 'fa' ? 'نامشخص' : 'unknown').test(text(unknownRow)),
        'a missing read is unknown, never "off": ' + text(unknownRow));
      eq(icon(unknownRow), 'help-circle', 'unknown is not a pass');

      // ---- 5. no fabricated clock: a browser-local book has no cooldown -----
      await paint({
        ok: true, source: 'browser-local', equity: 79000, openHeat: 0, halted: false,
        weeklyHalt: false, triggerReasons: [], riskTier: 0, effectiveRiskPct: 0.75,
        caps: { maxConcurrent: 5, maxHeatPct: 6, maxSingleAssetPct: 25, minCashPct: 10 },
      });
      const localCooldown = findRow(untilLabel);
      ok(new RegExp(lang === 'fa' ? 'نامشخص' : 'unknown').test(text(localCooldown)) || text(localCooldown).includes('—'),
        'a book without the field does not invent an expiry: ' + text(localCooldown));

      eq(errors.length, 0, 'no page errors (' + lang + '): ' + errors.join(' | '));
    } catch (e) {
      console.error('FAILED in ' + lang + ': ' + (e && e.message));
      throw e;
    }
    w.close();
  }
  console.log('risk latch rows: ' + checks + ' checks passed');
})().catch((e) => { console.error(e); process.exitCode = 1; });
