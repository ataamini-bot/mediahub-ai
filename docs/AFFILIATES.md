# همکاری در فروش | Affiliates

در چت خصوصی ربات، `/affiliates` یا **مدیریت ← 🤝 همکاری در فروش** را باز کنید.
مدیر اصلی به این قسمت دسترسی دارد. برای مدیر دیگر مجوز `affiliates.manage` را به نقش او بدهید؛
این مجوز شامل گزارش مالی و ثبت تسویه نیز هست.

۱. «افزودن بلاگر» را بزنید و نام و شناسهٔ عددی تلگرام بلاگر را وارد کنید. شناسه یکتا و ثابت است.
۲. درصد را بنویسید (مثلاً ۱۲٫۵)، سپس «فقط خرید اول»، «تعداد دلخواه» یا «همهٔ خریدها» را انتخاب کنید.
۳. شرایط را تأیید و لینک اختصاصی را از صفحهٔ بلاگر کپی کنید. لینک برای کاربر جدید است.
۴. پس از پرداخت دستی به بلاگر، در همین صفحه «ثبت تسویه» را برای ارز مربوطه تأیید کنید.
ربات پولی منتقل نمی‌کند. اگر خریدی بعد از پیش‌نمایش ثبت شود، سهم آن در مانده می‌ماند.

**مثال:** سقف ۵ یعنی برای هر نفر جداگانه خریدهای ۱ تا ۵؛ معرفی دو نفر با ۶ و ۲ خرید، جمعاً ۷ پورسانت دارد.
از مبلغ ۲۰۰٬۰۰۰ تومان پس از تخفیف با نرخ ۱۲٫۵٪، ۲۵٬۰۰۰ تومان ثبت می‌شود.

## Accounting and acceptance

- Link a new buyer only on the first successful registration through a private Telegram start link. Existing users, self-referrals, invalid codes and paused links are ignored. Reopening another link cannot replace a partner. The blogger receives no admin access.
- The active terms at approval apply to future purchases, including renewals, upgrades and internal credit checkouts. A balance adjustment, complimentary grant, pending order or rejected receipt does not count. All approved purchases count across currencies, even during a pause; editing or reactivating never resets that ordinal or changes previous earnings.
- Rates use integer basis points (0.01–100%). Round down per transaction to whole IRT or 0.0001 USDT. Sub-unit amounts earn zero. The currencies are never converted or added together.
- Manual settlements record the displayed outstanding balance in one currency. No payout integration. Reconcile external records before confirming, especially after restoring an older database or rolling back to a build without affiliate support.
- Acceptance on a disposable bot: create two partners with different caps; start with fresh test buyers, reopen the other link, reject a receipt, approve a discounted purchase and renew. Verify the cap per buyer, no duplicate awards, and separate balances. Never use real money to test.

## گزارش عملکرد هر بلاگر

در چت خصوصی، `/affiliates` ← نام بلاگر ← **📊 گزارش عملکرد**. ابتدا کل دوره می‌آید.
برای امروز، ۷ یا ۳۰ روز شامل امروز، یا بازهٔ دلخواه با دو تاریخ میلادی به وقت تهران فیلتر کنید؛
مثال: `2026-01-01 2026-01-31`. «اکسل همین بازه» خلاصه و روزهای دارای رویداد را نشان می‌دهد.

- عضویت یعنی ثبت‌نام جدید از لینک بلاگر. کلیک بدون Start و ورود مجدد کاربر قبلی شمرده نمی‌شود.
- نرخ تبدیل یعنی چند درصد از اعضای تازهٔ بازه تا پایان همان بازه خرید موفق داشتند. بدون عضو جدید، نرخ تعریف نمی‌شود.
- تعداد خریداران در کل بازه یکتا است. خرید مجدد یعنی خرید موفق دوم به بعد در کل سابقه؛ تمدید و ارتقا بر اساس نوع تغییر اشتراک‌اند.
- ناموفق فقط پرداخت ردشده است. رسید در انتظار، سفارش باز و سفارش لغوشده جدا هستند. خطایی که قبل از ثبت درخواست رخ داده قابل شمارش نیست.
- فروش، مبلغ نهایی همهٔ خریدهای تأییدشدهٔ کاربران معرفی‌شده حتی بعد از سقف یا در زمان توقف همکاری است. پورسانت فقط از مبالغ ثبت‌شده در دفتر پورسانت محاسبه می‌شود.
- درآمد تمدید و خرید با اعتبار ممکن است هم‌پوشانی داشته باشند. مبلغ بعد از کسر پورسانت به معنی سود خالص یا ماندهٔ تسویه نیست.

### Report semantics

Private admin: `/affiliates` → partner → **Performance report**. Both JSON and XLSX require
`affiliates.manage`. Reports contain aggregates only. Day boundaries are Tehran midnights, inclusive
of both chosen dates. The review timestamp determines approved and rejected sales; submission
time determines pending reviews. Open orders use creation time, cancellations use the last update.
These are current statuses, not a reconstruction of past pending states. Excel refreshes live data.
Distinct buyers are counted across currencies. First purchases are ranked over all approvals before
filtering by start date. Member conversion only includes people who joined and purchased in the range.
