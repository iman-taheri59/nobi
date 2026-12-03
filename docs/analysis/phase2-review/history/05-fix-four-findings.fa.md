> **سند تاریخی و جایگزین‌شده:** این گزارش وضعیت همان زمان را ثبت می‌کند، نه وضعیت جاری شاخه. ارجاع‌های `/home/user/`، لینک‌های patch و ادعاهای «هنوز پوش نشده» مربوط به workspace سابق‌اند؛ فایل‌های patch تاریخی لزوماً در مخزن نیستند. مبنای صحیح فاز ۲ `12a402a5b07714f8deda8d9a7a0f68bd8d31a45e` است، حتی اگر در متن قدیمی اشتباه تایپ شده باشد. برای وضعیت فعلی، گزارش v7 و تاریخچهٔ Git را ببینید.

# اصلاح محلی چهار ایراد فاز ۲ — پیش‌نویس پیش از PR

مبنای patchها: `12a402a5b07714f8d9a7a0f68bd8d31a45e`. تغییرات صرفاً در گزارش‌ها، تست‌ها و checklist پیش‌نویس هستند؛ نه تغییر استراتژی یا تنظیمات عملیاتی. هیچ PR، merge، tag، release، deploy یا اتصال به سرور انجام نشده است.

## اصلاح‌ها

1. **C_gate و cohort:** بخش 3c فقط LONGهای `origin='live'` و `voided_at IS NULL` را برای حکم بررسی می‌کند؛ voided و ردیف‌های non-live/unknown را جداگانه با تفکیک origin می‌شمارد. این audit نه به قرارداد قیمت وابسته است، نه به مثبت‌بودن entry؛ حتی اگر هیچ entry مثبتی وجود نداشته باشد اجرا می‌شود. تنها `features.market_regime` شواهد market regime است؛ `signal_log.regime` به‌عنوان TA regime جداگانه و فقط نمایشی است. نبود market regime—even با متن ظاهراً معتبر در TA regime—ناشناخته باقی می‌ماند. بخش ۵ نیز cohort زنده و non-void و شمار exclusionها را مشخص می‌کند و علاوه بر آن فیلتر قرارداد قیمت خود را دارد.
2. **k outcome:** ستون‌های k=2 و k=3 در بخش ۵ فقط از رکورد shadow با `risk_k` صریح همان مقدار می‌آیند. outcome live که k زمان resolution آن ثبت نشده در دستهٔ مجزای `live-k-unknown` نمایش داده می‌شود؛ gross و net از یک منبع و یک رکورد خوانده می‌شوند. در نبود داده، مقدار غایب می‌ماند. از آنجا که k زمان resolution در outcome زنده ثبت نشده، تخمین قبلی k=3 در `shadow_backfill` و تعمیم stop-distance در diagnostic غیرفعال و علت صریح گزارش می‌شود. ادعای تبدیل میانگین slippage مستقل paper به تصحیح قطعی stop-rate نیز حذف شده است.
3. **gross/net جفت‌شده:** بخش‌های ۳ و ۵ diagnostic و جدول‌های pump، علاوه بر میانگین و n مستقل، میانگین gross و net روی همان outcomeهای دارای هر دو مقدار و n زوج را نشان می‌دهند؛ stop-rate هم n معتبر خود را دارد. تست چهار ردیف با grossهای ۱، ۳، ۲ و netهای ۰٫۸ و ۰٫۴ نتیجهٔ paired gross=۱٫۵، paired net=۰٫۶ و n=۲ می‌دهد. NULL صفر یا هزینهٔ تخمینی تلقی نمی‌شود.
4. **membership:** در shadow retrospective طبقه‌بندی عضویت بر پایهٔ ردیف‌های انتخاب‌شدهٔ live/non-void با entry مثبت، پیش از فیلتر price contract، مستقل از outcome و همچنان با آستانهٔ ≥۳۷ نماد در cycle انجام می‌شود؛ returnها فقط از داده‌های قیمت واجد شرایط‌اند. تعداد cycleهای مشاهده‌شده و کامل، و تعداد ردیف‌ها و نمادهای نامشخص، در JSON و Markdown مشخص‌اند؛ ستون unknown/`?` هم در خروجی موجود است. صفر cycle کامل به‌صراحت ناکافی اعلام می‌شود. تست ۴۰ نماد با حذف ۵ IRT، ۳۵ نماد باقی‌مانده را به علت کمبود کاذب cycle گم نمی‌کند.

## تست و بسته‌بندی

- روی archive تمیز مبنای بالا، `git apply --check` و اعمال فاز ۲، و نیز `git apply --check` و اعمال patch ترکیبی موفق شد. اعمال جداگانهٔ فاز ۲ و patch امنیتی v2 در همان archive، خروجی byte-identical با اعمال patch ترکیبی داشت. `git diff --check` در worktree موفق بود.
- روی patch ترکیبی نهایی، Python 3.13.18: **۲۰۴۳ تست موفق، یک skipped**؛ skipped مربوط به `test_git_exec_bits` بود چون محیط archive عمداً git checkout نبود. همان تست در worktree گیت محلی فاز ۲ جداگانه موفق شد، ولی این جای اجرای آن روی یک checkout ترکیبی را نمی‌گیرد. یک هشدار deprecation از Starlette ثبت شد. Ruff موفق و mypy برای ۱۹۴ فایل موفق بود.
- روی patch ترکیبی نهایی، Node 24.23.0: `npm ci`، lint، `test:lock`، `test:js` و `test:intrabar` موفق. خروجی `npm audit` برای lockfile صفر vulnerability بود و gate امنیتی v2 آن را پذیرفت. JSON: `/home/user/nobi-combined-v3-npm-audit.json`.
- تست‌های بازتولید و regression شامل origin نامعلوم/backfill، void، TA regime گمراه‌کننده، audit با entry غیرمثبت، نبود جدول shadow، تفکیک live و k ثبت‌شده، زوج‌های ناقص و membership با/بدون cycle کامل‌اند.
- CI رسمی GitHub، Windows، Python 3.12 و کل تست‌های مرورگری/UI برای **این نسخهٔ نهایی** اجرا نشده‌اند. نتایج کامل‌تر مرورگری و Python 3.12 در گزارش ترکیب قبلی برای این patch جدید قابل تعمیم قطعی نیستند.

## محدودیت‌های باقی‌مانده

- membership یک heuristic بر پایهٔ ردیف‌های ثبت‌شده و دارای entry مثبت در پنجره/timeframe/day انتخابی است، نه اثبات مستقل ترکیب کامل universe. «کامل» فقط به معنی داشتن حداقل ۳۷ نماد ثبت‌شده است. دستهٔ ناشناخته باید در تفسیر لحاظ شود.
- شرط قیمتِ یکسان در دو endpoint لزوماً نبود seam از نوع A→B→A را اثبات نمی‌کند؛ provenance همهٔ candleهای outcome تاریخی نیز اثبات نشده است. به‌ویژه برای تصمیم معاملاتی، خروجی‌ها را دادهٔ قطعی مسیر قیمت ندانید.
- شرط live/non-void این اصلاح مشخصاً بر audit 3c و جدول ۵ اعمال شده است؛ سایر بخش‌های تاریخی diagnostic را نباید بدون بررسی cohort، با همان عنوان تفسیر کرد.
- این تست‌ها روی fixture محلی‌اند، نه اثبات وضعیت واقعی production. mapping CoinGecko همچنان پیشنهادی و audit-first است؛ holdout و شرط شواهد مستقل پابرجاست.
- نسخه‌های فاز ۲ v4 و ترکیبی v2 پیش از این اصلاح‌اند و نباید جای نسخه‌های جدید استفاده شوند.

## فایل‌ها و SHA-256

- `nobi-phase2-draft-v5.patch`: `cf3a455b5dc06ddaf3e9859272b44e55288eec83e81afbc3df8c835cc7b8eca6`
- `nobi-npm-audit-fail-closed-v2.patch`، مستقل و بدون تغییر: `778f3e66a7827a1ce298b5904761c80b04237c9ee19095b985e1b2552e345d70`
- `nobi-combined-draft-v3.patch`: `0c62f42d899be17b78b534d34a76bd8efea7ac2c27cd1d7dd90ccfca7c797f03`

Patch ترکیبی از دو patch مستقل تشکیل شده است؛ آن را همراه patchهای مستقل روی همان پایه دوباره اعمال نکنید. برای PR و هر اقدام عملیاتی، بازبینی و تأیید صریح جداگانه لازم است.
