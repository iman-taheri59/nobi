# اصلاح محلی یافته‌های بازبینی v6 — draft فاز ۲ v7

> یادداشت انتشار: این سند، گزارش تاریخی اجرای محلی است. مسیرهای `/home/user/` به workspace آن اجرا اشاره می‌کنند و لزوماً در checkout مخزن وجود ندارند. کد مربوط به آن در commit `a65264fbc7df4d5a897a2844c00defb4f112e4d7` روی شاخهٔ فاز ۲ قرار دارد؛ بازبینی مستقل بعدی را در کنار این سند ببینید.

## وضعیت و دامنه

پنج یافتهٔ بازبینی v6 در یک checkout موقت و مستقل از base `12a402a5b07714f8deda8d9a7a0f68bd8d31a45e` و patch ترکیبی v4 اصلاح شدند. خروجی قابل‌نگهداری patch است، نه checkout موقت؛ checkout و patchهای v6 حفظ شده‌اند. این گزارش تأیید آمادگی PR یا جایگزین بازبینی مستقل نیست. هیچ استراتژی، تنظیم عملیاتی، سرور، PR، merge یا deploy تغییر نکرد.

## اصلاحات

1. **پوشش arm:** A_live از تمام ردیف‌های eligible، live، non-void و positive-entry ساخته می‌شود، نه فقط ردیف‌های دارای `shadow_arms`. تعداد واجد/فاقد object مربوطه و برای هر arm مشاهده‌شده تعداد verdict معتبر، غایب و نامعتبر چاپ می‌شود. verdict ناموجود LONG یا NEUTRAL فرض نشده است. selected/present/missing outcome برای هر arm و k همچنان جدا چاپ می‌شود؛ A_live و shadow armها الزاماً cohort یکسانی ندارند. اگر نام arm در هیچ ردیفی ثبت نشده باشد، نام آن قابل کشف از داده نیست و برای آن شمار اختصاصی چاپ نمی‌شود.
2. **پنجره و snapshot:** `--last-hours` فقط یک‌بار محاسبه می‌شود؛ aggregate، بخش‌های قرارداد و timeline seam از یک تراکنش read-only SQLite استفاده می‌کنند. خطای بازگشتی زیرگزارش، exit غیرصفر ایجاد می‌کند. تست با ساعت مصنوعی و نیز درج هم‌زمان در WAL بعد از شروع snapshot انجام شد. توصیهٔ استفاده از کپی دیتابیس همچنان برقرار است.
3. **مخرج‌ها:** در Markdown هر سلول forward return و IC مربوطه n مخصوص خود را نشان می‌دهد؛ مقادیر ناموجود `—` هستند. JSON گزارش shadow برای هر arm فیلد `ic_n` را افزوده است. شمار selected LONG جای n بازده را نمی‌گیرد. در pump این اصلاح برای baseline، bucket، rule و بخش‌های قرارداد اعمال شده است.
4. **NULL بدون برخورد:** شمار کیفیت قرارداد به فهرست `{contract, count}` تغییر کرد تا SQL NULL از هر رشتهٔ واقعی از جمله `"<NULL>"` جدا بماند. diagnostic از برچسب JSON استفاده می‌کند. **سازگاری:** مصرف‌کنندگان JSON باید تغییر نوع `price_contract_quality.contracts_before_filter` از object به list را لحاظ کنند.
5. **سیاست endpoint محافظه‌کارانه:** در diagnostic، endpoint بازده باید positive-entry، live و non-void باشد؛ برچسب‌های void/non-live و حتی قیمت صفر همچنان برای تشخیص seam مشاهده‌شده به کار می‌روند. این تصمیم فقط برای endpoint است: بخش‌های تاریخی diagnostic همچنان ممکن است anchor غیر-liveِ non-void داشته باشند، و provenance واقعی قیمت را اثبات نمی‌کند. Shadow و pump از قبل endpoint را از ردیف‌های live/non-void بار می‌کردند.

## آزمون‌ها و حدود آن‌ها

- شش تست اولیهٔ بازتولید، پیش از اصلاح همگی شکست خوردند؛ بعد از اصلاح و افزودن آزمون‌های snapshot، propagation خطا و تمایز شروط endpoint، **۵۶ تست منتخب موفق** شدند.
- Python 3.13.18 با requirements-dev پین‌شده در venv موقت دارای دسترسی به system-site-packages: `python -m pytest -q server/tests`، **۲۰۶۱ موفق، صفر skip، یک هشدار deprecation مربوط به Starlette**. اجرای نخست پس از افزودن تست به علت یک هشدار lint در تست جدید یک failure داشت؛ lint رفع و مجموعهٔ کامل دوباره اجرا شد.
- Ruff موفق؛ mypy در اجرای نهایی **۱۹۶ فایل بدون خطا**؛ pip-audit روی requirements گزارش «No known vulnerabilities found» داد. اجرای اولیهٔ هم‌زمان mypy به محدودیت منابع خورد و یک اجرای بعدی internal error داد؛ اجرای مجدد جداگانه موفق شد. این نتایج معادل CI رسمی Python 3.12 نیستند.
- Node 20.20.2: تست‌های `test:lock`، `test:js` و `test:intrabar` موفق. Node 24، lint کامل JS، suite مرورگر، Windows و CI رسمی در این نوبت اجرا نشدند؛ آن‌ها را سبز فرض نکنید. برای v6 در نوبت قبلی Node 24 و Python 3.12 آزموده شده بودند، نه برای patch جدید.
- روی دو clone تمیز مستقل، هم patch ترکیبی و هم دو patch مستقل با `git apply --check` و سپس apply موفق شدند؛ هر ۱۵ فایل تغییرکرده با یکدیگر و checkout اصلاح‌شده از نظر محتوا و بیت اجرایی برابر بودند. روی clone ترکیبی **۱۷ تست بازبینی v6/v7 موفق** شدند. لاگ‌های تست در `/home/user/v7-validation/` هستند.

## فایل‌ها و نحوهٔ انتخاب

همه بر همان base بالا اعمال می‌شوند. یکی از دو مسیر زیر را انتخاب کنید، نه هر دو:

- فقط فاز ۲: `/home/user/nobi-phase2-draft-v7.patch` — SHA-256 `449091e8c132f63c6989b2fc4ec32335f7127a7280f09aebe08d13fcc6e12372`. در صورت نیاز به gate امنیتی، patch مستقل `/home/user/nobi-npm-audit-fail-closed-v2.patch` را جداگانه بعد از check اعمال کنید.
- فاز ۲ **به‌همراه** gate امنیتی: `/home/user/nobi-combined-draft-v5.patch` — SHA-256 `5042af04a87583d305be192433d94968af4a8399c0ea338ba952388b25a556d0`. این فایل شامل هر دو است؛ patch مستقل‌ها را دوباره روی آن اعمال نکنید.

محدودیت‌های قبلی باقی‌اند: seam فقط transitionهای ثبت‌شده را می‌بیند؛ provenance کندل outcome تاریخی اثبات نمی‌شود؛ membership و depth محدودیت‌های ثبت‌شده در checklist را دارند. benchmark روی journal بزرگ یا تعداد contract زیاد انجام نشده است. گام بعدی پیشنهادی بازبینی مستقل v7 است؛ PR نیازمند تأیید جداگانه است.
