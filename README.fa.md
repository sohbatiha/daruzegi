<p align="center">
  <img src="assets/daruzegi.jpg" alt="دَریوزِگی (Daruzegi)" width="640" />
</p>

<div dir="rtl">

<h1 align="center">دَریوزِگی (Daruzegi)</h1>

<p align="center">
  <strong>محیط کار ایزوله T3 Code (<code>sing-box</code> Proxy Chain)</strong><br />
  تلفظ: <strong>دَر-یو-زِ-گی</strong> · فونتیک: <span dir="ltr"><strong>/dæɾ.juː.zeˈɡiː/</strong> · <code>dar-yoo-ze-GEE</code></span>
</p>

<p align="center">
  🌐 <strong>زبان:</strong> <a href="README.md">English</a> | <strong>فارسی</strong>
</p>

یک محیط Docker ایزوله برای اجرای **T3 Code** (همراه با **Claude Code**، **OpenAI Codex** و **Google Antigravity CLI**) و مرورگر امن‌شده‌ی **Firefox** که در آن تمام ترافیک شبکه خروجی و درخواست‌های DNS به‌صورت اجباری از طریق یک تونل زنجیره‌ای عبور می‌کنند:

</div>

```text
T3 Code (container :3773)    ──► TUN (tun0, strict_route) ──┐
                                                             ├──► auto (VLESS / VMess / Trojan / SS) ──► SSH Exit Node ──► Internet
Hardened Firefox (host)      ──► SOCKS5 (127.0.0.1:1080)  ──┘
```

<div dir="rtl">

## ویژگی‌ها

- **رابط وب T3 Code + ایجنت‌های کدنویسی:** سرویس `t3 serve` را به‌صورت لوکال روی `127.0.0.1:3773` اجرا می‌کند و ابزارهای `@anthropic-ai/claude-code`، `@openai/codex`، `@opencode/cli` (`opencode`) و **Antigravity CLI (`agy`)** به‌صورت پیش‌فرض داخل آن نصب هستند (همراه با ثبت خودکار Playwright MCP برای Claude Code و Antigravity)؛ همچنین دستور `make pair` (یا `./pair.sh`) لینک ورود (pairing) تولید می‌کند.
- **حالت‌های انعطاف‌پذیر پروکسی (`sub`، `uri` و `direct`):**
  - `sub` *(پیش‌فرض)*: لینک سابسکریپشن Xray/V2Ray (خروجی JSON پنل سنایی، JSON استاندارد، sing-box JSON یا لیست URI به‌صورت متن ساده/Base64) را دریافت کرده، به فرمت `sing-box` نسخه 1.14 به بالا تبدیل می‌کند، سریع‌ترین سرور را با `urltest` (`auto`) انتخاب کرده و ترافیک خروجی را از طریق تونل SSH به سرور نهایی هدایت می‌کند.
  - `uri`: اتصال تکی از طریق یک لینک کانفیگ (`vless://`، `vmess://`، `trojan://` یا `ss://`) در متغیر `PROXY_URI` و عبور آن از تونل SSH.
  - `direct`: حذف کامل لایه پروکسی/سابسکریپشن و عبور مستقیم ترافیک فقط از طریق سرور SSH خروجی.
- **کنترل پروکسی SSH (`SSH_ENABLED`):** به‌صورت پیش‌فرض همیشه فعال است (`SSH_ENABLED=true`). غیرفعال کردن آن (`SSH_ENABLED=false`) به معنی خروج مستقیم بدون تونل SSH است و **به‌ویژه در حالت `PROXY_MODE=direct` باعث لو رفتن IP واقعی شما می‌شود**.
- **مسیریابی شفاف TUN و Kill Switch:** کانتینر `t3code` فضای شبکه `singbox` را به اشتراک می‌گذارد (`network_mode: "service:singbox"`) و تا آماده شدن کامل `singbox` (بالا آمدن `tun0` و باز شدن پورت `1080`) صبر می‌کند. تمام ترافیک خروجی کانتینر با `strict_route: true` از `tun0` عبور می‌کند.
- **بدون نشت DNS (No DNS Leaks):** تنظیم DNS کانتینر روی `1.1.1.1` قرار می‌گیرد تا تمام درخواست‌ها وارد `tun0` شده، توسط `hijack-dns` رهگیری شوند و از طریق DoH (`https://1.1.1.1/dns-query`) روی `ssh-exit` حل شوند.
- **پروکسی SOCKS5/HTTP روی سیستم میزبان + فایرفاکس امن‌شده:** یک ورودی `mixed` روی `127.0.0.1:1080` برای برنامه‌های سیستم میزبان (macOS) باز می‌کند و دستور `make firefox` یک پروفایل ایزوله از Firefox با DNS از راه دور روی SOCKS5 و تایم‌زون هماهنگ با `.env` اجرا می‌کند.
- **رابط Clash API و داشبورد تحت وب (`experimental.clash_api`):** بخش `experimental.clash_api` در `sing-box` روی `127.0.0.1:9090` فعال است و داشبورد **Zashboard** به‌صورت داخلی در `http://127.0.0.1:9090/ui` (`make dashboard`) سرو می‌شود؛ همچنین می‌توانید از داشبوردهای تحت وب خارجی مثل Zashboard، Metacubexd یا Yacd برای مشاهده کانکشن‌های زنده، تست تاخیر نودها و تغییر لحظه‌ای گروه‌های خروجی (`selector`) استفاده کنید.
- **ذخیره‌سازی یکپارچه تمام دیتاها در یک پوشه واحد (`DATA_DIR`):** کل دایرکتوری خانه کانتینر (`/home/node`) به یک پوشه واحد روی سیستم میزبان (`DATA_DIR` با پیش‌فرض `./data`) مانت می‌شود؛ بنابراین تمام فایل‌ها، اسکیل‌ها (`.claude/skills`، `.codex/skills`، `.gemini/config/skills`، `.agents/skills`)، پلاگین‌ها، تنظیمات MCP، نشست‌های لاگین، `.config`، `.local/bin`، `.npm-global`، `.ssh` و وضعیت `t3` با تغییر `docker-compose.yaml`، ریستارت، بیلد مجدد یا حتی `docker compose down -v` از بین نمی‌روند.
- **اتصال داینامیک پروژه‌ها از طریق `.env`:** با `PROJECTS_DIR` یک پوشه‌ی کامل میزبان (مثلاً `~/Projects`) به‌عنوان `/workspace` مانت می‌شود و هر زیرپوشه بدون نیاز به لیست کردن در `/workspace/<نام-پوشه>` در دسترس است. پوشه‌های اضافه را در `PROJECTS` بنویسید تا آن‌ها هم در `/workspace/<نام-پوشه>` مانت شوند.

## ساختار پروژه

</div>

```text
.
├── Dockerfile              # Node 22 + t3 + claude-code + codex + opencode + antigravity CLI (agy) + Playwright MCP
├── entrypoint.sh           # Xvfb/noVNC، تنظیم Git، ثبت MCP و لاگین اختیاری با API key
├── t3-pair                 # اسکریپت داخل کانتینر برای ساخت لینک pairing
├── pair.sh                 # میان‌بر روی میزبان برای ساخت لینک pairing
├── docker-compose.yaml     # استک یکپارچه: دروازه singbox + کانتینر t3code
├── Makefile                # دستورات کمکی (برای راهنما make را اجرا کنید)
├── README.md               # مستندات انگلیسی
├── README.fa.md            # مستندات فارسی
├── .env.example            # الگوی متغیرهای محیطی
├── .gitignore              # نادیده گرفتن .env، پوشه data و docker-compose.override.yaml
├── assets/
│   └── daruzegi.jpg        # تصویر پروژه
├── scripts/
│   └── sync-projects.py    # تولید docker-compose.override.yaml از PROJECTS در .env
└── singbox-chain/
    ├── Dockerfile          # sing-box + Python 3.12 (Alpine)
    ├── convert.py          # تبدیل JSON سابسکریپشن Xray/V2Ray به outboundهای sing-box
    ├── entrypoint.sh       # دریافت سابسکریپشن، ساخت و اعتبارسنجی کانفیگ، تنظیم DNS
    └── template.json       # کانفیگ پایه sing-box 1.14+ (TUN، mixed، DNS و روتینگ)
```

<div dir="rtl">

## پیش‌نیازها

- Docker و Docker Compose
- *(اختیاری بسته به `PROXY_MODE`)* لینک سابسکریپشن Xray/V2Ray/sing-box (`sub`) یا لینک تکی `vless://` / `vmess://` / `trojan://` / `ss://` (`uri`)
- یک سرور SSH خروجی با احراز هویت کلید خصوصی (`~/.ssh/id_rsa` یا مسیر دلخواه) — به‌صورت پیش‌فرض فعال
- *(اختیاری)* مرورگر Firefox نصب‌شده در مسیر `/Applications/Firefox.app` (در macOS) برای دستور `make firefox`

## راه‌اندازی

۱. فایل `.env` را از روی فایل نمونه بسازید:

</div>

```bash
make setup
```

<div dir="rtl">

۲. فایل `.env` را با حالت پروکسی، سرور SSH، تنظیمات T3 Code، هویت Git و مسیر پروژه‌ها ویرایش کنید:

</div>

```env
# Upstream Proxy Mode: sub | uri | direct
PROXY_MODE=sub

# Subscription URL (در حالت PROXY_MODE=sub)
SUB_URL=https://sub.example.com/json/YOUR_TOKEN
# بازه زمانی تست سرعت سرورهای سابسکریپشن (مثلاً 30s، 5m، 1h)
SUB_TEST_INTERVAL=5m

# Single proxy URI (در حالت PROXY_MODE=uri) — پشتیبانی از vless://, vmess://, trojan://, ss://
# PROXY_URI=vless://uuid@example.com:443?security=reality&sni=example.com&pbk=...&sid=...&fp=chrome#node

# SSH Tunnel (final exit node)
# SSH_ENABLED=true
SSH_HOST=1.2.3.4
SSH_PORT=22
SSH_USER=root
SSH_KEY_FILE=~/.ssh/id_rsa

# Proxy & T3 Code
SOCKS_PORT=1080
CLASH_API_ENABLED=true
CLASH_API_PORT=9090
CLASH_API_SECRET=
DATA_DIR=./data
T3_PORT=3773
T3_CPUS=0
# T3_PUBLIC_URL=http://localhost:3773
T3_PAIRING_TTL=1h

# Coding Agents (اختیاری — برای لاگین تعاملی خالی بگذارید)
CLAUDE_CODE_OAUTH_TOKEN=
OPENAI_API_KEY=
GEMINI_API_KEY=
# GOOGLE_GEMINI_BASE_URL=

# Workspace Environment
TZ=Europe/Helsinki
WORKSPACE_LANG=en_US.UTF-8
WORKSPACE_TERM=xterm-256color

# Git Identity
# Host ~/.gitconfig is mounted read-only and included in the container,
# so commits inside the container match commits on the host.
# include/includeIf entries (e.g. gitdir:~/Projects/work/) are rewritten for /workspace
# paths on `make up` / `make build`, and their files are mounted read-only.
# HOST_GITCONFIG=~/.gitconfig
# Optional override (empty = use identity from host Git config)
GIT_USER_NAME=
GIT_USER_EMAIL=

# Projects (مسیرها با کاما جدا می‌شوند و در /workspace/<نام-پوشه> مانت می‌شوند)
PROJECTS_DIR=~/Projects
PROJECTS=/path/to/project-a,/other/path/project-b:custom-b
```

<div dir="rtl">

۳. ایمیج‌ها را بسازید و استک را اجرا کنید:

</div>

```bash
make build
```

<div dir="rtl">

۴. اتصال تونل، IP خروجی، تنظیمات DNS و در دسترس بودن T3 Code را بررسی کنید:

</div>

```bash
make check
```

<div dir="rtl">

۵. لینک ورود T3 Code را بگیرید و در صورت نیاز وارد Claude Code، Codex یا Antigravity CLI شوید:

</div>

```bash
make pair          # ساخت لینک ورود روی http://localhost:3773 (مثلاً make pair TTL=30d)
make claude-login  # داخل محیط دستور /login را اجرا کنید
make codex-login   # لاگین Codex با حساب ChatGPT
make agy-login     # لاگین Antigravity CLI با حساب گوگل (لینک و کد احراز هویت)
```

<div dir="rtl">

## مسیریابی جداگانه (Split Routing)

می‌توانید برای یک سری IP، رنج IP یا دامنه، یک **کانفیگ پروکسی جداگانه** تعریف کنید. ترافیک این مقصدها فقط از همین کانفیگ خارج می‌شود و دیگر به پروکسی اصلی یا SSH exit نمی‌رود. بقیه‌ی ترافیک مثل قبل از زنجیره‌ی اصلی (پروکسی بالادستی + SSH) عبور می‌کند. هر دو مسیر همزمان فعال‌اند.

</div>

```text
dest ∈ SPLIT_CIDRS / SPLIT_DOMAINS ──► SPLIT_PROXY ──► Internet      (no SSH, no main proxy)
everything else                    ──► auto ──► SSH Exit ──► Internet (unchanged)
```

```env
# یک یا چند لینک (vless/vmess/trojan/ss/socks/ssh — مثلاً ssh://user@host:2222) با فاصله، یا لینک سابسکریپشن http(s)
SPLIT_PROXY=vless://uuid@split.example.com:443?security=tls&sni=split.example.com#split
# کلید خصوصی برای ssh:// (اختیاری، پیش‌فرض همان SSH_KEY_FILE)؛ یا ssh://user:password@host:port
# SPLIT_SSH_KEY_FILE=~/.ssh/id_rsa
# لیست IP یا CIDR جدا شده با کاما (IPv4 یا IPv6)
SPLIT_CIDRS=203.0.113.10,198.51.100.0/24
# اختیاری: دامنه‌ها (شامل ساب‌دامین‌ها)؛ DNS همچنان از سرور اصلی resolve می‌شود
SPLIT_DOMAINS=example.com
```

<div dir="rtl">

بعد از تغییر `.env` دستور `make up` یا `make build` را اجرا کنید. در لاگ شروع، خط `🔀 Split:` نمایش داده می‌شود. اگر `SPLIT_PROXY` دانلود یا پارس نشود، `singbox` اصلاً بالا نمی‌آید تا این ترافیک از مسیر دیگری نرود. اگر چند سرور داشته باشید، سریع‌ترین با `urltest` (تگ `split-auto`) انتخاب می‌شود.

</div>

<div dir="rtl">

## دستورات

برای مشاهده تمام دستورات موجود `make` (یا `make help`) را اجرا کنید:

| دستور | توضیح |
| :--- | :--- |
| `make` / `make help` | نمایش فهرست دستورات موجود |
| `make setup` | ساخت `.env` از روی `.env.example` |
| `make sync-projects` | تولید مجدد `docker-compose.override.yaml` از روی `PROJECTS` در `.env` |
| `make add-project P=/path[:name]` | اضافه کردن پوشه به `PROJECTS` در `.env` (اگر روی هاست نباشد ساخته می‌شود) و مانت فوری آن؛ چند مسیر را می‌توان با کاما جدا کرد |
| `make remove-project P=<نام یا /path>` | حذف پروژه از `PROJECTS` و مانت مجدد (پوشه روی هاست حذف نمی‌شود) |
| `make projects` | لیست پروژه‌های `PROJECTS` و وضعیت مانت هر کدام در `t3code` |
| `make up` | همگام‌سازی مسیر پروژه‌ها و اجرای کانتینرها در پس‌زمینه |
| `make build` | همگام‌سازی مسیر پروژه‌ها، ساخت مجدد ایمیج‌ها و اجرای کانتینرها |
| `make update` | به‌روزرسانی `t3`، `claude`، `codex`، `opencode`، `agy`، Playwright MCP و Chromium به آخرین نسخه. فقط `t3code` از نو ساخته و اجرا می‌شود و سشن‌ها، لاگین‌ها و تنظیمات داخل `./data` و volume `t3_userdata` دست نمی‌خورند. پکیج‌هایی که خودتان در `~/.npm-global` نصب کرده‌اید هم آپدیت می‌شوند |
| `make versions` | نمایش نسخه‌ی نصب‌شده‌ی CLIها |
| `make down` | توقف و حذف کانتینرها |
| `make restart` | راه‌اندازی مجدد کانتینرها (دریافت مجدد سابسکریپشن هنگام شروع `singbox`) |
| `make ps` | نمایش وضعیت کانتینرها |
| `make pair` | ساخت لینک ورود T3 Code (مثلاً `make pair TTL=30d`) |
| `make claude` / `make claude-login` | اجرای CLI کلود کد (`claude`) داخل کانتینر `t3code` |
| `make codex-login` | لاگین به Codex با حساب ChatGPT |
| `make opencode` | اجرای OpenCode CLI (`opencode`) داخل کانتینر `t3code` |
| `make agy` / `make agy-login` | اجرای Antigravity CLI (`agy`) و لاگین OAuth گوگل داخل کانتینر `t3code` |
| `make shell` | باز کردن شل تعاملی `bash` داخل کانتینر `t3code` |
| `make root-shell` | باز کردن شل `bash` داخل `t3code` با کاربر روت (مثلاً برای `apt-get install`) |
| `make dashboard` | باز کردن داشبورد وب `sing-box` (Zashboard) در مسیر `http://127.0.0.1:9090/ui` |
| `make firefox` | اجرای Firefox امن‌شده روی پروکسی `127.0.0.1:1080` |
| `make check` | بررسی IP پروکسی میزبان، IP کانتینر، تونل شفاف TUN، DNS و پورت لوکال T3 |
| `make logs` | مشاهده زنده لاگ تمام کانتینرها |
| `make logs-singbox` | مشاهده زنده لاگ کانتینر `singbox` |
| `make logs-t3` | مشاهده زنده لاگ کانتینر `t3code` |
| `make fix-perms` | تنظیم مالکیت پوشه `/workspace` برای کاربر `node` |

## عیب‌یابی

- **بررسی لاگ شروع به کار کانتینرها:**

</div>

```bash
make logs
```

<div dir="rtl">

- **تغییر یا به‌روزرسانی سابسکریپشن در پنل:** دستور `make restart` را اجرا کنید تا `singbox` سابسکریپشن جدید را دانلود و تبدیل کند.
- **تغییر مسیر پروژه‌ها یا متغیرهای `.env`:** پس از ویرایش `.env` دستور `make up` را اجرا کنید تا کانتینر با تنظیمات جدید به‌روز شود.
- **زمان‌بر بودن اولین درخواست:** در شروع کار، `urltest` سرورهای سابسکریپشن را تست سرعت می‌کند و اولین اتصال SSH برقرار می‌شود؛ درخواست‌های بعدی از تونل فعال استفاده می‌کنند.
- **خطای دسترسی یا مانت کلید SSH:** مطمئن شوید `SSH_KEY_FILE` در `.env` به یک کلید خصوصی خواندنی و بدون passphrase روی سیستم میزبان اشاره می‌کند.

</div>
