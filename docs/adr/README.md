# تصمیم‌های معماری (ADR)

هر ADR یک تصمیم را در زمان خودش ثبت می‌کند. **متن تصمیم بازنویسی نمی‌شود**؛
اگر واقعیت تغییر کند، یک بخش «اصلاحیه پیاده‌سازی» با تاریخ به انتهای همان فایل
اضافه می‌شود. این‌طور می‌شود پرسید «کِی این تصمیم گرفته شد» و «امروز کدش
کجاست» بدون اینکه یکی تاریخ آن یکی را جعل کند.

نسخهٔ فارسی و انگلیسی هر ADR کنار هم نگه داشته می‌شوند؛ اگر یکی را تغییر دادی،
دیگری را هم تغییر بده.

## وضعیت‌ها

| # | موضوع | وضعیت | کد / شاهد |
|---|---|---|---|
| 0001 | چشم‌انداز، اهداف و دامنه | پذیرفته — منشور | دامنهٔ فاز ۱؛ G3 (اجرای کاملاً خودکار) عمداً بیرون |
| 0002 | معماری و پشتهٔ فناوری | پذیرفته با اصلاحیه | Redis/PostgreSQL/vectorbt در فاز جاری استفاده نمی‌شوند |
| 0003 | اتصال به API نوبیتکس | پذیرفته — مسیر فقط-خواندنی | `server/nobitex_client.py` |
| 0004 | پایپ‌لاین و ذخیره‌سازی داده | پذیرفته — بخشی | `candle_cache.py` + روت عمق بازار؛ آرشیو تاریخی نشده |
| 0005 | موتور تحلیل تکنیکال | پذیرفته — پیاده‌شده | `server/ta_engine.py`، `nbx-core.js` |
| 0006 | موتور تحلیل فاندامنتال | پذیرفته — پیاده‌شده | `server/fa_engine.py` |
| 0007 | موتور تصمیم و تلفیق سیگنال | پذیرفته — پیاده‌شده، با یادداشت شکاف دروازه‌ها | امتیاز ترکیبی TA+FA+LIQ؛ `apply_vetoes()` تنها دروازهٔ فعال؛ اسپرد/عمق فقط وزن ۰٫۲۰ |
| 0008 | مدیریت ریسک و حجم‌دهی | پذیرفته — §2.4 در paper، backtest رویدادی و browser-local پیاده‌سازی شد؛ tier/cooldown/baseline ماندگار، منتشر/مستقر نشده | `server/risk_engine.py` + `server/backtest.py` + `nbx-core.js` + amendment ۲۰۲۶-۱۲-۲۴ |
| 0009 | اجرا، بک‌تست، امنیت و عملیات | پذیرفته — اجرای زنده عمداً خاموش | `server/security.py`، `backtest.py` |
| 0010 | زیرساخت سخت‌افزاری | پیشنهادی | سخت‌افزار انتخاب نشده |
| 0011 | رابط کاربری و داشبورد | پذیرفته با اصلاحیه | ۱۰ تب امروز؛ سه تب بعد از ADR اضافه شد |
| 0012 | پایش و گزارش عملکرد سیگنال | پذیرفته — پیاده‌شده | `journal.py` + `next_stage()` + `/api/journal/stage` |
| 0013 | اجرای ترکیبی خودکار و دستی | پذیرفته — حالت دستی | میز دستی + صف TTL |
| 0014 | **قرارداد صداقت داده** | پذیرفته — پیاده‌شده و تست‌شده | `probe_live.py`، `test_core.py` |
| 0015 | **واحد پول، نماد و دروازه‌های صرافی در مرز API** | پذیرفته — پیاده‌شده و تست‌شده | `server/units.py`، `test_api_conformance.py` |
| 0016 | **دروازه‌های ایستا (ruff/mypy/eslint) و CI** | پذیرفته — پیاده‌شده | `pyproject.toml`، `eslint.config.mjs`، `.github/workflows/ci.yml` |
| 0017 | **تست و بررسی از داخل داشبورد** | پذیرفته — پیاده‌شده | `server/diagnostics.py`، `server/devsuite.py`، `test_diagnostics.py` |
| 0018 | **حساب کاربری، ورود و عضویت با دعوت** | پذیرفته — پیاده‌شده و تست‌شده | `server/auth.py`، `auth_api.py`، `identity.py`، `test_auth*.py` |
| 0019 | **یک صفحه، یک آرتیفکت تولیدشده** | تصمیم تاریخی؛ superseded با ADR-0058 | متن تاریخی ADR-0019؛ مسیر پیاده‌سازی حذف شد |
| 0020 | **آستانه‌های وابسته به تایم‌فریم** | پذیرفته — اندازه‌گیری پیاده شد، اعمال نشد | `server/adaptive.py`، `GET /api/adaptive/thresholds/{symbol}`، کارت `#adCard`، `test_adaptive*.py` |
| 0021 | **اعمال آستانه‌ها فقط با شاهد خارج‌از‌نمونه** | **پیشنهادی** — پیش‌نیاز فنی پیاده شد (۱.۰.۱۶)، اعمال نشده | `server/adaptive_evidence.py`، `GET /api/adaptive/evidence/{symbol}`، `ta_engine` آستانه‌های پارامتری، `test_adaptive_evidence.py` |
| 0022 | **دروازه‌های سخت: از برچسب به گیت، فقط با شاهد ثبت‌شده** | **پیشنهادی** — هیچ دروازه‌ای مسدود نمی‌کند | حالت سایه: `mode: "shadow"` + `applied: false`؛ پنج دروازهٔ ADR-0007 امروز فقط برچسب‌اند |
| 0023 | **هوشمندتر شدن، فقط با شاهد: شش قدم و پنج امتناع** | **پیشنهادی** — S1 پیاده شد (۱٫۰٫۲۸)، رفتار معاملاتی دست‌نخورده | شش قدم به ترتیب (پیش‌واکشی دفتر، بک‌فیل صادقانه، کالیبراسیون، هم‌گرایی تایم‌فریم، دروازهٔ همبستگی، اعمال با شاهد) + پنج امتناع صریح |
| 0024 | **شاهد نباید به تب باز گروگان باشد** | پذیرفته — پیاده‌شده (۱٫۱٫۱) | حلقهٔ اسکن `NBX_SCAN_LOOP_S` (پیش‌فرض خاموش)، `scan_loop` در `/api/health`، `oldest_usable_s`، tooltip چیپ دروازه‌ها، `server/tools/daily_snapshot.py` |
| 0025 | **پوشش بنیادی: صدق شمارش، رجیستری مشترک، پرمیوم جفتی به‌عنوان شاهد** | پذیرفته — پیاده‌شده (۱٫۱٫۳) | `profile: "none"` + `source: "no-provider"`، `KNOWN_CG_IDS` از `coin_registry.json` (۱۴→۵۱)، `pair_premium` در `/api/signals` و `/api/gates/evidence`، `fa_coverage.unmapped` |
| 0026 | **آستانهٔ دروازه از داده بیرون می‌آید، نه از سلیقه** | پذیرفته — پیاده‌شده (۱٫۱٫۴)، هیچ آستانه‌ای اعمال نشد | `gate_ledger.distributions()` + `propose_limits()`، `gates.ledger.distribution` در `/api/signals`، خط توزیع در tooltip چیپ دروازه‌ها |
| 0027 | **تکمیل مرحله‌ای محصول: ۱٫۲ پایدار، سپس معاملهٔ واقعی** | پذیرفته — کد فاز A کامل، soak در انتظار محیط؛ فاز B آغاز شد | backup/restore، تاریخچهٔ صفحه‌بندی‌شده، CI مسدودکننده و `docs/HANDOFF.md` |
| 0028 | **مرز امن اجرای واقعی: امضا پیش از سفارش** | پذیرفته — B1 پیاده، ارسال واقعی خاموش | `server/nobitex_signing.py` و `test_nobitex_signing.py` |
| 0029 | **کلاینت اجرای قابل‌بازیابی** | پذیرفته — B2 پیاده، route/live خاموش | `server/live_execution.py` و `test_live_execution.py` |
| 0030 | **صفحهٔ کنترل اجرای واقعی** | پذیرفته — list/cancel پیاده | `LiveExecutionClient.list_orders/cancel` و آزمون‌ها |
| 0031 | **روت‌های خصوصی کنترل، بدون ثبت واقعی** | پذیرفته — پیاده‌شده در ۱٫۲٫۴ | `server/live_api.py`؛ status/list/cancel/reconcile؛ بدون place |

## چطور این وضعیت‌ها تعیین شدند

با مقایسهٔ ادعای هر ADR با کد و تست، نه با حافظه. آن‌جا که اختلاف بود، اختلاف
نوشته شد نه پاک:

- **0002** پشتهٔ `Redis` / `PostgreSQL+SQLAlchemy` / `vectorbt` را تجویز می‌کند؛
  هیچ‌کدام در کد نیست (کش درون‌فرآیندی، ژورنال روی `sqlite3`، بک‌تست با pandas).
- **0011** هفت صفحه تعریف کرده بود؛ امروز ده تب وجود دارد (`performance`، `desk`،
  `errors` بعداً اضافه شدند) و تب تنظیمات در موبایل هم دیده می‌شود.
- **0004** آرشیو ۱۸۰ روزهٔ دفتر سفارش را می‌خواهد؛ روت لحظهٔ جاری اضافه شد ولی
  هیچ‌چیز روی دیسک آرشیو نمی‌شود.
- **0015** مرز واحد را در `units.py` گذاشته است؛ fallback مرورگری در `nbx-core.js`
  همچنان experimental است و قواعد صرافی را جایگزین نمی‌کند.
- **0012** گذار خودکار `train→run→watch→retire` را می‌خواهد؛ اکنون به‌صورت تابع
  سیاست خالص پیاده شده و ارتقا به پول واقعی همچنان دستی است (ADR-0009).

## قاعدهٔ نوشتن ADR تازه

اگر تصمیمی می‌گیری که «چرا»یش را شش ماه بعد کسی باید بداند، ADR بنویس و در
جدول بالا ثبتش کن. چیزی که فقط «چه» را می‌گوید، جای‌اش README است نه ADR.

| 0032 | **ثبت آزمایشی با preflight** | پذیرفته — پیاده‌شده در ۱٫۲٫۵ | `/api/live/dry-run` + `risk_whatif`؛ بدون live place |

| 0033 | **دروازه ارتقای live از شواهد dry-run** | پذیرفته — پیاده‌شده در ۱٫۲٫۶، applied=false | `promotion_evidence()` و `/api/live/evidence` |
| 0034 | **بسته عملیاتی soak** | پذیرفته — پیاده‌شده در ۱٫۲٫۷ | backup سه DB و `live_evidence_snapshot.py` |
| 0035 | **ویزارد نصب و مرکز عملیات مالک** | پذیرفته — W1 در ۱٫۳٫۰، W2 در ۱٫۳٫۱ | setup token، owner wizard و managed.env |
| 0036 | **مرکز عملیات مالک با allowlist ثابت** | پذیرفته — W3 در ۱٫۳٫۲ | ۱۳ gate در devsuite، فقط owner، بدون shell |
| 0037 | **helper محدود و بازیابی مالک** | پذیرفته — W3b در ۱٫۳٫۳ | backup/restore و systemd/nginx/restart با مرز privilege |
| 0038 | **ثبت سفارش واقعی مالک** | پذیرفته — کد ۱٫۴٫۰؛ فعال‌سازی منتظر soak | owner+CSRF، promotion gate، preflight و idempotency |
| 0039 | **تب مدیریت کاربران** | پذیرفته — ۱٫۴٫۱ | مدیریت حساب/نشست/دعوت و activity فقط-owner |
| 0040 | **خطایابی سیستم فقط مالک** | پذیرفته — ۱٫۴٫۲؛ audit/UX در ۱٫۴٫۳ | error log، diagnostics و devsuite با owner+CSRF |
| 0041 | **ماتریس دسترسی سامانه** | پذیرفته — ۱٫۴٫۴ | viewer/operator/owner/token برای settings، audit و live private |
| 0042 | **ثبت واقعی محدود اپراتور** | پذیرفته — ۱٫۵٫۰ | capability مستقل، سقف مالی/تعداد/نماد و رزرو اتمیک |
| 0043 | **داشبورد حساب کاربری** | پذیرفته — ۱٫۵٫۱ | profile/capability/policy، session، activity، password و preferences |
| 0044 | **هوشمندی سیگنال v1** | پذیرفته — ۱٫۶٫۰ | summary/funnel/cohort/MFE-MAE/detail و review نقش‌محور |
| 0045 | **Signal Intelligence v1.1** | پذیرفته — ۱٫۶٫۸ | linkage، taxonomy و export محدود |
| 0046 | **Drift آماری Signal Intelligence** | پذیرفته — ۱٫۷٫۰ | BH، PSI، CI و شواهد immutable |
| 0047 | **زمان‌بند و cohortهای Drift** | پذیرفته — ۱٫۸٫۰ | schedule، inventory، cohort و PSI bins |
| 0048 | **نصبگر کامل سرور از مرورگر** | پذیرفته — نسخه کاری ۱٫۹٫۰ | state machine، preflight و helper محدود بدون shell |
| 0049 | **هشدار شرطی قیمت و پرمیوم** | پذیرفته — بک‌اند ۲٫۴٫۰؛ پنل bell در تغییرات محلی پس از tag | `server/price_alerts.py`، `/api/alerts/*`، `nbx-alerts.js`، ADR-0049 و تست‌های Python/DOM/Chromium |
| 0050 | **گیت رژیم بازار روی LONG و stop همسو با افق** | پذیرفته — کد روی `main` پشت پرچم؛ `shadow` پیش‌فرض، فعال با deploy بعد از soak | `server/regime.py`، `NBX_REGIME_GATE`، `NBX_RISK_K`، فیلدهای `market_regime` در ژورنال، `journal_diagnostic.py` §3b |
| 0051 | **آزمون A/B سایه: بازوهای وزن/قاعده و stop جایگزین** | پذیرفته — کد روی `main`؛ ثبت از deploy بعد از soak، بدون تغییر production | `server/shadow_arms.py`، `features.shadow_arms`، جدول `signal_shadow_outcomes`، `NBX_SHADOW_RISK_K`، `journal_diagnostic.py` §5 |
| 0052 | **کارمزد در R و holdout منجمد** | پذیرفته — کد روی `main`؛ فعال با deploy بعد از soak | ستون‌های `r_net/return_net_pct/fee_pct`، `journal.freeze_holdout`، `scripts/journal_holdout.py`، timer هفتگی `nobi-journal-diagnostic` |
| 0053 | **رژیم `fx-shock`، وزن صفر FA fallback، کلید قطع پایدار** | پذیرفته — کد روی `main` برای 2.5.1 | `regime.py` حالت `fx-shock` (پرمیوم ≥۶٪ یا حرکت ۲۴h نرخ ≥۳٪، فقط ثبت)؛ پروفایل `fallback` با `fa_weighted:false` و basis `ta+liq`؛ `halted/halt_reasons` در `paper_state.json` |
| 0054 | **کهنگی پلن در صف تأیید + بازوی سایهٔ «نه‌تعقیب»** | پذیرفته — کد روی `main` برای 2.5.2؛ قفل فقط مسیر انسانی، بازو فقط ثبت | سن اسکن + فاصلهٔ قیمت (۱٫۵٪ یا ۰٫۵×ATR) → `queue-signal-stale`/`queue-price-moved` در `POST /api/paper/order`، دکمهٔ «بازاسکن»؛ `shadow_arms.E_nochase` (run4h ≥ ۲×ATR یا %B ≥ ۱)، معیار ارتقا ثبت‌شده، تصمیم نه زودتر از ۲۴ نوامبر |
| 0055 | **کارت سیگنال کاوشگر: تصمیم جلو، شواهد پشت «جزئیات»** | پذیرفته — کد محلی برای 2.5.2؛ فقط نمایش | قیمت/حد ضرر/هدف ۱و۲ از ATR اسکن و `caps.rrLevels` سرور (بدون نسخهٔ خصوصی)، تازگی هر نماد، نردبان سطوح، شواهد فنی پشت دکمهٔ «جزئیات»، container query؛ `scripts/test_signal_card.cjs` |
| 0056 | **کائنات دولایه: هستهٔ معامله‌شونده + لایهٔ دیده‌بان فقط‌ژورنال** | پیشنهادی — بدون کد؛ تصمیم نه زودتر از ۲۴ نوامبر روی holdout | عضویت `core` با هیسترزیس ۷ روزه (ورود ≥۸۰٪، خروج <۵۰٪)؛ `watch` = ۱۰۰ نماد اول در تایم‌فریم 1h با `origin="watch"`، بدون صف/paper؛ ارتقا دستی پس از ≥۳۰ روز شاهد؛ ریشه: `universe-churn-2026-11-07.md` |
| 0057 | **حلقهٔ اسکن قفل به مرز کندل، نه کرونومتر** | پذیرفته — کد در 2.5.6؛ فقط زمان‌بندی | `scan_loop_delay` = مرز بعدی + `NBX_SCAN_LOOP_GRACE_S` (پیش‌فرض ۲۰)؛ لغزش ~۳۵ ثانیه/دور حذف شد؛ تازگی داشبورد از بسته‌شدن کندل با ساعت کندل |
| 0058 | **یک منبع HTML ریسپانسیو؛ حذف خروجی مستقل** | پذیرفته — روی شاخه پیاده‌سازی شد؛ منتشر/مستقر نشده | `index.html` → `/` و `/index.html`؛ حذف builder، route، freshness gate، parity و پیوست Release؛ تست responsive فقط روی منبع canonical |
| 0059 | **آستانهٔ ترس و طمع و سیاست veto شدید** | جایگزین‌شده با تعلیق ۲۰۲۶-۱۲-۲۴ — F&G فقط اطلاعاتی؛ veto شدید فعال نیست | `server/fa_engine.py` + `docs/analysis/fng-filter-temporary-suspension.md` + تست‌های F&G |
| 0060 | **تأیید خودکار صف تأیید میز دستی — فقط paper، پیش‌فرض خاموش** | پذیرفته — روی شاخهٔ کاری `feature/paper-auto-approve`؛ منتشر/مستقر نشده | `server/auto_approve.py`، `server/main.py` (`auto_approve_tick`، `/api/auto/approve`)، `test_auto_approve.py` |
| 0061 | **پیش‌فرض اجرا از ۱۵m به ۴h؛ وزن‌های composite همچنان نسبت به تایم‌فریم کور می‌مانند تا شاهد بیاید** | پذیرفته ۲۰۲۶-۱۲-۳۰ — تغییر env روی سرور زنده اجرا شد؛ پنجرهٔ اثبات ۴h تا ۲۰۲۶-۰۱-۰۶ با قاعدهٔ سه‌بندی؛ بدون تغییر کد | `docs/adr/en/ADR-0061-execution-default-15m-to-4h.md` + خلاصهٔ یافته‌های اندازه‌گیری ۲۰۲۶-۱۲-۳۰ |
