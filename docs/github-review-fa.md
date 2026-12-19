# مرور نمونه‌سورس‌های ربات فروش VPN

این یادداشت برای انتخاب الگوی قابلیت نوشته شده است، نه تأیید امنیت پروژه‌های ثالث. README هر پروژه فقط ادعای نگه‌دارنده را نشان می‌دهد؛ بررسی کامل یعنی مرور همه مسیرهای پرداخت، احراز هویت، نگه‌داری token، API پنل، نصب، به‌روزرسانی، migration و لاگ و سپس اجرای امن در محیط آزمایش. این پروژه‌های ثالث اینجا اجرا نشده‌اند.

## نمونه‌های مرورشده

| پروژه | چیزی که از سورس/مستنداتش برای الگوی محصول بررسی شد | ملاحظه امنیتی/عملی |
|---|---|---|
| [Mirza](https://github.com/mahdiMGF2/mirzabot) | الگوی فروش، مدیریت محصولات/کاربران و خودکارسازی پنل | قبل از استفاده، نسخه Python و API پنل را با سرور واقعی تطبیق دهید؛ از روی README نمی‌توان نحوه محافظت از secretها یا اعتبارسنجی همه مسیرها را تأیید کرد. |
| [WizWiz XUI Timebot](https://github.com/wizwizdev/wizwizxui-timebot) | گردش خرید/تمدید، مدیریت زمان/حجم و اتصال پنل XUI | تمرکز بر XUI یعنی APIهای 3x-ui نسل‌های دیگر را نباید سازگار فرض کرد؛ token و دستورهای مدیریت را در deployment جداگانه وارسی کنید. |
| [ZanborPanel](https://github.com/ZanborPanel/ZanborPanel) | امکانات فروش و مدیریت پنل چندخدمتی | مسیرهای نصب و به‌روزرسانی، سطح دسترسی بات، نگه‌داری تنظیمات و اعتبارسنجی callbackها باید در نسخه انتخابی خوانده شوند. |
| [Shopvpn](https://github.com/mehdirafatpanah/Shopvpn) | محصول/انبار، سفارش و فروش کانفیگ | قبل از migration، رمزگذاری پایگاه داده و backup/restore را بررسی کنید؛ نگه‌داری کانفیگ به‌صورت متن روشن ریسک افشای مستقیم دارد. |
| [ConfigFlow](https://github.com/Emadhabibnia1385/ConfigFlow) | گردش سفارش و اتصال اجزای فروش/تحویل | worker و تنظیمات deployment را جدا از متن README مرور کنید؛ هر token یا اطلاعات نمونه را secret واقعی تلقی نکنید و در صورت وجود مقدار پیش‌فرض فوراً عوض کنید. |
| [PowerPS](https://github.com/rezahajrahimi/powerps-core) | پیاده‌سازی/مدیریت سرویس‌های VPN | مجوز دسترسی و روش ارتباط با پنل را مطابق نسخه جاری بررسی کنید؛ ذخیره DB و log می‌تواند اطلاعات دسترسی را افشا کند. |

لینک‌ها برای بازبینی سورس و ادعاهای feature هستند؛ پروژه‌ها ممکن است تغییر کنند یا حذف شوند. از اجرای اسکریپت نصب ناشناس، مخصوصاً الگوی دانلود و اجرای مستقیم shell، روی سرور فروش واقعی خودداری کنید تا محتوای دقیق اسکریپت، مجوزها، تغییرات firewall و دسترسی فایل را خوانده باشید.

## مرور تکمیلی قابلیت‌ها و مجوزها — ۲۰۲۶-۱۲-۱۸

این بخش، README و فایل‌های قابل‌مشاهدهٔ چند مخزن را برای انتخاب قابلیت مرور می‌کند؛ بررسی امنیتی کامل، اجرای کد ثالث یا آزمون نفوذ نیست. از مخزن‌های زیر کدی کپی نشده است.

| پروژه | نکتهٔ قابل استفاده در طراحی | مجوز و محدودیت مرور |
|---|---|---|
| [Mirza](https://github.com/mahdiMGF2/mirzabot) | README امکانات Mini App، وب‌پنل، نمایندگی، پرداخت و قفل کانال را ادعا می‌کند؛ این‌ها به‌عنوان قابلیت‌های موردنیاز وارد نقشهٔ راه شدند. | مخزن AGPL-3.0 اعلام می‌کند؛ استفاده یا اقتباس از کد می‌تواند تعهدات انتشار متناظر ایجاد کند. فقط ادعاهای README و فایل مجوز مرور شد، نه همهٔ مسیرهای امنیتی. |
| [WizWiz XUI Timebot](https://github.com/wizwizdev/wizwizxui-timebot) | گردش فروش/تمدید و مدیریت سرویس‌های XUI برای مقایسهٔ محصول مفید است. | مجوز MIT در مخزن دیده می‌شود. نصب‌کنندهٔ قدیمی شامل دانلود و اجرای مستقیم shell است؛ این الگو در نصب‌گر این پروژه استفاده نمی‌شود. تطبیق نسخهٔ API لازم است. |
| [ZanborPanel](https://github.com/ZanborPanel/ZanborPanel) | برای فهرست قابلیت‌های پنل و تجربهٔ مدیریت فروش بررسی شد. | در صفحهٔ بررسی‌شده مجوز قابل‌تأییدی پیدا نشد؛ بنابراین کد آن نباید بازاستفاده شود مگر مجوز نسخهٔ دقیق روشن شود. README به‌تنهایی اثبات امنیت نیست. |
| [ConfigFlow](https://github.com/Emadhabibnia1385/ConfigFlow) | رویکرد موجودی‌محور و فروش کنترل‌شدهٔ کانفیگ برای محصول انباری قابل مقایسه است. | MIT اعلام شده؛ پیش از اقتباس باید وابستگی‌ها و فایل‌های نصب همان revision بررسی شوند. |
| [Zankode VPN Bot](https://github.com/zankode/zankode-telegram-vpn-bot) | کیف پول داخلی، معرفی کاربر، پشتیبانی و ابزارهای مدیر ایده‌هایی برای فازهای بعدی هستند. | MIT اعلام شده؛ ادعای README به معنی تأیید امنیت یا سازگاری پنل نیست. |
| [BananaBot](https://github.com/mazyarzohdi/BananaBot) | README ترکیب پنل 3x-ui، Mini App، درگاه و نمایندگی را معرفی می‌کند؛ برای مقایسهٔ دامنهٔ محصول استفاده شد. | بررسی محدود به صفحهٔ عمومی مخزن بود؛ مجوز و امنیت نسخهٔ انتخابی باید جداگانه بازبینی شود. |

### درگاه بله و Mini App

- مستند رسمی بله روش‌های کیف‌پولی `sendInvoice` و `createInvoiceLink` را توضیح می‌دهد. تأیید پرداخت باید از update پرداخت موفق و تطبیق payload/مبلغ انجام شود؛ پاسخ مرحلهٔ پیش‌پرداخت به‌تنهایی رسید قطعی نیست. این API به بازوی بله و اعتبارنامهٔ خودش نیاز دارد و با توکن ربات تلگرام یکی نیست. [مستند رسمی API بله](https://docs.bale.ai/)
- اعتبار `Telegram.WebApp.initData` باید در سرور با روش رسمی تلگرام بررسی شود؛ `initDataUnsafe` ورودی قابل‌اعتماد برای ورود یا سفارش نیست. [مستند رسمی Mini Apps تلگرام](https://core.telegram.org/bots/webapps)
- برای قفل کانال، `getChatMember` باید با دسترسی مناسب ربات به کانال اجرا شود؛ مدیر بودن ربات شرط تضمین‌شده برای بررسی عضویت دیگر کاربران است. [مستند رسمی Bot API](https://core.telegram.org/bots/api#getchatmember)

این مستندات صرفاً مبنای طراحی‌اند؛ درگاه واقعی، حساب پذیرنده، نسخهٔ پنل Rebecca و دامنه/گواهی هنوز به محیط این پروژه وصل نشده‌اند. نسخه‌های Rebecca و قرارداد API آنها در مخزن رسمی منتشر می‌شوند؛ پیش از هر اتصال، نسخهٔ پنل و OpenAPI همان سرور را ثبت کنید. [نسخه‌ها و تغییرات Rebecca](https://github.com/rebeccapanel/Rebecca/releases).

## منابع اولیه پنل‌ها و API تلگرام

- [Telegram Bot API: setWebhook](https://core.telegram.org/bots/api#setwebhook) و [راهنمای webhook تلگرام](https://core.telegram.org/bots/webhooks): webhook عمومی باید HTTPS باشد؛ پورت‌های اعلام‌شده توسط تلگرام 443، 80، 88 و 8443 هستند. Polling با `getUpdates` به listener ورودی احتیاج ندارد.
- [راهنمای رسمی aiogram برای webhook و reverse proxy](https://docs.aiogram.dev/en/dev-3.x/dispatcher/webhook.html): نمونه اجرای listener محلی پشت reverse proxy.
- [Marzban: مسیر ایجاد کاربر](https://github.com/Gozargah/Marzban/blob/master/app/routers/user.py).
- [Marzneshin: مسیرهای admin](https://github.com/marzneshin/marzneshin/blob/master/app/routes/admin.py)، [user](https://github.com/marzneshin/marzneshin/blob/master/app/routes/user.py) و [مدل کاربر](https://github.com/marzneshin/marzneshin/blob/master/app/models/user.py).
- [PasarGuard: API کاربر](https://github.com/PasarGuard/panel/blob/main/app/routers/user.py) و [اعلان تغییر APIهای شناسه کاربر](https://github.com/PasarGuard/panel/discussions/457). تغییر نسخه v5 دلیل قابل‌توجهی برای قابل‌تنظیم‌بودن `get_user_path` است.
- [3x-ui: endpointهای API](https://github.com/MHSanaei/3x-ui/blob/main/frontend/src/pages/api-docs/endpoints.ts) و [معماری](https://github.com/MHSanaei/3x-ui/blob/main/docs/architecture.md). APIهای major نسخه 2 و 3 را یکسان فرض نکنید.
- [راهنمای رسمی API نسخه 2 Hiddify](https://hiddify.com/manager/contribution/How-to-use-API-in-HiddifyManager-project/): مسیر admin proxy و API Key در هر نصب مشخص می‌شوند و endpoint/فیلدها ممکن است با انتشار نسخه تغییر کنند؛ مستندات API خود پنل مرجع نهایی است.
- [Rebecca](https://github.com/rebeccapanel/Rebecca): مخزن رسمی API را با handlerها و مستند OpenAPI نگه می‌دارد؛ مسیرهای مدیریت کاربر، سرویس و اشتراک بخشی از قرارداد پنل‌اند. در این ربات adapter عمومی REST قابل‌تنظیم است، چون نسخهٔ دقیق و schema محیط مشتری معلوم نیست؛ مسیر، احراز هویت، بدنه و فیلد لینک باید از OpenAPI همان نصب برداشته شود. این adapter را نباید اتصال آماده به تمام نسخه‌های Rebecca معرفی کرد. [مستند ساختار API در مخزن رسمی](https://github.com/rebeccapanel/Rebecca/blob/master/internal/app/api/README.md).

## تصمیم‌های امنیتی پیاده‌سازی این ربات

- سرویس را پیش از تأیید دستی رسید نمی‌سازد و وضعیت سفارش فقط پس از ساخت موفق سرویس/دریافت لینک، `paid` می‌شود.
- لینک سفارش و رسید رمز می‌شوند؛ مدیر با فهرست شناسه‌های عددی allowlist می‌شود.
- URL پایه پنل HTTPS می‌خواهد؛ درخواست‌ها redirect نمی‌شوند و TLS verification خاموش نشده است.
- پاسخ خطا و credentialها به کاربر تلگرام یا log داده نمی‌شوند؛ خطا برای مدیر یک کد محدود و غیرحساس دارد.
- Polling پیش‌فرض است تا برای دریافت پیام تلگرام پورت عمومی دیگری باز نشود. در webhook نیز bind محلی از public URL جداست و مسیر با secret token محافظت می‌شود.

این تصمیم‌ها کنترل‌های پایه‌اند، نه تضمین مصونیت. ریسک‌های باقیمانده شامل نسخه‌های ناهمگون API پنل، رفتار ناقص endpoint جست‌وجو برای retry، پیکربندی اشتباه webhook/reverse proxy، دسترسی سیستم‌عامل به فایل `.env`/SQLite و نبود تست سازگاری end-to-end با پنل کاربر است.
