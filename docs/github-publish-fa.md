# انتشار امن پروژه در GitHub

## پیش از انتشار

1. در GitHub یک repository بسازید. برای اولین انتشار، `Private` انتخاب امن‌تری است تا سورس و نمونهٔ تنظیمات را بازبینی کنید.
2. این پروژه به Python 3.11 یا جدیدتر، وابستگی‌های `requirements.txt` و اجرای فرایند دائمی نیاز دارد. آن را به‌عنوان برنامهٔ PHP-only یا سایت استاتیک معرفی نکنید.
3. فایل `.env.example` نمونهٔ تنظیمات است. `.env` واقعی، فایل‌های `.env.*` دیگر، دیتابیس‌ها، پوشهٔ `data/`، توکن‌ها، کلیدها و گواهی TLS را منتشر نکنید. `.gitignore` این فایل‌ها را فیلتر می‌کند؛ پیش از commit فهرست را بازبینی کنید.
4. این مخزن در حال حاضر `LICENSE` ندارد. اگر repository عمومی است، مجوز مناسب را خودتان انتخاب و اضافه کنید؛ در غیر این صورت دیگران مجوز استفاده/تغییر کد ندارند.

## انتشار با Git در ویندوز، macOS یا Linux

از پوشهٔ پروژه در ترمینال اجرا کنید و نشانی را با repository خودتان عوض کنید:

```bash
git init
git add .
git status --short
git diff --cached --name-only
```

در فهرست بالا مطمئن شوید `.env`، فایل پایگاه داده، کلید خصوصی، گواهی و دادهٔ واقعی دیده نمی‌شود. سپس:

```bash
git commit -m "Prepare VPN shop bot"
git branch -M main
git remote add origin https://github.com/USERNAME/REPOSITORY.git
git push -u origin main
```

اگر برای همین پوشه remote از قبل تعریف شده، قبل از `git remote add` با `git remote -v` بررسی‌اش کنید؛ remote را فقط وقتی عوض کنید که مقصد را می‌شناسید.

## پیش از اجرای برنامه

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover -s tests
```

در Windows PowerShell، فعال‌سازی محیط مجازی با `.venv\\Scripts\\Activate.ps1` انجام می‌شود. نصب وابستگی‌ها برای اجرای تست دیتابیس، از جمله `aiosqlite`، لازم است.

بعد از انتشار، اگر هر توکن یا کلید واقعی به مخزن راه پیدا کرد، آن را افشاشده فرض کنید و از سرویس صادرکننده باطل/تعویض کنید؛ حذف فایل در commit بعدی، مقدار ثبت‌شده در تاریخچه را پاک نمی‌کند.
