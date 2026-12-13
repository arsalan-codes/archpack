# ArchPack

> تبدیل بسته‌های `.deb` و `.rpm` به بسته‌های بومی و قابل نصب Arch Linux — با رابط گرافیکی مدرن.

ArchPack یک `.deb` یا `.rpm` را می‌گیرد، ساختار فایل‌ها را برای Arch بازنویسی می‌کند،
وابستگی‌های کتابخانه‌ای را از روی **soname** در دیتابیس pacman حل می‌کند،
اسکریپت‌های نگهداری Debian/RPM را فقط *تحلیل* می‌کند (هرگز اجرا نمی‌کند) و در نهایت
یک بستهٔ استاندارد `.pkg.tar.zst` با `.PKGINFO` نسخه ۲ و `.MTREE` می‌سازد.

```
.deb / .rpm  →  تحلیل  →  نرمال‌سازی مسیرها  →  حل وابستگی  →  بسته‌بندی zstd  →  pacman -U
```

---

## امکانات

- **رابط گرافیکی مدرن GTK4 / libadwaita** با نوار کناری (Sidebar)، Drop Zone گرادیانی،
  کارت‌های امتیاز/متریک، نوار پیشرفت مرحله‌ای، حالت‌های خالی و صفحهٔ نتیجهٔ بازطراحی‌شده.
  طراحی با رنگ‌های سیستمی، از حالت روشن/تیره پشتیبانی می‌کند و روی عرض کم به‌صورت
  خودکار جمع می‌شود.
- **رابط دوزبانهٔ فارسی/انگلیسی** با تغییر زبان از تنظیمات یا منوی هدر. چیدمان و
  جهت متن‌ها به‌صورت خودکار جابه‌جا می‌شود: فارسی RTL با متن راست‌چین و انگلیسی
  LTR با متن چپ‌چین؛ مسیرها، نسخه‌ها، جست‌وجوی AUR و لاگ‌ها همیشه LTR می‌مانند.
  CLI نیز با `archpack --lang en` یا تنظیم ذخیره‌شده انگلیسی می‌شود.
- **پشتیبانی از RPM** (Fedora / openSUSE / RHEL و مشتقات):
  خواندن مستقیم هدر باینری RPM و payload از نوع cpio با فشرده‌سازی
  gzip/xz/bzip2/zstd، نگاشت قابلیت‌های RPM مثل
  `libfoo.so.1(GLIBC_2.34)(64bit)` به soname یا بستهٔ Arch، و
  تبدیل اسکریپت‌های RPM به گزارش قابل‌بررسی (بدون اجرا).
- **حل وابستگی دقیق**:
  1. `DT_NEEDED` هر فایل ELF با `provides`های soname (`libgtk-3.so=0-64`) تطبیق داده می‌شود.
  2. مالکیت فایل از دیتابیس محلی pacman و جدول نگاشت Debian → Arch به‌عنوان fallback.
  3. وابستگی‌های باقی‌مانده با **متادیتای رسمی AUR** (آرشیو ۱۵ مگابایتی، کش‌شده و آفلاین) resolve می‌شوند.
  4. اگر کتابخانه هیچ‌جا نبود، می‌توانید `.deb` کتابخانه را بدهید تا فقط همان `.so`ها
     داخل بسته (در `/opt/<pkg>/lib`) قرار بگیرند و `RUNPATH` با `patchelf` اصلاح شود.
- **اسکریپت نصب هوشمند**: وابستگی‌های ریپو و AUR + بستهٔ تبدیل‌شده در یک اسکریپت
  قابل‌بازبینی تولید می‌شود؛ در GUI داخل ترمینال داخلی ArchPack اجرا می‌شود
  تا `sudo` و build مربوط به AUR به‌درستی کار کند.
- **بدون نیاز به root** برای تبدیل. نصب نهایی اختیاری و با `pkexec` انجام می‌شود.
- **امنیت**: اسکریپت‌های `preinst/postinst/prerm/postrm` اجرا نمی‌شوند؛ فقط عملیات
  whitelist شده (symlink، mkdir، chmod، cp/mv داخل staging) به فایل‌های بسته
  تبدیل می‌شوند. عملیات مخرب مثل `rm -rf /home/*` بلاک و گزارش می‌شود.
- **Arch-native کردن بسته**:
  - `/bin`, `/sbin`, `/usr/sbin` → `/usr/bin`
  - `/lib`, `/lib64`, `/usr/lib/<triplet>` → `/usr/lib`
  - حذف `*.la`، متادیتای dpkg و `ld.so.conf`های multiarch
  - انتقال `copyright` به `/usr/share/licenses/<pkg>/`
  - اصلاح `Exec=` در فایل‌های `.desktop`
  - پاک‌سازی `RUNPATH`های مسیر build با `patchelf`
  - `conffiles` → `backup` در `.PKGINFO`
- **اعتبارسنجی**:
  - `namcap`
  - تداخل فایل با بسته‌های نصب‌شده
  - بررسی نسخهٔ نمادهای `GLIBC_*` / `GLIBCXX_*` / `CXXABI_*`
  - بررسی وابستگی‌های نصب‌نشده
  - هشدار در صورت وجود بستهٔ هم‌نام در مخازن رسمی
- **امتیاز سازگاری ۰–۱۰۰** با Breakdown شفاف و دلیل هر کسر.
- **کتابخانهٔ بسته‌ها**: هر بستهٔ تبدیل‌شده با نسخهٔ اصلی (Debian/RPM)، فرمت، فایل خروجی، وضعیت نصب،
  امتیاز سازگاری و کتابخانه‌های vendored ثبت می‌شود و در صفحهٔ «کتابخانه» با
  جست‌وجو، جزئیات، نصب، نصب دوباره و حذف مدیریت می‌شود.
- **مدیریت AUR و مخازن**: جست‌وجوی هم‌زمان مخازن رسمی و بیش از ۱۲۹هزار بستهٔ AUR،
  به‌روزرسانی فهرست با یک کلیک، نصب با `yay`/`paru`، و نمایش بسته‌های رسمی قابل
  به‌روزرسانی (`pacman -Qu`) در کنار بسته‌های خارج از مخازن در «نصب‌شده‌ها».
- **مدیریت مخازن با Aprepo**: موتور داخلی ArchPack برای دریافت وضعیت آینه‌ها،
  فیلتر کشور/پروتکل/تازگی، تست سرعت واقعی، رتبه‌بندی و نوشتن `mirrorlist`؛
  به‌همراه انتخاب دستی، ویرایش مستقیم، پشتیبان‌گیری و بازگردانی.
- **به‌روزرسانی فهرست مخازن رسمی**: دریافت تازهٔ پایگاه‌داده‌های `core`/`extra`/`multilib`
  با `pacman -Sy` از صفحهٔ «به‌روزرسانی سیستم» یا CLI، بدون ارتقای بسته‌های
  نصب‌شده؛ سپس فهرست بسته‌های رسمی قابل به‌روزرسانی در همان صفحه (با جست‌وجو و کلید
  «به‌روزرسانی همه») و بالای «نصب‌شده‌ها» نمایش داده می‌شود.
- **بررسی به‌روزرسانی**: هنگام باز شدن برنامه و به‌صورت دوره‌ای، نسخهٔ نصب‌شده با
  مخازن، AUR و فایل‌های `.deb` جدید در پوشه‌های پایش مقایسه می‌شود. نتیجه در
  کتابخانه (بج «به‌روزرسانی») و در Tray نشان داده می‌شود.
- **مقایسهٔ نسخه‌ها**: برای هر `.deb` وجود نسخهٔ رسمی و AUR بررسی و با مقایسهٔ
  نسخه پیشنهاد می‌شود کدام نسخه نصب شود (مخزن، AUR یا فایل تبدیل‌شده).
- **سرویس Tray همیشه‌فعال**: آیکون systray با منوی وضعیت، بررسی به‌روزرسانی،
  باز کردن صفحه‌های برنامه، اعلان دسکتاپ و اجرای خودکار هنگام ورود به سیستم.
  سرویس از طریق D-Bus (`io.github.archpack.ArchPack.Service`) قابل کنترل است.
  گزینهٔ «خروج از ArchPack» در منوی Tray هم پنجره‌های باز برنامه و هم خود سرویس
  را می‌بندد؛ توقف سرویس با `archpack service stop` پنجره‌های GUI را باز نگه
  می‌دارد.
- **ترمینال داخلی**: نصب و حذف بسته‌ها با `pacman`/`yay`/`paru` داخل خود
  ArchPack، بدون پنجرهٔ ترمینال بیرونی. در حالت «نصب بی‌صدا» دستورها با
  `--noconfirm` و یک بار تأیید polkit اجرا می‌شوند و خروجی فقط هنگام خطا یا
  برای AUR نمایش داده می‌شود.
- **CLI و GUI** با هستهٔ مشترک؛ مناسب استفادهٔ خودکار و اسکریپت.

---

## نصب و اجرا

### از سورس (توسعه)

```bash
# پیش‌نیازها (Arch)
sudo pacman -S python python-gobject gtk4 libadwaita gtk3 \
               libayatana-appindicator libnotify vte4 python-pyelftools pyalpm \
               libarchive zstd namcap patchelf

git clone https://github.com/arsalan-codes/archpack.git && cd archpack

# CLI
PYTHONPATH=src python3 -m archpack --help

# GUI
PYTHONPATH=src python3 -m archpack gui

# سرویس Tray (در پس‌زمینه)
PYTHONPATH=src python3 -m archpack service start
```

### از GitHub Releases

آخرین بستهٔ آماده را از صفحهٔ
[Releases](https://github.com/arsalan-codes/archpack/releases) دانلود و نصب کنید:

```bash
sudo pacman -U archpack-1.0.6-1-any.pkg.tar.zst
archpack-gui        # رابط گرافیکی
archpack --help     # خط فرمان
archpack-service    # سرویس Tray (یا archpack service start)
```

### ساخت بستهٔ نصبی از خود پروژه

با موتور خود ArchPack و بدون نیاز به setuptools می‌توانید یک `.pkg.tar.zst`
کامل از پروژه بسازید:

```bash
PYTHONPATH=src python3 packaging/build_local.py
sudo pacman -U dist/archpack-1.0.6-1-any.pkg.tar.zst
```

این بسته `/usr/bin/archpack`، `/usr/bin/archpack-gui`، فایل desktop، آیکون و
AppStream را نصب می‌کند و ArchPack در منوی برنامه‌ها هم ظاهر می‌شود.

---

## استفاده

### خط فرمان

```bash
# تحلیل بدون ساخت
archpack inspect path/to/app.deb

# تبدیل Debian
archpack convert path/to/app.deb -o ~/archpack-out

# تبدیل RPM (Fedora/openSUSE/…)
archpack convert path/to/app.rpm -o ~/archpack-out

# با نام دلخواه (مثلاً وقتی بستهٔ هم‌نام در مخازن وجود دارد)
archpack convert app.deb --name app-desktop-deb

# فشرده‌سازی حداکثری
archpack convert app.deb -l 19

# بدون جستجوی AUR (فقط مخازن رسمی)
archpack convert app.deb --no-aur

# کتابخانه‌های حل‌نشده را از یک .deb دیگر داخل بسته بگذار
archpack convert hiddify.deb --vendor ~/Downloads/libayatana-ido3-0.4-0_amd64.deb

# همان کار، اما دانلود خودکار از مخزن Debian
archpack convert hiddify.deb \
  --vendor-url https://deb.debian.org/debian/pool/main/a/ayatana-ido/libayatana-ido3-0.4-0_0.10.4-1.1_amd64.deb

# تبدیل و نصب در یک مرحله (اسکریپت وابستگی‌ها را هم نصب می‌کند)
archpack convert app.deb --install

# --- AUR ---------------------------------------------------------------
archpack aur update                 # دانلود/به‌روزرسانی آرشیو متادیتای AUR
archpack aur search hiddify         # جست‌وجو در AUR
archpack aur info hiddify-desktop-bin

# --- کتابخانه ----------------------------------------------------------
archpack library list               # بسته‌های تبدیل‌شده + وضعیت نصب و آپدیت
archpack library add ~/archpack-out  # وارد کردن بسته‌های ساخته‌شدهٔ قبلی
archpack library check              # بررسی به‌روزرسانی بسته‌ها
archpack library remove hiddify     # حذف از کتابخانه (فایل نصب‌شده دست‌نخورده)

# --- به‌روزرسانی -------------------------------------------------------
archpack repos sync                 # دریافت تازهٔ فهرست مخازن رسمی (pacman -Sy) + نمایش قابل‌به‌روزرسانی‌ها
archpack repos list                 # فقط نمایش بسته‌های رسمی قابل به‌روزرسانی (pacman -Qu)
archpack updates                    # بسته‌های رسمی قابل به‌روزرسانی + بررسی کتابخانه/AUR/deb
archpack updates --json             # خروجی ماشین‌خوان
archpack updates --refresh          # دانلود فهرست تازهٔ AUR قبل از بررسی

# --- سرویس Tray --------------------------------------------------------
archpack service start|stop|restart|status
archpack service enable             # اجرای خودکار در ورود به سیستم
archpack service disable
archpack service logs
```

### رابط گرافیکی

پنجرهٔ اصلی هفت صفحه دارد که از نوار کناری یا میانبرها انتخاب می‌شوند:

| صفحه | میانبر | کار |
|---|---|---|
| تبدیل | — | رها کردن `.deb`/`.rpm`، تحلیل، ساخت و نصب |
| کتابخانه | `Ctrl+L` | بسته‌های تبدیل‌شده، وضعیت نصب/آپدیت، حذف و نصب دوباره |
| به‌روزرسانی سیستم | `Ctrl+Shift+U` | فهرست بسته‌های رسمی قابل به‌روزرسانی، همگام‌سازی فهرست و ارتقای همه با `pacman -Syu` |
| AUR | `Ctrl+U` | جست‌وجوی مخازن و AUR، نصب، مدیریت بسته‌های نصب‌شده |
| مخازن | `Ctrl+M` | انتخاب آینه‌ها با Aprepo و ویرایش mirrorlist |
| ترمینال | `Ctrl+T` | اجرای pacman/yay و دستورات دلخواه داخل ArchPack |
| تنظیمات | `Ctrl+,` | خروجی، فشرده‌سازی، AUR، به‌روزرسانی، Tray |

1. فایل `.deb` یا `.rpm` را روی پنجره رها کنید (یا `Ctrl+O`).
2. صفحهٔ تحلیل: مشخصات، امتیاز سازگاری، وابستگی‌ها، **نسخه‌های جایگزین**،
   اسکریپت‌ها و فایل‌ها.
3. «تبدیل به بستهٔ Arch» را بزنید.
4. در صفحهٔ نتیجه: «نصب با pacman»، «نمایش در پوشه» یا بستهٔ دیگر.
   بسته به‌صورت خودکار در کتابخانه ثبت می‌شود.
5. در کتابخانه، آپدیت‌های موجود با بج نمایش داده می‌شوند؛ دکمهٔ «به‌روزرسانی»
   نسخهٔ جدید را از مخزن/AUR نصب می‌کند یا فایل `.deb` جدیدتر را برای تبدیل باز می‌کند.

### زبان و چیدمان

- زبان را می‌توانید از **تنظیمات ← عمومی ← زبان برنامه** یا منوی سه‌خط هدر عوض کنید.
- تغییر زبان فوراً پنجره را بازسازی می‌کند و در `~/.config/archpack/config.json`
  ذخیره می‌شود.
- فارسی: چیدمان RTL، نوار کناری راست، متن راست‌چین.
  انگلیسی: چیدمان LTR، نوار کناری چپ، متن چپ‌چین.
- بلوک‌های فنی (مسیر فایل، نام بسته، نسخه، SHA، خروجی لاگ، نتایج جست‌وجو و
  دستورات) در هر دو زبان LTR و چپ‌چین هستند.
- برای اجرای یک‌بارهٔ CLI با زبان انگلیسی:

```bash
archpack --lang en inspect app.deb
```

### Tray و سرویس

- آیکون ArchPack در systray وضعیت آپدیت‌ها، میانبر باز کردن صفحه‌ها، بررسی فوری،
  به‌روزرسانی فهرست AUR، تنظیم اعلان و اجرای خودکار را دارد.
- سرویس در پس‌زمینه هر `update_interval` (پیش‌فرض ۱ ساعت) بررسی می‌کند و در صورت
  وجود نسخهٔ جدید اعلان دسکتاپ می‌دهد.
- آیکون Tray تا زمانی که ArchPack اجرا می‌شود همیشه فعال است و در صورت بسته‌شدن
  ناخواستهٔ سرویس، توسط GUI دوباره راه‌اندازی می‌شود.
- در اولین اجرا، اجرای خودکار سرویس فعال می‌شود؛ از صفحهٔ تنظیمات یا منوی Tray
  می‌توانید فقط «اجرای خودکار هنگام ورود» را خاموش کنید.
- فایل autostart: `~/.config/autostart/archpack-service.desktop`
- گزارش سرویس: `~/.cache/archpack/service.log`

---

## چگونه کار می‌کند

| مرحله | جزئیات |
|---|---|
| باز کردن | Debian: پارس مستقیم فرمت `ar`؛ RPM: هدر باینری + payload cpio. تشخیص فشرده‌سازی با magic bytes، جلوگیری از path traversal و bomb |
| RPM | خواندن تگ‌های هدر (نام/نسخه/لایسنس/فایل‌ها/قابلیت‌ها)، استخراج cpio با پشتیبانی hardlink/symlink، نگاشت معماری (`noarch`→`any`) |
| متادیتا | پارس deb822، تبدیل نسخه (`epoch` / `pkgrel`)، نرمال‌سازی نام، نگاشت معماری (`amd64`→`x86_64`) |
| استخراج | استخراج امن؛ رد device/fifo، حفظ symlink/hardlink و mode |
| نرمال‌سازی | انتقال مسیرها به ساختار Arch، ادغام multiarch، لایسنس، `.desktop` |
| ELF | خواندن `NEEDED`/`SONAME`/`RUNPATH` و نسخهٔ نمادهای کتابخانه‌ها |
| وابستگی | soname → `provides`، مالکیت فایل محلی، جدول Debian→Arch، heuristics، هشدار AUR |
| اسکریپت | تحلیل استاتیک و ترجمهٔ امن؛ هیچ shell code اجرا نمی‌شود |
| بسته‌بندی | `.PKGINFO` v2 + `.BUILDINFO` + `.MTREE` با همان دستور makepkg + `zstd -T0` |
| اعتبارسنجی | namcap، تداخل فایل، نمادها، وابستگی‌ها، معماری |

---

## وابستگی‌هایی که در مخازن نیستند

معمولاً یکی از این چهار وضعیت پیش می‌آید:

| وضعیت | راه‌حل ArchPack |
|---|---|
| بستهٔ Arch با نام دیگری وجود دارد | جدول نگاشت + heuristics |
| فقط soname آن در repo هست | تطبیق `provides` (`libfoo.so=1-64`) |
| فقط در AUR موجود است | جستجو در آرشیو متادیتای AUR (نام و `Provides`) → `depend` در بسته |
| هیچ‌جا نیست (مثل `libayatana-ido3-0.4.so.0`) | **vendoring** از `.deb` کتابخانه + اصلاح `RUNPATH` |

### AUR

متادیتای AUR از آرشیو رسمی `packages-meta-ext-v1.json.gz` گرفته می‌شود
(حدود ۱۵MB، هر ۶ ساعت به‌روزرسانی، کش در `~/.cache/archpack`). این روش:

- به ازای هر بسته به RPC درخواست نمی‌زند (محدودیت ۴۰۰۰ درخواست/روز),
- آفلاین کار می‌کند،
- هر دو حالت نام و `Provides` را پوشش می‌دهد.

اگر وابستگی AUR پیدا شود، در `.PKGINFO` به‌صورت `depend` نوشته می‌شود و
اسکریپت نصب آن را با `yay`/`paru` نصب می‌کند. توجه: AUR محتوای کاربر است و
مسئولیت بررسی `PKGBUILD` با شماست.

### Vendoring

```bash
archpack convert hiddify.deb --vendor libayatana-ido3-0.4-0_0.10.4-1.1_amd64.deb
```

فقط کتابخانه‌های موردنیاز استخراج می‌شوند:

```
/opt/hiddify/lib/libayatana-ido3-0.4.so.0
/opt/hiddify/lib/libayatana-ido3-0.4.so.0.0.0
```

سپس `RUNPATH` فایل‌های نیازمند به `$ORIGIN:/opt/<pkg>/lib` تغییر می‌کند تا
کتابخانه‌های سیستمی تحت‌تأثیر قرار نگیرند. وابستگی‌های خودِ کتابخانهٔ vendored
هم دوباره بررسی می‌شوند. در GUI دکمهٔ
«افزودن .deb برای کتابخانه‌های حل‌نشده» همین کار را انجام می‌دهد و دکمهٔ
«جستجو در Debian»/«جستجو در rpmfind» صفحهٔ جستجوی متناسب با فرمت را برای همان soname باز می‌کند
تا بستهٔ حاوی کتابخانه را سریع پیدا کنید.

### اسکریپت نصب

```bash
# اسکریپت کنار بستهٔ خروجی نوشته می‌شود
archpack convert app.deb --install
```

نمونهٔ تولیدشده:

```bash
sudo pacman -S --needed gtk3 libnotify ...
yay -S --needed libfoo
sudo pacman -U ./app-1.0-1-x86_64.pkg.tar.zst
```

در GUI، اگر وابستگی AUR یا ریپوی نصب‌نشده وجود داشته باشد، دکمهٔ «نصب با pacman»
اسکریپت را در یک ترمینال باز می‌کند (برای ورود رمز sudo و build تعاملی AUR).

> اگر نمی‌خواهید وابستگی AUR در بسته نوشته شود، از `--no-aur` استفاده کنید؛
> در این حالت وابستگی حل‌نشده فقط گزارش می‌شود و امتیاز سازگاری پایین می‌آید.

---

## کتابخانه، به‌روزرسانی و AUR

### کتابخانه

هر بستهٔ تبدیل‌شده در `~/.local/share/archpack/library.json` ثبت می‌شود:

```json
{
  "name": "hiddify",
  "deb_version": "5.5.5+50505",
  "package_version": "5.5.5+50505-1",
  "installed_version": null,
  "deb_path": "/home/user/Downloads/hiddify.deb",
  "package_path": "~/archpack-out/hiddify-...pkg.tar.zst",
  "aur_name": "hiddify-desktop-bin",
  "repo_name": null,
  "vendored": ["libayatana-ido3-0.4.so.0"]
}
```

- وضعیت نصب با `pacman -Q` هم‌گام می‌شود؛ بسته‌هایی که از بیرون حذف شوند
  به‌صورت «نصب‌نشده» نمایش داده می‌شوند.
- بسته‌های قدیمی پوشهٔ خروجی با «افزودن از پوشهٔ خروجی» وارد کتابخانه می‌شوند
  (خواندن `.PKGINFO` بدون استخراج).
- آیکون برنامه در `~/.local/share/archpack/icons/` نگه داشته می‌شود.

### بررسی به‌روزرسانی

برای هر بسته سه منبع مقایسه می‌شود:

| منبع | مبنا |
|---|---|
| مخازن رسمی | نسخهٔ sync database pacman (`core/extra/multilib`) |
| AUR | نسخهٔ همان نام، `-bin`/`-desktop` یا بستهٔ providing |
| فایل `.deb` | نسخهٔ فایل اصلی و فایل‌های جدید در پوشه‌های پایش (`~/Downloads`) |

مقایسه برای نمایش به کاربر «loose» است (سازگار با `5.5.5+50505` در برابر
`5.5.5-1`)، اما تصمیم‌های pacman همچنان با `pyalpm.vercmp` انجام می‌شود.
نتیجه در `~/.cache/archpack/updates.json` کش می‌شود و در Tray/GUI فوراً در دسترس است.

### مدیریت AUR

- جست‌وجو روی ایندکس محلی (نام، توضیحات، `Provides`).
- نصب بسته‌های AUR با `yay`/`paru` در ترمینال؛ مخازن با `pacman -S`.
- حذف با `pacman -Rns` از طریق `pkexec`.
- «نصب‌شده‌ها» ابتدا بسته‌های رسمی قابل به‌روزرسانی (`pacman -Qu`) را با نسخهٔ نصب‌شده و
  جدید نشان می‌دهد و پایین‌تر فهرست `pacman -Qm` را با نسخهٔ AUR و بج به‌روزرسانی می‌آورد.
- عملیات در ترمینال داخلی ArchPack اجرا می‌شوند؛ در حالت «نصب بی‌صدا» یک
  تأیید polkit کافی است و خروجی فقط هنگام خطا نمایش داده می‌شود.

### به‌روزرسانی فهرست مخازن

صفحهٔ مستقل «به‌روزرسانی سیستم» (`Ctrl+Shift+U`) در بالای خود شمارندهٔ بسته‌های
قابل به‌روزرسانی و دکمهٔ **همگام‌سازی فهرست** دارد که
`pacman -Sy` را با تأیید polkit (یا `sudo` در حالت نمایش خروجی) اجرا می‌کند.
این عملیات فقط پایگاه‌داده‌های `core`، `extra` و `multilib` را تازه می‌کند و
بسته‌های نصب‌شده را ارتقا نمی‌دهد؛ بنابراین با `pacman -Syu` یا دکمهٔ
«به‌روزرسانی همه» در صفحهٔ AUR یکی نیست. برای همان کار از خط فرمان:

```bash
archpack repos sync
```

> برای ارتقای کامل سیستم از `pacman -Syu` (یا helper نصب‌شده مثل `yay -Syu`)
> استفاده کنید. `pacman -Sy` به‌تنهایی فقط فهرست بسته‌ها را به‌روز می‌کند.

پس از همگام‌سازی، صفحهٔ «به‌روزرسانی سیستم» نام هر بستهٔ رسمی و مسیر نسخهٔ
نصب‌شده ← جدید را نشان می‌دهد؛ همان فهرست به‌صورت خلاصه بالای «نصب‌شده‌ها» در
صفحهٔ AUR هم هست. شمارندهٔ نوار کناری (روی ردیف «به‌روزرسانی سیستم») و منوی Tray
هم همین بسته‌ها را می‌شمارند و Tray مستقیم همین صفحه را باز می‌کند. از خط فرمان:

```bash
archpack repos list   # همان فهرست، بدون همگام‌سازی دوباره
archpack updates      # فهرست سیستم + به‌روزرسانی‌های کتابخانه
```

### مدیریت مخازن (Aprepo)

صفحهٔ «مخازن» با موتور داخلی **Aprepo** کار می‌کند؛ نیازی به ابزار بیرونی نیست.
سه حالت دارد:

| حالت | توضیح |
|---|---|
| خودکار | ۱۰ آینهٔ تازه با HTTPS، تست سرعت واقعی و رتبه‌بندی نزولی |
| دستی | انتخاب کشور، پروتکل، معیار مرتب‌سازی، تعداد آینه، تازگی و تست سرعت |
| ویرایش فایل | ویرایش مستقیم متن `mirrorlist` در ویرایشگر داخلی |

Aprepo وضعیت رسمی آینه‌ها را از `archlinux.org/mirrors/status/json/` می‌گیرد،
کش می‌کند، آینه‌های غیرفعال/ناقص را حذف می‌کند و در حالت «تست سرعت زنده» یک
نمونهٔ کوچک از هر آینه دانلود می‌کند تا سرعت واقعی دانلود را اندازه بگیرد.
پیشرفت کار به‌صورت درصدی در نوار پیشرفت ترمینال و نوار بالای پنجره دیده می‌شود.

پیش از نخستین تغییر، فایل اصلی یک بار در
`/etc/pacman.d/mirrorlist.archpack.bak` پشتیبان‌گیری می‌شود و دکمهٔ «بازگردانی»
آن را برمی‌گرداند. گزینه‌های انتخاب دستی در `config.json` ذخیره می‌شوند.

Aprepo خط فرمان مستقل هم دارد:

```bash
# پیش‌نمایش ۱۰ آینهٔ تازه با HTTPS و تست سرعت (بدون تغییر فایل)
python3 -m archpack.core.aprepo --dry-run

# انتخاب محدود به کشور و پروتکل مشخص، ذخیره در مسیر دلخواه
python3 -m archpack.core.aprepo --country IR --protocol https \
  --number 5 --save /tmp/mirrorlist

# بازنویسی /etc/pacman.d/mirrorlist با یک تأیید polkit
python3 -m archpack.core.aprepo --refresh --visible
```

گزینه‌های `--no-rate` (بدون تست سرعت)، `--ipv4`/`--ipv6`،
`--completion-percent` و `--progress` (خروجی ماشین‌خوان) نیز پشتیبانی می‌شوند.

### تنظیمات

| کلید | پیش‌فرض | توضیح |
|---|---|---|
| `service_autostart` | `true` | اجرای خودکار در ورود |
| `update_check_on_start` | `true` | بررسی هنگام باز شدن برنامه |
| `update_interval` | `3600` | فاصلهٔ بررسی سرویس (ثانیه) |
| `notify_updates` | `true` | اعلان دسکتاپ |
| `aur_helper` | `auto` | `yay`/`paru`/`none` |
| `watch_dirs` | `~/Downloads` | پوشه‌های پایش `.deb` |
| `mirror_country` | `""` | کد کشور Aprepo (`IR`، `DE`، …)؛ خالی یعنی همه |
| `mirror_protocol` | `https` | پروتکل آینه‌ها |
| `mirror_sort` | `rate` | معیار مرتب‌سازی Aprepo |
| `mirror_number` | `10` | حداکثر تعداد آینه |
| `mirror_latest` | `24` | حداکثر عمر همگام‌سازی (ساعت) |
| `mirror_rate` | `true` | تست سرعت زنده هنگام انتخاب آینه |

فایل تنظیمات: `~/.config/archpack/config.json`

---

## پشتیبانی از RPM

ArchPack فایل `.rpm` را بدون نیاز به نصب `rpm` یا `rpm2cpio` می‌خواند:

| بخش | جزئیات |
|---|---|
| هدر | lead ۹۶ بایتی، signature header و main header (tag/type/store) |
| متادیتا | `NAME`/`VERSION`/`RELEASE`/`EPOCH`/`ARCH`/`LICENSE`/`SUMMARY`/`URL`/`PACKAGER` |
| فایل‌ها | `DIRNAMES` + `BASENAMES` + `DIRINDEXES` یا `OLDFILENAMES`، حالت‌ها، `%config` |
| payload | cpio (newc/crc) با gzip، xz/lzma، bzip2، zstd یا بدون فشرده‌سازی |
| وابستگی | قابلیت‌ها → soname/نام بستهٔ Arch؛ `pkgconfig(...)`، `rpmlib(...)`، `rtld(...)` و `/usr/bin/sh` مدیریت می‌شوند |
| اسکریپت‌ها | `%pre/%post/%preun/%postun` فقط تحلیل می‌شوند و هرگز اجرا نمی‌شوند |

نمونه:

```bash
archpack inspect htop-3.3.0-7.fc42.x86_64.rpm
# → htop 3.3.0-7 [x86_64] RPM
#   dependencies: glibc, hwloc, libcap, libnl, ncurses
#   ★ [مخزن رسمی (extra)] htop 3.5.3-1

archpack convert htop-3.3.0-7.fc42.x86_64.rpm -y
sudo pacman -U ~/archpack-out/htop-3.3.0-7-x86_64.pkg.tar.zst
```

نکته‌ها:

- نسخهٔ RPM `1.2.3-4.fc42` به `pkgver=1.2.3` و `pkgrel=4` تبدیل می‌شود؛ epoch حفظ می‌شود.
- فایل‌های `%config` به `backup` در `.PKGINFO` تبدیل می‌شوند.
- مسیرهای Fedora مثل `/usr/lib64/.build-id` حذف و `/usr/lib64` به `/usr/lib` منتقل می‌شود.
- امضای RPM بررسی نمی‌شود (مانند `.deb`)؛ بستهٔ خروجی هم امضا ندارد.
- اگر بستهٔ RPM وابستگی مخصوص توزیع داشته باشد که در Arch/AUR نیست، مثل قبل
  می‌توانید با `--vendor` نسخهٔ `.rpm` یا `.deb` همان کتابخانه را داخل بسته بگذارید.

---

## محدودیت‌ها (صادقانه)

«۱۰۰٪ سازگار برای هر `.deb`» ممکن نیست. ArchPack امتیاز و دلیل می‌دهد:

| کلاس | نمونه | انتظار |
|---|---|---|
| A | برنامه‌های داده‌ای، Electron، Java، Flutter | ۹۵–۱۰۰٪ |
| B | باینری‌های native با کتابخانه‌های موجود Arch | ۸۵–۹۵٪ |
| C | نیازمند کتابخانهٔ مخصوص Debian/RPM یا glibc جدیدتر | ۵۰–۸۰٪ |
| D | ماژول کرنل / درایور / initramfs | پشتیبانی نمی‌شود |

موارد شناخته‌شده:
- `libayatana-ido3` در Debian هست ولی در Arch/AUR نبود؛ با `--vendor` (یا دکمهٔ GUI) داخل بسته قرار می‌گیرد.
- در صورت وجود بستهٔ هم‌نام در مخازن (مثل `opencode`) بهتر است از بستهٔ بومی استفاده کنید؛
  در غیر این صورت با `--name` نام دیگری انتخاب کنید.
- اسکریپت‌های دلخواه Debian و RPM ترجمه نمی‌شوند و فقط گزارش می‌شوند.
- بستهٔ تولیدشده امضا ندارد؛ می‌توانید با `makepkg --sign`/GPG امضا کنید.

---

## ساختار پروژه

```
src/archpack/
  cli.py                 # خط فرمان
  config.py
  core/
    ar.py                # پارس .deb
    control.py           # deb822 + روابط
    extract.py           # استخراج امن
    normalize.py         # تبدیل مسیرها + لایسنس + desktop
    elf.py               # تحلیل ELF
    deps.py              # حل وابستگی
    aur.py               # متادیتای AUR + کش + جست‌وجو
    vendor.py            # قراردادن کتابخانه‌های غایب در بسته
    install.py           # اسکریپت نصب وابستگی‌ها
    rpm.py               # پارس هدر و متادیتای RPM
    cpio.py              # استخراج امن payload cpio
    registry.py          # کتابخانهٔ بسته‌های تبدیل‌شده
    updates.py           # بررسی به‌روزرسانی (مخزن/AUR/deb)
    alternatives.py      # مقایسهٔ نسخه‌های جایگزین
    pkgmgr.py            # جست‌وجو/نصب/حذف بسته
    aprepo.py            # موتور آینه‌ها + CLI مستقل
    progress.py          # پارس پیشرفت pacman/AUR/Aprepo
    service.py           # مدیریت سرویس Tray
    system.py            # پرس‌وجوهای pacman
    version.py           # مقایسهٔ نسخه
    scripts.py           # تحلیل اسکریپت‌ها
    tune.py              # پاک‌سازی RUNPATH
    pkginfo.py           # .PKGINFO/.BUILDINFO
    package.py           # .MTREE + tar + zstd
    validate.py          # namcap/تداخل/نمادها
    score.py             # امتیاز سازگاری
    convert.py           # خط لولهٔ کامل
  ui/
    application.py       # Adw.Application و watchdog سرویس
    window.py            # پنجره و خط لولهٔ تبدیل
    library.py           # صفحهٔ کتابخانه
    aurview.py           # صفحهٔ AUR
    mirrors.py           # صفحهٔ مخازن (Aprepo)
    terminal.py          # ترمینال داخلی VTE4 + پیشرفت
    settings.py          # تنظیمات کامل
    tray.py              # GTK3 + AppIndicator + D-Bus
    icons.py             # ترمیم کش آیکون کاربر
    widgets.py           # ویجت‌های مشترک
    style.css
data/                    # desktop، icon، metainfo
tests/                   # unittest + fixture ساز .deb
packaging/PKGBUILD
```

---

## تست

```bash
PYTHONPATH=src:. python3 -m unittest discover -s tests -t . -v
```

تست‌ها شامل پارس `ar`، deb822، نسخه‌گذاری، استخراج امن، نرمال‌سازی مسیرها،
تحلیل اسکریپت، تحلیل ELF، ساخت واقعی بستهٔ `.pkg.tar.zst`، پارس و استخراج RPM
(گزیپ/xz/بدون فشرده‌سازی)، کتابخانه، بررسی به‌روزرسانی، مقایسهٔ جایگزین‌ها،
اسکریپت‌های AUR، کش پوشه‌های پایش، تطبیق نسخهٔ نصب‌شده، چرخهٔ عمر سرویس،
انتخاب/رتبه‌بندی Aprepo، پارس پیشرفت نصب، به‌روزرسانی فهرست مخازن، فهرست بسته‌های
قابل به‌روزرسانی سیستم و کش آیکون است. (۷۸ تست)

---

## لایسنس

GPL-3.0-or-later — فایل `LICENSE` را ببینید.

> ArchPack ابزار تبدیل است؛ مسئولیت بررسی مجوز و امنیت بسته‌های Debian و RPM با کاربر است.
> همیشه ترجیح دهید برنامه را از مخازن رسمی Arch یا AUR نصب کنید.
