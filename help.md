# help.md — راهنمای کلی سیستم «کیوان خودرو»

راهنمای کار با کل سیستم (سایت، بک‌اند، ربات‌ها و سرورها). گزارش کارهای انجام‌شده در [`progress.md`](progress.md) است.

> هر چیزی که با «تأییدنشده» یا «نامشخص» نوشته شده از روی لاگ و کد حدس زده شده، نه از دیدن خود سرور. هیچ توکن، رمز یا شناسه‌ی شخصی در این فایل نیست و نباید بیاید. ریپوی `forwards` عمومی است.

## ۱. سیستم چیست

آگهی‌های خودرو از کانال‌ها و گروه‌های تلگرام (و روبیکا) جمع می‌شوند، در سایت **k1khodro.com** نمایش داده می‌شوند، و با ربات‌ها در گروه‌های مشتری‌ها دوباره فوروارد می‌شوند.

| بخش | چیست | کجاست |
|---|---|---|
| **front** | سایت Next.js 16 / React 19 | ریپو `keyvankhodro-front` |
| **back** | API با .NET 8، SQL Server، Redis، SignalR | ریپو `keyvankhodro-back` |
| **BestRobot (`k1ads`)** | ربات فوروارد تلگرام (Telethon) با پنل فارسی و استخر ربات‌ها | ریپو `forwards` |
| **جمع‌کننده (telegramonline)** | آگهی‌ها را از کانال‌ها می‌خواند، به بک‌اند می‌فرستد و در گروه `@gorohekhodroe` کپی می‌گذارد | ریپوی جدا، **در این سه تا نیست** |
| **ربات بازار `@keyvancar_bot`** | ربات قیمت بازار با Mini App | ریپوی جدا، **در این سه تا نیست** |

```mermaid
flowchart LR
  SRC["کانال‌ها و گروه‌های مبدا تلگرام/روبیکا"]
  COL["جمع‌کننده - سرور 82"]
  BACK["back: API + SQL Server + Redis"]
  FRONT["front: k1khodro.com"]
  GRP["گروه هوشمند @gorohekhodroe"]
  K1["BestRobot k1ads - سرور 185"]
  DST["گروه‌های مقصد مشتری‌ها"]
  SRC --> COL
  COL --> BACK
  BACK --> FRONT
  COL --> GRP
  SRC --> K1
  K1 --> DST
```

نکته‌ی مهم که یک بار باعث حلقه شد: گروه‌های مقصد `k1ads` (مثل `samen5650`) در جمع‌کننده هم به‌عنوان مبدا خوانده می‌شدند، پس آگهی‌های تکرارشده‌ی ربات‌ها دوباره به‌عنوان آگهی تازه دیده می‌شدند. جزئیات در بخش ۶.

## ۲. سرورها (هر دو Windows Server با PM2)

| | سرور 82 | سرور 185 |
|---|---|---|
| نقش | سایت، بک‌اند، جمع‌کننده، ربات بازار | ربات فوروارد `k1ads` |
| مسیرها | `C:\apps\telegramonline` (شاخه‌ی `feature/telegram-carx-bridge`)، `C:\apps\keyvancar-bot` | `C:\Projects\k1ads` |
| پروسه‌های PM2 | `keyvan-back`، `keyvan-back-redis`، `keyvan-front`، `keyvan-front-redis`، `keyvancar-bot` (id 22)، `telegramonline-collector` (id 13)، `telegramonline-api`، `rubika-collector`، `showroom-extractor`، `telegram-service`، `k1forwards`، `pm2-monitor` و چند پروسه‌ی stopped | `k1ads` |
| پایگاه داده | SQL Server (`CarXDb`) + Redis | SQLite: `data\k1ads.sqlite3` |

- نام پروسه‌ی جمع‌کننده `telegramonline-collector` است. `pm2 restart telegramonline` خطای «not found» می‌دهد؛ با شماره بزن: `pm2 restart 13`. (شماره‌ها ممکن است عوض شوند؛ با `pm2 list` ببین.)
- ساعت سرور 185 با تهران یکی نیست. طبق چت قبلی، لاگ‌ها حدود ۱۱ ساعت و نیم عقب‌ترند، پس هنگام خواندن لاگ و گرفتن «چند دقیقه‌ی پیش» حواست باشد.
- نامشخص: `keyvan-back` و `keyvan-back-redis` (و جفت front) هر دو online هستند؛ تفاوتشان (احتمالاً شاخه‌ی `feature/redis-migration`) تأیید نشده. دلیل وجود `k1forwards` روی سرور 82 هم نامشخص است.

## ۳. دیپلوی

| بخش | روش |
|---|---|
| front و back | push به `main` ← GitHub Actions (`.github/workflows/deploy.yml`) ← SSH به سرور ← اجرای اسکریپت PowerShell دیپلوی (مسیرش در secret به اسم `SCRIPT_PATH`). **هر push به main سایت را دیپلوی می‌کند.** برای کامیت مستندات در پیام بنویس `[skip ci]`. |
| جمع‌کننده (سرور 82) | فایل `.patch` در `C:\apps\telegramonline` ← `git am` ← `git push` ← `pm2 restart 13` |
| `k1ads` (سرور 185) | فایل `.patch` در `C:\Projects\k1ads` ← `git am` ← `git push` ← `pm2 restart k1ads` |
| ربات بازار | زیپ پوشه‌ی `bot` را در `C:\apps` باز کن (Replace) ← `pm2 restart keyvancar-bot`. اگر کل پوشه جایگزین شود `.env` (و `ADMIN_IDS` داخلش) باید دوباره ساخته شود. |

### گیر رایج `git am`

```bat
git -c user.name=k1 -c user.email=k1 am نام-فایل.patch
```

- فقط **یک بار** بزن. اگر پچ از قبل نصب بوده، خطای `patch does not apply` می‌دهد و یک حالت نیمه‌کاره (`.git/rebase-apply`) باقی می‌ماند.
- برای لغوش (با همان `-c` تا خطای Committer identity ندهد):

```bat
git -c user.name=k1 -c user.email=k1 am --abort
```

- قبل از زدن دوباره، ببین پچ نصب است یا نه: `git log --oneline -3`.
- بعد از `git am` حتماً `git push` و بعد ری‌استارت پروسه.

## ۴. دستورهای پرکاربرد

```bat
pm2 list
pm2 logs 13 --lines 20 --nostream
pm2 logs k1ads --lines 3000 --nostream | findstr /c:"پاک شده بود" /c:"ویرایش شده بود"
pm2 describe 13
```

اسکریپت‌های کمکی روی سرورها (فقط می‌خوانند، در ریپوها نیستند):

| اسکریپت | کجا | کار |
|---|---|---|
| `goroh_sent.py [ساعت]` | سرور 82، `C:\apps\telegramonline` | نشان می‌دهد در چند ساعت اخیر چه چیزی به `@gorohekhodroe` رفته و از کدام کانال. `0.25` یعنی ۱۵ دقیقه. خروجی در `goroh-sent.txt`. اگر خط «از گروه‌های samen…» غیر از ۰ بود، حلقه هنوز هست. |
| `who_posts.py <نام‌کاربری>` | سرور 82 | ۴۰ پیام آخر یک گروه را می‌خواند و می‌گوید فرستنده‌ها چه کسانی‌اند. |
| `find_ad.py <شماره یا متن>` | سرور 185 | این شماره/متن در دو روز اخیر در کدام کانال‌ها و گروه‌های `k1ads` آمده. |
| `goroh_check.py` | سرور 185 | گروه‌های فوروارد، حالت و فاصله، مقصدها را فهرست می‌کند. |

لاگ ربات بازار و جمع‌کننده در `C:\Users\Administrator\.pm2\logs\` است.

## ۵. ربات فوروارد BestRobot (`k1ads`)

- `once`: هر پیام جدید یک بار برای مقصدها صف می‌شود. `repeat`: پیام‌های امروز طبق فاصله‌ی گروه دوباره صف می‌شوند و با عوض شدن روز از چرخه خارج می‌شوند. الان همه‌ی گروه‌های فعال `repeat` با فاصله‌ی ۷ تا ۱۰ دقیقه‌اند و این **خواسته‌ی کارفرماست**؛ تکرار آگهی در این گروه‌ها خطا نیست.
- ارسال با استخر ربات‌ها (`bot_tokens.txt`) است: اکانت هر پیام را یک بار در پی‌وی یک ربات فوروارد می‌کند و ربات‌ها در مقصد می‌فرستند. اکانت شخصی کمتر محدود می‌شود. ۹ ربات فعال، با اسم‌هایی مثل `K1khodro_ads21`، `K1khodro_ads23`، `K1khodro_ads28`. پنل مدیریت با ربات `@k1khodroads_bot`.
- قبل از هر دور تکرار، ربات حداکثر هر ۴ دقیقه یک بار برای هر کانال چک می‌کند آگهی‌های امروز هنوز هستند و ویرایش نشده‌اند؛ پاک‌شده‌ها از صف و تکرار حذف می‌شوند و ویرایش‌شده‌ها با متن جدید می‌روند.
- ۹ مقصد: `BAZARBOZORGEKHODROIRAN`، `Autohajiesmaili`، `oturoyaltahamtan`، `asadiafshin343`، `auto_malek_plosqom`، `K1KHODRO`، `samen7585`، `samen5650`، `Atosaiman7090`.

## ۶. مشکل‌های شناخته‌شده و علتشان

| شکایت | علت | وضعیت |
|---|---|---|
| یک آگهی هر ۸ دقیقه در گروه تکرار می‌شود | گروه `repeat` است (طبق تنظیم) | طبق طراحی |
| آگهی پاک‌شده در کانال باز در گروه می‌آید | کپی آگهی داخل ربات می‌ماند | حل شد (`k1ads`، کامیت `915b428`) |
| آگهی ویرایش‌شده با متن قدیمی تکرار می‌شود | همان کپی قدیمی | حل شد (کامیت `5902dbe`) |
| در `@gorohekhodroe` یک پست بارها می‌آید | جمع‌کننده با هر ویرایش پیام تازه می‌گذاشت | حل شد (ویرایش = پیام تازه + حذف کپی قبلی) |
| آگهی‌ها به اسم «اتو ثامن» در گروه هوشمند می‌آیند و هر ۸ دقیقه تکرار می‌شوند | `samen5650` مقصد ربات‌های ماست ولی جمع‌کننده آن را به‌عنوان مبدا هم می‌خواند | چند پچ نصب شد؛ `copy-gate.patch` (لیست‌سیاه ۹ مقصد) نصبش تأیید نشده |
| کانال‌های خبری/ارزی در گروه هوشمند | بلاک نشده‌اند | `block_list.py` اجرایش تأیید نشده |

## ۷. امنیت

- `.env`، `bot_tokens.txt`، فایل‌های `*.session`، `data/`، `logs/` هرگز commit نشوند. `forwards` عمومی است؛ `.gitignore` آن‌ها را پوشش می‌دهد.
- `[back]` فایل `CarX/appsettings.json` در گیت مقدار واقعی رشته‌ی اتصال دیتابیس، کلید JWT، توکن روبیکا و کلید API واردکردن تلگرام را دارد. باید rotate شوند و به متغیر محیطی بروند (جزئیات در `progress.md`).
- توکن GitHub، توکن ربات‌ها و رمز سرور را هیچ‌وقت در چت یا فایل مستندات ننویس. اگر نوشته شد، revoke کن.
- شناسه‌ی عددی ادمین‌های ربات‌ها در `.env` سرور است و در ریپو نمی‌آید.

## ۸. چیزهایی که هنوز نمی‌دانیم

- ریپوهای `telegramonline` و `keyvancar-bot` در دسترس نیست؛ فقط از لاگ و پچ‌ها شناخته شده‌اند.
- بک‌اند آگهی‌های تلگرام را از جمع‌کننده کجا می‌گیرد (`TelegramImportController` با کلید API) و نقش `telegram-service` و `crawler` در PM2 روشن نیست.
- ربات بازار قیمت‌ها را از کجا می‌گیرد.
- شاخه‌های `i18n` (front: 24 کامیت جلوتر) و `EXCELEXTRACTOR` (back) هنوز ادغام نشده‌اند و وضعیت‌شان بررسی نشده.

## ۹. مخصوص این ریپو: `forwards` (BestRobot)

- پایتون، Telethon؛ ماژول `bestrobot/`: `engine.py` (موتور صف‌محور)، `panel.py` (پنل فارسی)، `bot_pool.py` (استخر ربات‌ها)، `db.py` (SQLite)، `rubika.py` و `rubika_panel.py` (نسخه‌ی روبیکا)، `cli.py`، `config.py`، `transfer.py`، `lock.py`.
- نصب و اجرا روی ویندوز:

```bat
py -3 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python -m bestrobot init
python -m bestrobot login    # یک بار، ذخیره‌ی سشن اکانت فوروارد
python -m bestrobot run      # پنل + موتور
python -m bestrobot status
```

- روبیکا: `PLATFORM=rubika` و `pip install -r requirements-rubika.txt`.
- متغیرهای `.env`: الگو در `.env.example` (`API_ID`، `API_HASH`، `BOT_TOKEN`، `ADMIN_IDS`، `INSTANCE_NAME`، `DATA_DIR`، تنظیمات موتور و پروکسی). برای هر ربات روی یک سرور `INSTANCE_NAME`، `DATA_DIR` و مسیر سشن را جدا بگذار.
- PM2: `ecosystem.config.js` اسم پروسه را از `PM2_NAME` می‌خواند. روی سرور 185 اسمش `k1ads` است:

```bat
set PM2_NAME=k1ads
pm2 start ecosystem.config.js
pm2 save
```

- اگر اجرای قبلی مرده و lock مانده: `python -m bestrobot run --force-lock` (فقط وقتی مطمئنی نمونه‌ی دیگری فعال نیست).
- استخر ربات‌ها: `bot_tokens.txt` (هر خط یک توکن، در گیت نمی‌رود). ربات‌ها فقط باید عضو عادی گروه مقصد باشند.
- این ریپو **عمومی** است؛ هیچ فایل راز در آن نیست و نباید باشد. اگر می‌خواهی جزئیات سرور و مسیرها (این فایل) دیده نشود، ریپو را private کن.
