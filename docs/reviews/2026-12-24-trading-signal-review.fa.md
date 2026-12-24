# گزارش بررسی منطق تریدینگ و سیگنال‌سازی — nobi

**تاریخ:** ۲۰۲۶-۱۲-۲۴  
**دامنه:** بررسی کد مسیرهای تصمیم‌گیری — ساخت سیگنال (TA/FA/ترکیبی/regime/gates)، صف تأیید، مسیرهای خودکار، موتور ریسک، اجرای paper و بک‌تست walk-forward.  
**روش:** خواندن کامل مسیرهای حیاتی در `server/` + `nbx-core.js`/`nbx-app.js`، اجرای کامل تست‌ها.  
**وضعیت مخزن:** بدون هیچ تغییری در فایل‌های مخزن؛ تست‌ها همین حالا دوباره اجرا شدند:

```
2157 passed, 2 warnings in 88.86s
```

نکتهٔ کلیدی: یافته‌های زیر **مشکلِ منطق/طراحی** هستند، نه تستِ شکست‌خورده — مخزن سبز است.

---

## خلاصهٔ اجرایی

| # | شدت | یافته |
|---|------|-------|
| ۱ | متوسط | هیچ کفِ نمرهٔ مرکبی (composite floor) در صف و تأیید خودکار وجود ندارد؛ کد reason مربوطه (`score-low`) مرده است |
| ۲ | متوسط | مدل خروجِ بک‌تست با paper واگرا است (stop بعد از TP1، slippage، قیمت TP1) و paper systemically خوش‌بینانه‌تر است |
| ۳ | متوسط/کم | گیت ورود بک‌تست یک‌پوزیشنی است و `max_open` عملاً مرده؛ اثرات سراسری ریسک زنده (heat بین نمادها) مدل نشده |
| ۴ | کم | parse سمت (side) در دو endpoint ناهماهنگ است (broker fail-closed می‌کند، اما پیام/رفتار ناهماهنگ) |
| ۵ | کم | آستانه‌های کلید قرمز (kill-switch) در کد hardcode و در دو جا تکرار شده‌اند؛ قابل پیکربندی نیستند |
| ۶ | کم | ذخیرهٔ فقط ۴۰۰ رویداد اخیر → بعد از restart در روز پررویداد، محاسبهٔ زیان روزانه ممکن است ناقص شود |
| ۷ | شناخته‌شده | نامتقارنی `min()` اصلاح عمق FA — قبلاً مستند شده (cache key اصلاح شده، ایراد اصلی باز است) |
| ۸ | طراحی | گیت‌های book و دروازهٔ regime در پیش‌فرضِ نصب، سفارش را متوقف نمی‌کنند (shadow) — عمدی، ولی باید دانسته شود |

---

## یافتهٔ ۱ — نبود کفِ composite در صف و تأیید خودکار (متوسط)

**جریان فعلی:** جهت `LONG` صرفاً از نمرهٔ خامِ TA گرفته می‌شود:

- `server/ta_engine.py:24` — `LONG_SCORE_MIN = 68.0`
- `server/ta_engine.py:69-71` — `direction_for`: `score >= 68 → LONG`

نمرهٔ مرکبی (`composite = 0.55·TA + 0.25·FA + 0.20·LIQ` یا نسخهٔ renormalized بدون FA — `server/main.py:918-927`) **فقط به‌عنوان کلید مرتب‌سازی** استفاده می‌شود، نه به‌عنوان آستانه:

- `server/queue_policy.py:114-115` — تنها چکِ کیفیتیِ صف: `direction != "LONG"` → خطا. نمره فقط در L122 برای finite بودن بررسی می‌شود، بدون هیچ کفی.
- `server/main.py:5065` — مسیر `auto`: فقط `direction == "LONG"`.
- `server/main.py:5199-5208` — مسیر `auto-approve`: مرتب‌سازی بر اساس composite و برداشتن ۵ تای اول؛ **بدون کف**.

**شواهدِ نیتِ ناتمام:** در `server/signal_cycles.py:60-63` reasonهای `score-low`، `fa-veto`، `liquidity-low`، `regime-block` در دستهٔ `signal-quality` تعریف شده‌اند، اما جستجو در کل `server/` و `scripts/` هیچ **تولیدکننده‌ای** برای آن‌ها پیدا نکرد — فقط همان تعریف. کدهای واقعی که به ledger می‌رسند فقط `gates.CODES` هستند (`server/gates.py:39-46`: halted/no-data/stale-data/no-book/spread-wide/book-thin/ok). یعنی گیتِ کیفیتِ سیگنال که ظاهراً طراحی شده، هرگز سیم‌کشی نشده است.

**عدد نمونه:** TA=68 (پس `direction=LONG`)، FA=40، نقدینگی=50 → composite ≈ ۵۳.۹. چنین ردیفی هم در صف نمایش داده می‌شود، هم در `auto-approve` کاندید است — در حالی که خودِ UI آن را قرمز/کهربایی رنگ می‌زند (`nbx-app.js:928`: `≥60 emerald / ≥45 amber / وگرنه red`) و انتخاب خودکار نماد ترجیح `composite >= 60` دارد اما به `ranked[0]` fallback می‌کند (`nbx-app.js:601`) — یعنی حتی UI هم کفِ سخت نیست.

**تنها محدودکننده‌های فعلی:** vetoes (cap نمره به ۶۷/۴۵ + تنزل جهت — `server/main.py:881-905`) و regime gate که پیش‌فرض shadow است (بند ۸). یعنی در عملِ پیش‌فرض، «کیفیت» فقط با vetoهای فاندامنتال و همان آستانهٔ TA مدیریت می‌شود.

**پیشنهاد:** کفِ composite (مثلاً ≥60، همان آستانهٔ رنگ UI) در `queue_policy.describe` و `auto_approve_tick`، و تولید واقعی reason `score-low` — **یا** حذف کدهای مرده از `_GROUPS` اگر تصمیم طراحی این است که کیفیت فقط از مسیر veto عبور کند.

---

## یافتهٔ ۲ — واگرایی مدل خروجِ بک‌تست با paper (متوسط)

سه واگرایی هست که همگی paper را نسبت به بک‌تست **خوش‌بینانه‌تر** می‌کنند:

**(الف) stop بعد از TP1 — و کامنت گمراه‌کنندهٔ «trailing»**

- بک‌تست: `server/backtest.py:350` — `tr.stop = tr.entry` (breakeven دقیق، کامنت: «break-even after TP1»)
- paper: `server/paper_trading.py:1031` — `pos.stop = max(pos.stop, pos.entry_price * 1.002)` (قفل +۰.۲٪ سود)

هیچ‌کدام **trailing واقعی نیستند**: کامنت `server/paper_trading.py:1027` می‌گوید «trailing stop post-tp1» اما چون عبارت `entry_price * 1.002` ثابت است، stop فقط یک‌بار به breakeven+0.2% رَچِت می‌شود و با صعود قیمت بالا نمی‌رود. یعنی نیمهٔ باقی‌ماندهٔ پوزیشن بعد از TP1، همهٔ سود بین entry+0.2٪ و TP2 را در برگشتِ قیمت پس می‌دهد. ضمناً بک‌تست و paper در همین یک نقطه عدد متفاوتی دارند (0٪ در برابر +0.2٪).

**(ب) قیمت و هزینهٔ خروج TP1**

- بک‌تست: `server/backtest.py:348` + `_close_part` در L278 — fill روی قیمت `tp1` **با** slippage (`px * (1 - slippage)`).
- paper: `server/paper_trading.py:1008` — `notional_tp1 = exit_qty * mid`، یعنی fill روی **mid**، **بدون slippage** و **بدون walk book**.

از آنجا که شرطِ TP1 برای خرید `mid >= tp1` است (`paper_trading.py:1002`)، paper همیشه روی `mid ≥ tp1` می‌فروشد — یعنی بهتر از `tp1·(1−slip)`ِ بک‌تست، بی‌آنکه عمق دفتر سفارش را برای فروشِ ۵۰٪ موقعیت بسنجد. مسیرِ close کاملِ paper (`_close` در L924) book را walk می‌کند ولی slippage ندارد؛ slippage فقط در مسیر ورودِ marketِ `_execution_quote` اعمال می‌شود (L601).

**(ج) خلاصهٔ اثر:** خروج‌های paper سیستماتیک بهتر از بک‌تست‌اند → هر مقایسهٔ live در برابر backtest (از جمله برای promotion) دچار سوگیری می‌شود.

**پیشنهاد:** یک مدل واحد: یا TP1 در paper از book walk + slip عبور کند (همان `_execution_price`)، یا بک‌تست TP1 را بدون slip روی mid انجام دهد؛ stop بعد از TP1 در هر دو یک عدد شود؛ کامنت «trailing» اصلاح یا trailing واقعی پیاده‌سازی شود.

---

## یافتهٔ ۳ — گیت ورود بک‌تست، `max_open` مرده و نبود اثرات سراسری (متوسط/کم)

`server/backtest.py:381`:

```python
and not self.positions and len(self.positions) < self.max_open
```

شرط اول (`not self.positions`) خودش تضمین می‌کند `len == 0`؛ پس شرط دوم فقط وقتی معنا پیدا می‌کند که `max_open = 0` (قطع کامل معاملات). با پیش‌فرض `max_concurrent = 5` (`backtest.py:211`)، این پارامتری که در خروجی‌ها و پیکربندی هم نمایش داده می‌شود (`backtest.py:167, 871`) عملاً **killed code** است.

رفتِ یک‌پوزیشن-در-هر-نمادِ بک‌تست با رفتِ زنده (یک پوزیشن برای هر بازار) هم‌خوان است؛ مشکل دو چیز است:

1. پارامتر `max_concurrent` دروغِ ظاهری دارد (به‌نظر می‌رسد مؤثر است، نیست).
2. اثرات **سراسری** ریسکِ زنده در بک‌تستِ تک‌نمادی مدل نشده‌اند: heat سقف ۶٪ بین نمادها، سقف ۵ پوزیشن همزمان، و تعامل آن‌ها با یکدیگر. `BASIS_CAVEAT` (`backtest.py:86-91`) فقط پایهٔ TA-only بودن را پوشش می‌دهد، نه این شکاف را. (halt روزانه/هفتگی و سقف ۲۵٪ تک‌دارایی مدل شده‌اند — `backtest.py:265-272, 394-396`.)

**پیشنهاد:** یا `max_open` را حذف و صریح بنویس «در هر اجرا حداکثر یک پوزیشن»، یا شرط را اصلاح کند؛ و شکاف portfolio-effects به `BASIS_CAVEAT` اضافه شود.

---

## یافتهٔ ۴ — parse ناهمگون `side` (کم)

- `server/main.py:3742` (`risk_whatif`): هر ورودیِ غیر از `buy`/`long` → `"sell"`. یک تایپو مثل `"banana"` در projection، سمتِ sell را نشان می‌دهد.
- `server/main.py:4425` (`_paper_order_impl`): `side = (body.get("side") or "buy").lower()` — بدون اعتبارسنجی enum، مستقیم به broker.

**اما مسیر سفارش واقعی fail-closed است:** `_execution_plan_error` (`server/paper_trading.py:63`) هر side خارج از `{buy, sell}` را `execution-plan-invalid` می‌کند و `place_limit` آن را رد می‌کند (L739)؛ `execution_preview` هم در L644 همین‌طور؛ مسیر QUEUE فقط `buy` را می‌پذیرد (`_queue_context`)؛ فرانت‌اند در `nbx-core.js:711` اعتبارسنجی می‌کند و payloadها `side:'buy'` hardcode شده‌اند.

**پس خطرِ باز شدن سفارشِ سمتِ اشتباه: صفر.** مشکلِ باقی‌مانده: (۱) ناهماهنگی بین دو endpoint (whatif «long» را buy می‌کند، broker آن را رد می‌کند)، (۲) پیام خطای `place_limit` برای side نامعتبر همیشه دربارهٔ R:R نوشته می‌شود (L740) و گمراه‌کننده است.

**پیشنهاد:** enum صریح `side ∈ {buy, sell}` در هر دو endpoint، با همان reason موجود.

---

## یافتهٔ ۵ — آستانه‌های kill-switch hardcode و تکراری (کم)

- `server/risk_engine.py:401-405` — `triggers()`: `-3` / `-6` / `3` به‌صورت literal.
- `server/risk_engine.py:325` — داخل `evaluate()` یک بررسیِ جداگانهٔ دیگر: `self.daily_pnl <= -3.0`.
- `server/risk_engine.py:93-107` — `RiskConfig` هیچ فیلدی برای آستانه‌های ضرر ندارد؛ یعنی اپراتور نمی‌تواند بدون ویرایش کد (و در دو جا!) آستانه را عوض کند.
- در مقابل بک‌تست این‌ها را قابل پیکربندی کرده: `server/backtest.py:174-176, 226-228`.

**پیشنهاد:** انتقال آستانه‌ها به `RiskConfig`/ENV و حذف تکرارِ `-3.0` بین `evaluate` و `triggers`.

---

## یافتهٔ ۶ — ذخیرهٔ فقط ۴۰۰ رویداد اخیر (کم)

- `server/paper_trading.py:411` — هنگام save فقط `self.orders[-400:]` نوشته می‌شود؛ بارگذاری هم همین را برمی‌گرداند (L313).
- `refresh_risk_triggers` (`paper_trading.py:253-271`) زیان روزانه/هفتگی را از همین رویدادها جمع می‌زند — و رویدادهای **reject** هم در همان ۴۰۰ تا می‌نشینند.

**ریسک:** در یک روز پررویداد، بعد از restart ممکن است رویدادهای `tp1/partial/close` قدیمی‌تر از پنجره بیفتند → زیان روزانه **undercount** شود → کلید قرمز (`daily-loss-halt`) جا بیفتد. خود کد صادق است: خروجی شامل `complete_account_history: False` و `basis: "retained-realized-exit-events"` می‌شود (L276-279) — یعنی این یک **محدودیتِ شناخته‌شده** است، اما برای یک سوییچِ ایمنی مهم است.

**پیشنهاد:** شمارش مستقلِ پنجرهٔ روز/هفته (فقط kindهای realized، بدون وابستگی به سقف ۴۰۰) یا بالا بردن سقف و مانیتورینگ اندازهٔ لیست.

---

## یافتهٔ ۷ — نامتقارنی اصلاح عمق FA (شناخته‌شده، قبلاً مستند)

`server/fa_engine.py:569`:

```python
score = min(score, score + (nobil_depth_score - 50) * 0.2)
```

عمقِ بالای ۵۰ نمی‌تواند نمره را بالا بکشد (`min` همیشه نسخهٔ بدون امتیاز را برمی‌گزیند) و فقط عمقِ پایین ۵۰ جریمه می‌زند. این مورد در `docs/reviews/2026-11-02-external-audit-report.en.md` (بخش‌های F4/F5، خطوط 306-317 و 347-349) با پیشنهادِ اصلاح مستند شده است:

- ایرادِ **cache key** آن گزارش اصلاح شده — کلید فعلی depth را دارد: `fa_engine.py:375` (`d{int(nobil_depth_score)}`).
- ایرادِ **نامتقارنی `min()`** همچنان باز است.
- در عملِ scan معمولاً **inert** است، چون `nobil_depth_score = liquidity_score` پاس می‌شود (`main.py:1550`) و `liquidity_score = 50 + 4·log₁₀(vol+1) ≥ 50` برای حجمِ غیرمنفی — پس جریمه معمولاً صفر است.

**پیشنهاد:** همان تصمیمِ گزارشِ قبلی — یا penalty-only صریح با نامِ درست، یا فاکتور متقارن، یا حذف و جایگزینی با spread/impact واقعی دفتر سفارش.

---

## یافتهٔ ۸ — گیت‌ها و regime در پیشفرضِ نصب، سفارش را متوقف نمی‌کنند (طراحی)

این **باگ نیست** (ADR-0022 و ADR-0050 عمداً shadow-first هستند) ولی برای درکِ سطحِ حفاظتِ پیشفرض مهم است:

- **گیت‌های book:** `gates.evaluate` فقط در `server/main.py:5777` برای نمایش/ledger اجرا می‌شود؛ برچسب عمق با `applied: False` (L5783، `depth_warn` فقط رنگ زرد در UI). `NBX_GATES=0` کل ledger را خاموش می‌کند.
- **درووازهٔ regime:** `NBX_REGIME_GATE` پیش‌فرض `shadow` است (`server/regime.py:63`)؛ در حالت shadow فقط پرچم `would_block` ثبت می‌شود و `direction`/`composite` عوض نمی‌شوند — اعمالِ تنزل فقط در `enforce` (`regime.py:189`) و در حالت‌های `risk-off`/`fx-shock` (`regime.py:52`). یعنی با نصبِ پیشفرض، **بازارِ نزولیِ گسترده جلویِ LONG جدید را نمی‌گیرد** (مگر veto یا خودِ TA زیر ۶۸ بیاید).

**پیشنهاد:** اگر انتظار حفاظتِ فعال دارید، `NBX_REGIME_GATE=enforce` و `NBX_GATES=1` را صریح تنظیم کنید؛ وگرنه بدانید سطحِ حفاظتِ پیشفرض فقط: vetoهای فاندامنتال + آستانهٔ TA + موتور ریسک (halt/heat/caps) + ساعت/drift صف است.

---

## مواردِ بررسی‌شده و **مشکل نیستند** (برای شفافیت)

1. **پروکسی ATR در `risk_whatif`** (`main.py:3795` — `abs(entry−stop)/RISK_K`): چون `evaluate` تنها از ATR از مسیر `stop_dist = risk_k_multiplier · atr` استفاده می‌کند (`risk_engine.py:305`)، این مقدار `stop_dist` را دقیقاً برابر فاصلهٔ stopِ فراخوانی‌دهنده می‌سازد — sizing کاملاً درست است. هرگز باگ نبود.
2. **سوزانِ cooldown در `auto`** (`main.py:5094-5095` — `_AUTO_LAST` قبل از بررسی `plan.blocked`): **عمدی و مستند** — docstring در `main.py:4975-4977`: «After any attempt (placed or refused)…». (نکتهٔ کوچک: `auto-approve` برعکس، burn را بعد از بررسی blocked انجام می‌دهد — L5258-5262 — پس دو مسیر semantics متفاوتی دارند؛ هر دو قابل دفاع، اما ارزش دانستن دارد.)
3. **قرارداد صف در برابر بروکر:** expiry دو کندل + drift (1.5٪ یا 0.5 ATR — `main.py:3585-86`) + `signal_key` digest + ردِ `queue-signal-stale` هنگام submit — درست پیاده شده‌اند.
4. **زنجیرهٔ اجرایی مشترک و fail-closed:** هر سه مسیر `auto` (L5094)، `auto-approve` (L5258) و QUEUE (L3690) از `risk.evaluate(preview=True)` و سپس `broker.place_limit` عبور می‌کنند؛ ترتیب گیت‌های `place_limit`: halted → concurrent-cap → no-cash → `_execution_quote` (book walk + slip + precision + گیت هندسهٔ TP2) → FX → سقف ۲۵٪ تک‌دارایی → preflight مشترک → `approval_guard` + `client_order_id`.
5. **تازگی سیگنال در مسیر خودکار:** `_auto_signal_refusal` (`main.py:4993-5014`) هم ageِ اسکن (`SIGNALS_TTL_S=90`، L743) و هم کندل را جداگانه چک می‌کند — با اسکنِ خاموش، به‌جای معاملهٔ کهنه، امتناع می‌کند (fail-closed).
6. **کارمزد single-source:** `FEE_PCT=0.002` هر دو سمت از `server/fees.py`؛ `SLIP_BPS=6` در هر دو فایل (`paper_trading.py:53`، `backtest.py:48`)؛ تست single-source کد JS را parse می‌کند؛ اجرای صفر-کارمزد از promotion gate رد نمی‌شود.
7. **مسیر live:** فقط owner-only + `LIVE_CONFIRMATION` + امضای Ed25519؛ هیچ کلیدی در مخزن نیست.
8. **بک‌تست walk-forward:** grid فقط روی train، سیگنال‌ها causal (برابری `ta_score_series` با `ta_score` تست شده)، گیت ADR-0009، `_objective` فقط روی train.
9. **مدل خروجِ paper:** ترتیب محافظه‌کارانه (stop در همان tick بر TP2 اولویت دارد)، time-stop 48 ساعته فقط وقتی `|diff| < 1` (`paper_trading.py:1045`).
10. **تست‌ها:** 2157 passed — مخزن سالم است؛ یافته‌های بالا طراحی/منطق‌اند.

---

## مشکلاتِ شناخته‌شدهٔ قبلاً مستند (بازگویی نمی‌شوند)

- **`nobi-desk-queue-review.md`** (فارسی، ۲۰۲۶-۱۱-۰۲): صف «کاندیدای سیگنال» نشان می‌دهد نه «سفارشِ اجرایی»؛ برنامه روی `lastClose` ساخته می‌شود در حالی که بروکر روی قیمتِ اجراییِ دفتر سفارش gate می‌زند؛ approve ممکن است بلافاصله با `execution-rr-too-low` رد شود؛ UI مقدار R:TP1 چاپ می‌کند در حالی که گیتِ بروکر TP2 R:R است.
- **`docs/reviews/2026-11-02-external-audit-report.en.md`**: نامتقارنی FA depth (یافتهٔ ۷ بالا).

---

## پیشنهاداتِ اولویت‌دار

1. **کفِ composite** در صف و auto-approve (مثلاً ≥60) + تولید واقعی `score-low` — یا حذف کدهای مرده از `_GROUPS` با ثبتِ تصمیم. (یافتهٔ ۱)
2. **هم‌ترازی مدل خروجِ بک‌تست و paper:** یک مدلِ واحد برای TP1 (book walk و slip در هر دو طرف)، یک عدد برای stopِ بعد از TP1، و اصلاح کامنت «trailing» یا trailing واقعی. (یافتهٔ ۲)
3. **صادق‌سازی `max_open`** در بک‌تست و افزودن شکافِ portfolio-effects به `BASIS_CAVEAT`. (یافتهٔ ۳)
4. **enum صریح `side`** در `risk_whatif` و `_paper_order_impl` با پیامِ درست. (یافتهٔ ۴)
5. **پیکربندی‌پذیر کردن آستانه‌های halt** و حذف تکرارِ `-3.0`. (یافتهٔ ۵)
6. **پنجرهٔ مستقلِ daily/weekly** مستقل از سقف ۴۰۰ رویداد. (یافتهٔ ۶)
7. **تصمیم دربارهٔ depth FA**: penalty-only صریح، متقارن، یا حذف. (یافتهٔ ۷)
8. اگر حفاظتِ فعال می‌خواهید: `NBX_REGIME_GATE=enforce` و `NBX_GATES=1` را صریح کنید. (یافتهٔ ۸)

---

## اصلاحات اعمال‌شده (۲۰۲۶-۱۲-۲۴)

هر ۸ پیشنهاد بالا در همین مخزن اعمال شد. مجموعهٔ تست کامل: **۲۱۷۲ سبز** (پیش از تغییرات ۲۱۵۷؛ ۱۵ تست جدید اضافه شد) + `ruff check` روی همهٔ فایل‌های تغییریافته سبز.

| # | اصلاح | فایل(ها) |
|---|--------|----------|
| ۱ | **کفِ composite**: ثابت `MIN_COMPOSITE` (پیش‌فرض ۶۰، env `NBX_MIN_COMPOSITE`) با parse ایمن؛ `queue_policy.describe` خطای جدید `queue-signal-score-low` برمی‌گرداند؛ helper جدید `_composite_admissible` در `auto_tick` و فیلتر `auto_approve_tick` اعمال می‌شود (fail-closed: مقدار ناموجود/خراب رد است). تولید واقعی reasonها در `signal_cycles.complete` از روی خودِ snapshot: `score-low` (زیر کف)، `fa-veto` (وجود `veto_cap`)، `regime-block` (`regime_gate.would_block`)؛ `liquidity-low` از `_GROUPS` حذف شد (آستانه‌ای وجود ندارد و نقدینگیِ کتاب عملاً با gateهای بازار `book-thin`/`spread` قضاوت می‌شود — ثبتِ تصمیم در کامنت). UI از قبل ≥۶۰ را رنگ می‌زند و ردیِ `plan.ok===false` را با همان error code نمایش می‌دهد — تغییر JS لازم نبود. | `queue_policy.py`, `main.py`, `signal_cycles.py` |
| ۲ | **هم‌ترازی مدل خروج**: (الف) TP1 در paper از `_execution_price` (book walk) عبور می‌کند، نه `mid` — با قراردادِ یک‌بار تلاش مثل `_close`: کتاب خالی = بدون پر شدن و بدون arm شدن ratchet (تلاش در scan بعدی)؛ کتاب نازک = هرچه دارد فروخته می‌شود، فقط همان کسر از cost basis آزاد می‌شود و `requested_exit_qty` در رویداد ثبت می‌شود. (ب) stop بعد از TP1 در بک‌تست: `entry * (1 + fee_pct)` = همان `entry * 1.002` زنده (کامنتِ «trailing» غلط بود — ratchet ثابتِ breakeven+کارمزد است، نه trailing قیمتی؛ کامنت اصلاح و در paper هم `(1 ± FEE_PCT)` صریح شد). (ج) `BASIS_CAVEAT` جملهٔ شکافِ portfolio را دارد. تستِ `test_post_tp1_stop...` به ۱۰۰٫۲ به‌روزرسانی شد. | `paper_trading.py`, `backtest.py`, `tests/test_core.py` |
| ۳ | **صادق‌سازی گیت ورود بک‌تست**: شرط مردهٔ `len(self.positions) < self.max_open` حذف و `self.max_open` با کامنتِ دلیل (تک‌نمادی = one position per market) جایگزین شد؛ `max_concurrent` فقط به‌عنوان provenance در `effective_config` می‌ماند (تستِ phase7 دست‌نخورده). | `backtest.py` |
| ۴ | **enum صریح `side`**: `risk_whatif` فقط `buy/long/sell/short` می‌پذیرد وگرنه `invalid side ...` برمی‌گرداند (قبلاً هر ورودیِ ناشناخته = پروژکشنِ سکوت‌شدهٔ sell)؛ `_paper_order_impl` پیش از هر sizing سمت را رد می‌کند (قبلاً به `_execution_price` می‌رسید که هر چیزِ غیر-buy را sell فرض می‌کند و طرفِ اشتباهِ کتاب را می‌پیماید). مسیر QUEUE از قبل با `queue-mode-or-side-changed` بسته بود. | `main.py` |
| ۵ | **آستانه‌های kill-switch پیکربندی‌پذیر**: فیلدهای `RiskConfig`: `daily_loss_pct=3.0`, `weekly_loss_pct=6.0`, `consecutive_sl=3`؛ هر سه در `triggers()` و latch مستقیمِ `evaluate()` (حذف تکرارِ `-3.0`) از cfg خوانده می‌شوند؛ envهای `NBX_DAILY_LOSS_PCT` / `NBX_WEEKLY_LOSS_PCT` / `NBX_CONSECUTIVE_SL` در `risk_config_from_env` با parse ایمن (ورودیِ خراب = پیش‌فرض + warning). پیش‌فرض‌ها عددبه‌عدد رفتار قبلی‌اند. | `risk_engine.py`, `main.py`, هر دو `.env.example` |
| ۶ | **نگهداری رویدادهای محقق‌شده**: `save()` به‌جای `orders[-400:]` از `_retained_orders()` استفاده می‌کند: آخرین ۴۰۰ رویداد + هر رویدادِ `tp1/partial/close` داخل پنجرهٔ ۸ روزه (ثابت `REALIZED_KINDS`، مشترک با `refresh_risk_triggers`) — پس از restart پنجرهٔ daily/weekly دیگر کم‌شماری نمی‌شود. | `paper_trading.py` |
| ۷ | **depth FA صریحِ penalty-only**: `min(score, score+(depth-50)*0.2)` به `score += min(0.0, (depth-50)*0.2)` بازنویسی شد (عددبه‌عدد هم‌ارز) + کامنتِ تصمیم (مسیر scan همیشه ≥۵۰ است و عملاً بی‌اثر است؛ bonus متقارن باقی‌ماندهٔ تصمیم محصولی است که پشتِ این refactor لحنش نشده) + کلید `depth_adjustment: "penalty-only"` در `score_basis`. | `fa_engine.py` |
| ۸ | **مستندسازی صریحِ حالتِ shadow**: در هر دو `.env.example` برای `NBX_REGIME_GATE` نوشته شد که shadow عمدی (ADR-0050) است و `=enforce` فقط با مدرک journal؛ و `NBX_GATES=1` (پیش‌فرض، ADR-0022 گزارش‌دهنده و غیربلاک‌کننده) مستند شد. پیشفرض کد تغییری نکرد. | `server/.env.example`, `deploy/nobi.env.example` |

**تست‌های جدید:** `test_composite_below_the_admission_floor_is_refused` (queue)؛ `test_signal_quality_reasons_are_written_from_the_snapshot` (signal_cycles)؛ `test_whatif_refuses_an_unknown_side...` و `test_an_unknown_side_is_refused_before_any_sizing` (side)؛ `test_a_signal_below_the_composite_floor_is_never_a_candidate` و `test_auto_refuses_a_signal_below_the_composite_floor` (auto)؛ `test_risk_thresholds.py` (۵ تست: پیش‌فرض‌ها، مرزها، latch مستقیم، env، ورودیِ خراب)؛ `test_order_retention.py` (۲ تست: بقا در tail و حذف خارج از پنجره)؛ `test_depth_adjustment_is_penalty_only_and_says_so` (FA).

**تصمیم‌هایی که آگاهانه عوض نشدند:** پیشفرضِ regime/gates همچنان shadow/گزارش‌دهنده است (ADR-0022/0050 — فقط مستند شد)؛ `liquidity-low` حذف شد نه اینکه برایش آستانهٔ اختراع شود؛ slip جداگانه به خروج‌های paper اضافه نشد (book walk خودش هزینهٔ spread است؛ بک‌تست همچنان conservative می‌ماند)؛ trailing واقعیِ قیمتی پیاده‌سازی نشد (کامنت اصلاح شد، رفتار همان ratchet ثابت است).
