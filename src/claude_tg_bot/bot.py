"""Single-user Telegram remote for Claude Code."""
import ipaddress
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import bot_media as media
from . import bot_sessions as sessions
from .bot_format import plain_chunks, telegram_html
from .bot_jobs import EFFORTS, MODELS, MODES, State, usage_footer
from .bot_project_ui import ProjectUI
from .bot_shell import child_env, quick_shell, shell_result

TG_HOST = "api.telegram.org"
LABEL = "com.example.claude-telegram-bot"
PAGE_SIZE = 8
ALBUM_DELAY = 2
MENU_BUTTON = "📋 منو"
TOKEN = ""
ALLOWED = ""
TG_IP = ""
_orig_getaddrinfo = socket.getaddrinfo


def load_env(path):
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    os.environ.setdefault(key.strip(), value.strip())
    except FileNotFoundError:
        pass


def _getaddrinfo(host, *args, **kwargs):
    if host == TG_HOST and TG_IP:
        host = TG_IP
    return _orig_getaddrinfo(host, *args, **kwargs)


class TelegramError(OSError):
    def __init__(self, code, description=""):
        super().__init__(f"خطای تلگرام ({code})")
        self.code = code
        self.entity_error = code == 400 and ("can't parse entities" in description.lower()
                                             or "unsupported start tag" in description.lower())


def telegram_request(req, timeout):
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        description = ""
        with exc:
            try:
                description = str(json.load(exc).get("description", ""))
            except (OSError, ValueError, AttributeError):
                pass
        raise TelegramError(exc.code, description) from None
    except (OSError, ValueError):
        # Request and lower-level exception strings can contain the bot URL.
        raise TelegramError("network") from None


def tg(method, *, upload=None, **params):
    url = f"https://{TG_HOST}/bot{TOKEN}/{method}"
    timeout = int(params.get("timeout", 0)) + 30
    if upload:
        data, content_type = upload
        req = urllib.request.Request(url, data=data, headers={"Content-Type": content_type})
        timeout = 120
    else:
        body = {key: json.dumps(value) if isinstance(value, (dict, list)) else value
                for key, value in params.items()}
        req = urllib.request.Request(url, data=urllib.parse.urlencode(body).encode())
    with telegram_request(req, timeout) as resp:
        data = json.load(resp)
    if not data.get("ok"):
        raise TelegramError(data.get("error_code", "?"), str(data.get("description", "")))
    return data["result"]


def kb(rows):
    return {"inline_keyboard": [[{"text": text, "callback_data": data} for text, data in row] for row in rows]}


BACK = kb([[(MENU_BUTTON, "m:menu")]])
MAIN_MENU = kb([
    [("📁 پروژه‌ها", "m:projects"), ("🕘 جلسات اخیر", "m:recent")],
    [("🚀 بالا آوردن پروژه", "m:up")],
    [("⛔ پایین آوردن پروژه", "m:down"), ("🔌 وضعیت پورت‌ها", "m:ports")],
    [("➕ جلسهٔ جدید", "m:new"), ("💬 جلسهٔ فعلی", "m:history")],
    [("🔍 جست‌وجو", "i:search"), ("📥 دریافت فایل", "i:get")],
    [("⚙️ مجوزها", "m:modes"), ("🧠 مدل و تلاش", "m:model")],
    [("⛔ توقف", "m:stopmenu"), ("📬 صف", "m:queue")],
    [("📊 وضعیت", "m:status"), ("💲 مصرف", "m:usage")],
    [("⌨️ فرمان مک", "i:sh"), ("🔄 راه‌اندازی مجدد", "m:restart")],
    [("❔ راهنما", "m:help")],
])
COMMANDS = {
    "start": "شروع", "menu": "منو", "help": "راهنما", "new": "جلسهٔ جدید",
    "status": "وضعیت بات", "restart": "راه‌اندازی مجدد بات", "history": "پیام‌های اخیر جلسه",
    "get": "دریافت فایل با مسیر", "queue": "نمایش صف", "clearqueue": "خالی کردن صف",
    "stop": "توقف کار جلسهٔ فعلی", "model": "انتخاب مدل و سطح تلاش",
    "sh": "اجرای فرمان روی مک", "search": "جست‌وجوی جلسات", "usage": "مصرف امروز",
    "up": "بالا آوردن پروژه و ساخت تونل", "down": "توقف سرویس‌های پروژه",
    "ports": "وضعیت پروژه‌ها و تونل‌ها",
}
HELP = """از منو پروژه و جلسه را انتخاب کنید. متن، عکس، آلبوم و فایل به Claude می‌رسند. ویس غیرفعال است.

/new [path] — جلسهٔ جدید
/history — ۶ پیام آخر
/search <text> — جست‌وجوی جلسه و پروژه
/get <path> — دریافت فایل از مک
/sh <command> — فرمان مک، با تأیید برای فرمان‌های خارج از فهرست سریع
/model — مدل و سطح تلاش
/queue · /clearqueue — نمایش و پاک کردن صف
/stop — توقف کار جلسهٔ فعلی
/status · /usage — وضعیت و مصرف امروز
/up · /down — بالا آوردن پروژه با تونل و توقف سرویس‌های پروژه
/ports — وضعیت همهٔ پروژه‌های پیکربندی‌شده و آدرس تونل‌ها
/restart — راه‌اندازی مجدد بات
/menu · /help — منو و راهنما

تا ۳ جلسه هم‌زمان و تا ۱۰ پیام در صف. سقف فایل ورودی ۲۰ و خروجی ۴۵ مگابایت است."""
STOP_MENU = kb([[("⛔ همین جلسه", "m:stop"), ("⛔ همه", "m:stopall")],
                [("⛔ توقف این جلسه و پاک کردن صف", "m:stopclear")],
                [("🧹 پاک کردن صف", "m:clearqueue"), (MENU_BUTTON, "m:menu")]])
INPUT_HINTS = {"get": "مسیر فایل را در پاسخ به این پیام بفرستید.",
               "search": "عبارت جست‌وجو را در پاسخ به این پیام بفرستید.",
               "sh": "فرمان مک را در پاسخ به این پیام بفرستید."}
HTTP_ERROR = "⚠️ ارتباط با تلگرام برقرار نشد."


def page_items(items, page, prefix):
    last = max(0, (len(items) - 1) // PAGE_SIZE)
    page = min(max(page, 0), last)
    arrows = []
    if page:
        arrows.append(("◀️", f"{prefix}:{page - 1}"))
    if page < last:
        arrows.append(("▶️", f"{prefix}:{page + 1}"))
    return items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], [arrows] if arrows else []


class Bot:
    def __init__(self, root=None):
        self.root = os.path.abspath(root if root is not None else os.getcwd())
        self.inbox = os.path.join(self.root, "inbox")
        self.claude = os.path.expanduser(os.environ.get("CLAUDE_BIN") or "~/.local/bin/claude")
        self.effort_supported = False
        self.started = time.monotonic()
        self.caffeinate = None
        self.state = State(os.path.join(self.root, "state.json"), self)
        self.albums = {}
        self.actions = {}
        self.actions_lock = threading.Lock()
        self.shell_slot = threading.Lock()
        self.project_ui = ProjectUI(self, kb, BACK, page_items)

    @staticmethod
    def log(context, exc):
        print(f"{context}: {type(exc).__name__}", flush=True)

    def report_failure(self, chat, exc, title=None):
        self.log("request", exc)
        prefix = f"⚠️ {title[:70]}\n" if title else "⚠️ "
        if isinstance(exc, TelegramError):
            message = str(exc) if isinstance(exc.code, int) else HTTP_ERROR.lstrip("⚠️ ")
        elif isinstance(exc, ValueError):
            message = str(exc)
        elif isinstance(exc, FileNotFoundError):
            message = "فایل یا فرمان پیدا نشد."
        elif isinstance(exc, PermissionError):
            message = "دسترسی به مسیر یا فرمان ممکن نیست."
        else:
            message = "عملیات کامل نشد."
        try:
            self.send(chat, prefix + message, BACK)
        except Exception as send_error:
            self.log("notify", send_error)

    def send(self, chat, text, markup=None, markdown=False, **options):
        chunks = list(telegram_html(text or "(خالی)")) if markdown else []
        if not chunks:
            chunks = [(None, part) for part in plain_chunks(text or "(خالی)")]
        last = None
        for index, (formatted, plain) in enumerate(chunks):
            extra = dict(options)
            if markup and index == len(chunks) - 1:
                extra["reply_markup"] = markup
            if formatted:
                try:
                    last = tg("sendMessage", chat_id=chat, text=formatted, parse_mode="HTML", **extra)
                    continue
                except TelegramError as exc:
                    if not exc.entity_error:
                        raise
            last = tg("sendMessage", chat_id=chat, text=plain, **extra)
        return last["message_id"]

    def edit(self, chat, msg_id, text, markup=None):
        extra = {} if markup is None else {"reply_markup": markup}
        try:
            tg("editMessageText", chat_id=chat, message_id=msg_id, text=next(plain_chunks(text)), **extra)
        except TelegramError as exc:
            if markup is not None:
                self.log("project status", exc)

    def delete(self, chat, msg_id):
        try:
            tg("deleteMessage", chat_id=chat, message_id=msg_id)
        except TelegramError:
            pass

    def remember(self, chat, kind, value, ttl=1800):
        with self.actions_lock:
            now = time.monotonic()
            self.actions = {k: entry for k, entry in self.actions.items() if entry[0] > now}
            if len(self.actions) >= 300:
                del self.actions[next(iter(self.actions))]
            token = secrets.token_hex(8)
            self.actions[token] = (now + ttl, chat, kind, value)
            return token

    def recall(self, chat, kind, token, consume=True):
        with self.actions_lock:
            entry = self.actions.get(token)
            if entry and entry[0] > time.monotonic() and entry[1:3] == (chat, kind):
                if consume:
                    del self.actions[token]
                return entry[3]
        return None

    def show_menu(self, chat):
        session = self.state.selected
        with self.state.lock:
            mode, model, effort = self.state.mode, self.state.model, self.state.effort
        effort = (effort or "پیش‌فرض") if self.effort_supported else "در دسترس نیست"
        current = session.title[:100] if session else "—"
        self.send(chat, f"📋 منو\nجلسهٔ فعلی: {current}\nمجوز: {MODES[mode]}\n"
                       f"مدل: {model} · تلاش: {effort}", MAIN_MENU)

    def show_projects(self, chat, prefix="p", page=0):
        items, nav = page_items(sessions.projects(), page, f"l:{prefix}")
        rows = [[(f"📁 {sessions.project_name(cwd, group[0]['title'])[:55]} ({len(group)})",
                  f"{prefix}:{sessions.project_key(cwd)}")] for cwd, group in items]
        label = "پروژه‌ها" if prefix == "p" else "جلسهٔ جدید در کدام پروژه؟"
        self.send(chat, label if rows else label + "\nپروژه‌ای پیدا نشد.", kb(rows + nav + [[(MENU_BUTTON, "m:menu")]]))

    @staticmethod
    def find_project(key):
        return next(((cwd, group) for cwd, group in sessions.projects()
                     if sessions.project_key(cwd) == key), (None, []))

    def show_sessions(self, chat, items, page, prefix, label, extras=(), show_project=False):
        items, nav = page_items(items, page, prefix)
        rows = []
        for item in items:
            sid = item["id"]
            if len(f"o:{sid}".encode()) > 64:
                continue
            title = item["title"].replace("\n", " ")[:35]
            detail = sessions.project_name(item["cwd"], title)[:20] if show_project else sessions.stamp(item["mtime"])
            rows.append([(f"{title} · {detail}", f"o:{sid}")])
        self.send(chat, label if rows else label + "\nجلسه‌ای پیدا نشد.",
                  kb(rows + nav + list(extras) + [[(MENU_BUTTON, "m:menu")]]))

    def show_project(self, chat, key, page=0):
        cwd, group = self.find_project(key)
        if not group:
            self.send(chat, "پروژه پیدا نشد.", BACK)
            return
        label = f"📁 {sessions.project_name(cwd, group[0]['title'])}\n{cwd}"
        extras = [[("➕ جلسهٔ جدید اینجا", f"n:{key}"), ("🔙 پروژه‌ها", "m:projects")]]
        self.show_sessions(chat, group, page, f"p:{key}", label, extras)

    def show_recent(self, chat, page=0):
        self.show_sessions(chat, sessions.all_sessions(), page, "r", "🕘 جلسات اخیر", show_project=True)

    def show_search(self, chat, query, token=None, page=0):
        if not token:
            token = self.remember(chat, "search", query)
        self.show_sessions(chat, sessions.search(query), page, f"f:{token}", f"🔍 {query[:160]}", show_project=True)

    def show_history(self, chat, session=None, opened=False):
        session = session or self.state.selected
        if session is None:
            self.send(chat, "جلسه‌ای باز نیست.", MAIN_MENU)
            return
        header = f"✅ باز شد: {session.title}" if opened else f"🕘 {session.title}"
        if opened:
            header += f"\n📁 {sessions.project_name(session.cwd, session.title)}"
        history = sessions.history(session.id)
        labels = {"user": "👤 شما", "assistant": "🤖 Claude"}
        body = "\n\n".join(f"{labels[role]}\n{text}" for role, text in history)
        self.send(chat, header + "\n\n" + (body or "پیامی در تاریخچه پیدا نشد."), BACK)

    def open_session(self, chat, sid):
        item = next((item for item in sessions.all_sessions() if item["id"] == sid), None)
        if item is None:
            self.send(chat, "جلسه پیدا نشد.", BACK)
            return
        session = sessions.Session(sid, item["cwd"], item["title"])
        self.state.choose(session)
        self.show_history(chat, session, opened=True)

    def new_session(self, chat, path):
        cwd = os.path.realpath(os.path.expanduser(path)) if path else None
        if not cwd or not os.path.isdir(cwd):
            self.send(chat, "این پوشه وجود ندارد.", BACK)
            return
        title = f"جلسهٔ جدید · {sessions.project_name(cwd)}"
        self.state.choose(sessions.Session(None, cwd, title))
        self.send(chat, f"➕ {title}\nپیام اول را بفرستید.", kb([[("❌ لغو", "m:cancelnew")]]))

    def show_modes(self, chat):
        rows = [[(("✅ " if mode == self.state.mode else "") + label, f"c:{mode}")]
                for mode, label in MODES.items()]
        self.send(chat, "سطح دسترسی Claude", kb(rows + [[(MENU_BUTTON, "m:menu")]]))

    def show_model(self, chat):
        rows = [[(("✅ " if model == self.state.model else "") + model, f"v:{model}") for model in MODELS]]
        label = "🧠 مدل و سطح تلاش"
        if self.effort_supported:
            rows.append([(("✅ " if effort == self.state.effort else "") + (effort or "پیش‌فرض"),
                          f"e:{effort}") for effort in ("", *EFFORTS)])
        else:
            label += "\nگزینهٔ تلاش در Claude CLI در دسترس نیست."
        self.send(chat, label, kb(rows + [[(MENU_BUTTON, "m:menu")]]))

    def show_status(self, chat):
        uptime = int(time.monotonic() - self.started)
        awake = self.caffeinate is not None and self.caffeinate.poll() is None
        with self.state.lock:
            session = self.state.selected
            title = session.title if session else "—"
            queued = len(self.state.queue)
            active = [job.turn.session.title[:70] for job in self.state.jobs.values()]
            mode = self.state.mode
        lines = [f"⏱ زمان اجرا: {uptime // 3600} ساعت و {uptime % 3600 // 60} دقیقه و {uptime % 60} ثانیه",
                 f"جلسهٔ فعلی: {title}", f"مجوز: {MODES[mode]}", f"در صف: {queued}",
                 f"caffeinate: {'روشن' if awake else 'خاموش'}", f"جلسه‌های مشغول: {len(active)}"]
        self.send(chat, "\n".join(lines + active), BACK)

    def show_queue(self, chat):
        with self.state.lock:
            items = [f"{i}. {item.session.title[:55]} · {item.label}" for i, item in enumerate(self.state.queue, 1)]
        rows = [[("🧹 پاک کردن صف", "m:clearqueue"), (MENU_BUTTON, "m:menu")]]
        self.send(chat, "\n".join(items) or "صف خالی است.", kb(rows))

    def clear_queue(self, chat):
        with self.state.lock:
            count = len(self.state.queue)
            self.state.queue.clear()
        self.albums.clear()
        self.send(chat, f"🧹 {count} پیام از صف پاک شد.", BACK)

    def stop(self, chat, *, all_jobs=False, clear=False):
        count = self.state.stop(all_jobs, clear)
        message = f"⛔ درخواست توقف برای {count} کار ارسال شد." if count else "کاری در حال اجرا نیست."
        if clear:
            self.albums.clear()
            message += "\n🧹 صف پاک شد."
        self.send(chat, message, BACK)

    def show_usage(self, chat):
        u = self.state.totals()
        self.send(chat, f"مصرف امروز (زمان مک)\n{usage_footer(u)}\n"
                        f"توکن ورودی: {u['input']:,} · خروجی: {u['output']:,}\n"
                        f"خواندن کش: {u['cache_read']:,} · ساخت کش: {u['cache_create']:,}", BACK)

    def restart(self, chat):
        self.send(chat, "🔄 بات در حال راه‌اندازی مجدد است…")
        subprocess.Popen(["/bin/launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{LABEL}"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, env=child_env())

    def submit(self, turn):
        position = self.state.submit(turn)
        if position is None:
            self.send(turn.chat, "صف پر است (۱۰ پیام).", BACK)
        elif position:
            self.send(turn.chat, f"در صف ({position})")
        return position

    def send_file(self, chat, path):
        data = media.file_payload(path, self.root)
        if path.suffix.lower() in media.IMAGE_EXT and len(data) < media.OFFER_LIMIT:
            try:
                tg("sendPhoto", upload=media.multipart(chat, "photo", path.name, data))
                return
            except TelegramError as exc:
                if exc.code != 400:
                    raise
        tg("sendDocument", upload=media.multipart(chat, "document", path.name, data))

    def get_file(self, chat, arg):
        session = self.state.selected
        path = media.checked_path(arg, session.cwd if session else None, self.root)
        self.background(chat, self.send_file, chat, path)

    def receive(self, messages):
        def get_remote(file_id):
            return tg("getFile", file_id=file_id)

        def open_remote(path):
            path = urllib.parse.quote(path, safe="/")
            return telegram_request(f"https://{TG_HOST}/file/bot{TOKEN}/{path}", 120)

        return media.media_prompt(messages, self.inbox, get_remote, open_remote)

    def accept_media(self, chat, msg):
        # Voice is rejected immediately even if there is no selected session.
        item, _, _ = media.incoming_file(msg)
        if (item.get("file_size") or 0) > media.DOWNLOAD_LIMIT:
            self.send(chat, "حجم هر فایل باید حداکثر ۲۰ مگابایت باشد.", BACK)
            return
        group = msg.get("media_group_id")
        key = (chat, group)
        if group and key in self.albums:
            _, turn = self.albums[key]
            turn.media += (msg,)
            self.albums[key] = (time.monotonic() + ALBUM_DELAY, turn)
            return
        session = self.state.selected
        if not session:
            self.send(chat, "اول یک جلسه یا پروژه انتخاب کنید.", MAIN_MENU)
            return
        turn = self.state.turn(chat, session, media=(msg,), ready=not group)
        if group:
            # Reserve the FIFO position as soon as the first album item arrives.
            position = self.state.submit(turn)
            if position is None:
                self.send(chat, "صف پر است (۱۰ پیام).", BACK)
                return
            self.albums[key] = (time.monotonic() + ALBUM_DELAY, turn)
            self.send(chat, f"در صف ({position})")
        else:
            self.submit(turn)

    def flush_albums(self):
        now = time.monotonic()
        for key, (deadline, turn) in list(self.albums.items()):
            if deadline <= now:
                del self.albums[key]
                try:
                    self.state.release(turn)
                except Exception as exc:
                    self.report_failure(turn.chat, exc)

    def send_result(self, chat, title, result, paths, cwd):
        rows, seen = [], set()
        for value in paths:
            try:
                path = media.checked_path(value, cwd, self.root, media.OFFER_LIMIT - 1)
            except (OSError, RuntimeError, ValueError):
                continue
            if path in seen or path.suffix.lower() not in media.OFFER_EXT:
                continue
            seen.add(path)
            token = self.remember(chat, "file", path)
            rows.append([(f"📎 {path.name[:55]}", f"a:{token}")])
            if len(rows) == 5:
                break
        heading = "💬 " + " ".join(title.splitlines())[:70]
        self.send(chat, heading + "\n\n" + result, kb(rows + [[(MENU_BUTTON, "m:menu")]]), markdown=True)

    def show_approval(self, chat, session, denials, rules, token, cwd):
        lines = [f"🔒 {session.title[:70]} · درخواست‌های ردشده"]
        for denial in denials:
            args = json.dumps(denial.get("tool_input"), ensure_ascii=False)
            lines.append(f"{denial.get('tool_name', '?')} · {args[:450]}{'…' if len(args) > 450 else ''}")
        rows = [[("❌ رد", f"d:{token}")]]
        if rules and token:
            lines += ["", f"پوشهٔ اجرا: {cwd}", "مجوزهای یک اجرای بعدی:", *rules]
            if session.id:
                rows[0].insert(0, ("✅ اجازه بده و ادامه", f"y:{token}"))
        else:
            lines.append("\nادامه با مجوز محدود برای این نتیجه در دسترس نیست.")
        self.send(chat, "\n".join(lines), kb(rows + [[(MENU_BUTTON, "m:menu")]]))

    def background(self, chat, work, *args):
        def worker():
            try:
                work(*args)
            except Exception as exc:
                self.report_failure(chat, exc)
        threading.Thread(target=worker, daemon=True).start()

    def shell(self, chat, command):
        session = self.state.selected
        if not session or not session.cwd or not os.path.isdir(session.cwd):
            self.send(chat, "ابتدا جلسه‌ای با پوشهٔ معتبر باز کنید.", BACK)
            return
        cwd = session.cwd
        quick = quick_shell(command, cwd, self.root)
        if quick:
            self.background(chat, self.execute_shell, chat, quick, cwd)
            return
        token = self.remember(chat, "shell", (command, cwd), ttl=300)
        self.send(chat, f"⌨️ اجرای فرمان در {cwd}\n{command}",
                  kb([[("✅ اجرا", f"x:{token}"), ("❌", f"z:{token}")]]))

    def execute_shell(self, chat, command, cwd):
        if not self.shell_slot.acquire(blocking=False):
            self.send(chat, "فرمان دیگری در حال اجراست.", BACK)
            return
        try:
            status, output = shell_result(command, cwd, self.inbox)
            self.send(chat, f"⌨️ {sessions.project_name(cwd)} · {status}\n```\n{output}\n```", BACK)
        finally:
            self.shell_slot.release()

    def ask_input(self, chat, kind):
        nonce = self.remember(chat, "input", kind)
        # Bind replies to the exact prompt message, using Telegram's assigned ID.
        message_id = self.send(chat, INPUT_HINTS[kind], {"force_reply": True, "selective": True})
        with self.actions_lock:
            entry = self.actions.pop(nonce, None)
            if entry:
                self.actions[f"reply:{message_id}"] = entry

    def run_input(self, chat, kind, arg):
        if not arg:
            self.ask_input(chat, kind)
        elif kind == "search":
            self.show_search(chat, arg)
        elif kind == "get":
            self.get_file(chat, arg)
        elif kind == "sh":
            self.shell(chat, arg)

    def handle_text(self, chat, msg):
        text = msg["text"]
        words = text.strip().split(maxsplit=1)
        command = words[0] if words else ""
        arg = words[1] if len(words) > 1 else ""
        command = command.split("@", 1)[0]
        if text == MENU_BUTTON or command in ("/start", "/menu"):
            if command == "/start":
                self.send(chat, "سلام 👋", {"keyboard": [[{"text": MENU_BUTTON}]], "resize_keyboard": True})
            self.show_menu(chat)
        elif command in ("/search", "/get", "/sh"):
            self.run_input(chat, command[1:], arg.strip())
        elif command == "/new":
            self.new_session(chat, arg.strip()) if arg.strip() else self.show_projects(chat, "n")
        elif command in ("/up", "/down", "/ports"):
            self.project_ui.command(chat, command[1:])
        elif command.startswith("/"):
            actions = {
                "/help": lambda: self.send(chat, HELP, BACK),
                "/status": lambda: self.show_status(chat), "/restart": lambda: self.restart(chat),
                "/history": lambda: self.show_history(chat), "/queue": lambda: self.show_queue(chat),
                "/clearqueue": lambda: self.clear_queue(chat), "/stop": lambda: self.stop(chat),
                "/model": lambda: self.show_model(chat), "/usage": lambda: self.show_usage(chat),
            }
            actions.get(command, lambda: self.send(chat, "دستور ناشناخته.", BACK))()
        elif reply := self.recall(chat, "input", f"reply:{(msg.get('reply_to_message') or {}).get('message_id')}"):
            self.run_input(chat, reply, text.strip())
        elif session := self.state.selected:
            self.submit(self.state.turn(chat, session, text=text))
        else:
            self.send(chat, "اول یک جلسه یا پروژه انتخاب کنید.", MAIN_MENU)

    def handle_callback(self, chat, data):
        kind, _, arg = data.partition(":")
        if kind in ("pp", "pj"):
            self.project_ui.callback(chat, kind, arg)
        elif kind == "m" and arg in ("up", "down", "ports"):
            self.project_ui.command(chat, arg)
        elif kind == "m":
            actions = {
                "menu": self.show_menu, "projects": self.show_projects, "recent": self.show_recent,
                "new": lambda c: self.show_projects(c, "n"), "history": self.show_history,
                "modes": self.show_modes, "model": self.show_model, "queue": self.show_queue,
                "clearqueue": self.clear_queue, "status": self.show_status, "usage": self.show_usage,
                "restart": self.restart, "stop": self.stop,
                "stopall": lambda c: self.stop(c, all_jobs=True), "stopclear": lambda c: self.stop(c, clear=True),
                "stopmenu": lambda c: self.send(c, "توقف کار", STOP_MENU),
                "help": lambda c: self.send(c, HELP, BACK), "cancelnew": self.cancel_new,
            }
            if arg in actions:
                actions[arg](chat)
        elif kind == "i" and arg in INPUT_HINTS:
            self.ask_input(chat, arg)
        elif kind == "l":
            prefix, _, page = arg.partition(":")
            if prefix in ("p", "n") and page.isascii() and page.isdecimal():
                self.show_projects(chat, prefix, int(page))
        elif kind == "p":
            key, _, page = arg.partition(":")
            self.show_project(chat, key, int(page) if page.isascii() and page.isdecimal() else 0)
        elif kind == "r" and arg.isascii() and arg.isdecimal():
            self.show_recent(chat, int(arg))
        elif kind == "f":
            token, _, page = arg.partition(":")
            query = self.recall(chat, "search", token, consume=False)
            if query and page.isascii() and page.isdecimal():
                self.show_search(chat, query, token, int(page))
            elif not query:
                self.send(chat, "جست‌وجو منقضی شده است.", BACK)
        elif kind == "o":
            self.open_session(chat, arg)
        elif kind == "n":
            self.new_session(chat, self.find_project(arg)[0])
        elif kind == "c" and arg in MODES:
            self.setting(chat, "mode", arg)
        elif kind == "v" and arg in MODELS:
            self.setting(chat, "model", arg)
        elif kind == "e" and self.effort_supported and arg in ("", *EFFORTS):
            self.setting(chat, "effort", arg)
        elif kind == "a":
            path = self.recall(chat, "file", arg, consume=False)
            if path:
                self.background(chat, self.send_file, chat, path)
            else:
                self.send(chat, "پیوند فایل منقضی شده است.", BACK)
        elif kind in ("x", "z"):
            request = self.recall(chat, "shell", arg)
            if not request:
                self.send(chat, "درخواست فرمان منقضی شده است.", BACK)
            elif kind == "z":
                self.send(chat, "❌ لغو شد.", BACK)
            else:
                self.background(chat, self.execute_shell, chat, *request)
        elif kind in ("y", "d"):
            self.send(chat, self.state.decide(chat, arg, kind == "y"), BACK)

    def cancel_new(self, chat):
        with self.state.lock:
            self.state.draft = None
        self.show_menu(chat)

    def setting(self, chat, name, value):
        with self.state.lock:
            setattr(self.state, name, value)
            self.state.save()
        self.show_modes(chat) if name == "mode" else self.show_model(chat)

    def dispatch(self, update):
        cb = update.get("callback_query")
        msg = (cb or update).get("message") or {}
        chat = msg.get("chat", {}).get("id")
        sender = (cb or msg).get("from", {}).get("id")
        if chat is None:
            return
        try:
            if not ALLOWED:
                if not cb:
                    self.send(chat, f"chat_id شما: {chat}\nدر .env به‌صورت TELEGRAM_ALLOWED_CHAT_ID بگذارید.")
                return
            if str(chat) != ALLOWED or str(sender) != ALLOWED:
                return
            if cb:
                try:
                    tg("answerCallbackQuery", callback_query_id=cb["id"])
                except TelegramError as exc:
                    if exc.code != 400:
                        raise
                self.handle_callback(chat, cb.get("data") or "")
            elif msg.get("text"):
                self.handle_text(chat, msg)
            elif any(key in msg for key in ("photo", "voice", "audio", "document")):
                self.accept_media(chat, msg)
        except Exception as exc:
            self.report_failure(chat, exc)

    def poll(self):
        offset = None
        while True:
            self.flush_albums()
            params = {"timeout": 1 if self.albums else 50, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                params["offset"] = offset
            try:
                updates = tg("getUpdates", **params)
                if not isinstance(updates, list):
                    raise ValueError("unexpected Telegram update response")
            except Exception as exc:
                self.log("poll", exc)
                time.sleep(2 if self.albums else 5)
                continue
            for update in updates:
                try:
                    offset = update["update_id"] + 1
                    self.dispatch(update)
                except Exception as exc:
                    self.log("update", exc)


def main():
    global TOKEN, ALLOWED, TG_IP
    root = os.getcwd()
    load_env(os.path.join(root, ".env"))
    TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    ALLOWED = os.environ.get("TELEGRAM_ALLOWED_CHAT_ID", "").strip()
    TG_IP = os.environ.get("TELEGRAM_API_IP", "").strip()
    if not TOKEN:
        sys.exit("Set TELEGRAM_BOT_TOKEN in the environment or the working directory's .env file.")
    if TG_IP:
        try:
            ipaddress.ip_address(TG_IP)
        except ValueError:
            sys.exit("TELEGRAM_API_IP must be an IPv4 or IPv6 address.")
    bot = Bot(root)
    bot.project_ui.startup()

    def exit_signal(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, exit_signal)
    if TG_IP:
        socket.getaddrinfo = _getaddrinfo
    try:
        try:
            bot.caffeinate = subprocess.Popen(["/usr/bin/caffeinate", "-is", "-w", str(os.getpid())],
                                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL, env=child_env())
        except OSError as exc:
            bot.log("caffeinate", exc)
        try:
            help_output = subprocess.run([bot.claude, "--help"], cwd=bot.root, env=child_env(),
                                         capture_output=True, text=True, timeout=10)
            bot.effort_supported = help_output.returncode == 0 and "--effort <" in help_output.stdout
        except (OSError, subprocess.SubprocessError) as exc:
            bot.log("claude --help", exc)
        media.clean_inbox(bot.inbox, time.time())
        try:
            tg("setMyCommands", commands=[{"command": cmd, "description": desc} for cmd, desc in COMMANDS.items()])
        except (OSError, ValueError) as exc:
            bot.log("setMyCommands", exc)
        print(f"bot up; allowed chat configured: {bool(ALLOWED)}", flush=True)
        bot.poll()
    finally:
        if TG_IP:
            socket.getaddrinfo = _orig_getaddrinfo
        bot.state.shutdown()
        if bot.caffeinate is not None and bot.caffeinate.poll() is None:
            try:
                bot.caffeinate.terminate()
                bot.caffeinate.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired) as exc:
                bot.log("caffeinate exit", exc)


if __name__ == "__main__":
    main()
