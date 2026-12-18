"""Telegram menus and confirmation flow for project operations."""
from dataclasses import dataclass, field, replace
import os

from .bot_format import plain_chunks
from .bot_project_failure import ProjectFailure, build_prompt, redact
from .bot_project_runtime import listeners, listening_process
from .bot_projects import DOWN_CHOICES, Projects, RestartNeeded, down_selection
from .bot_sessions import Session


class RepairSession(Session):
    @property
    def key(self):
        return super().key if self.id else ("repair", id(self))


@dataclass
class Progress:
    chat: int
    key: str
    name: str
    message: int
    steps: dict = field(default_factory=dict)
    accepted: dict = field(default_factory=dict)

    def text(self):
        return "\n".join([f"🚀 {self.name}", *[f"{status} {step}" for step, status in self.steps.items()]])


class ProjectUI:
    def __init__(self, bot, keyboard, back, page_items):
        self.bot, self.kb, self.back, self.page_items = bot, keyboard, back, page_items
        self.projects = Projects(bot.root)
        self.flows = {}

    def startup(self):
        for name, work in (("projects.json", self.projects.profiles),
                           ("state_projects.json", lambda: self.projects.state.live(persist=True))):
            try:
                work()
            except (OSError, ValueError) as exc:
                self.bot.log(name, exc)

    def token(self, chat, label, action, *args):
        nonce = self.bot.remember(chat, "project-action", (action, args))
        return label, f"pj:{nonce}"

    def command(self, chat, action, page=0):
        if action == "ports":
            self.bot.background(chat, self.ports, chat)
            return
        profiles = self.projects.profiles()
        items, nav = self.page_items(list(profiles.items()), page, f"pp:{action}")
        method = "up" if action == "up" else "choose_down"
        rows = [[self.token(chat, project["name"][:55], method, key)] for key, project in items]
        label = "کدام پروژه بالا بیاید؟" if action == "up" else "کدام پروژه متوقف شود؟"
        self.bot.send(chat, label if items else "پروژه‌ای تعریف نشده است.",
                      self.kb(rows + nav + [[("📋 منو", "m:menu")]]))

    def callback(self, chat, kind, value):
        if kind == "pp":
            action, _, page = value.partition(":")
            if action in ("up", "down") and page.isascii() and page.isdecimal() and len(page) <= 8:
                self.command(chat, action, int(page))
            return
        entry = self.bot.recall(chat, "project-action", value, consume=False)
        if entry is None:
            self.bot.send(chat, "این درخواست منقضی شده است.", self.back)
            return
        action, args = entry
        if action == "repair":
            if self.repair(chat, *args) is not None:
                self.bot.recall(chat, "project-action", value)
            return
        self.bot.recall(chat, "project-action", value)
        work = {"up": self.run_up, "restart_preview": self.restart_preview, "skip": self.skip,
                "restart": self.confirm_restart, "choose_down": self.choose_down,
                "confirm_down": self.confirm_down, "down": self.run_down}[action]
        self.bot.background(chat, work, chat, *args)

    def profile(self, key):
        project = self.projects.profiles().get(key)
        if project is None:
            raise ValueError("پروژه در projects.json پیدا نشد.")
        return project

    def ports(self, chat):
        profiles = self.projects.profiles()
        self.bot.send(chat, "\n\n".join(self.projects.status(profiles)) or "پروژه‌ای تعریف نشده است.", self.back)

    def edit(self, flow, text, rows=()):
        # Keep each update in a single Telegram message and clear old controls on resume.
        visible = next(plain_chunks(text, 3950))
        if visible != text:
            visible += "\n…"
        self.bot.edit(flow.chat, flow.message, visible, self.kb(rows))

    def notify(self, flow, step, status):
        flow.steps[step] = status
        self.edit(flow, flow.text())

    def busy(self, chat):
        if self.projects.slot.acquire(blocking=False):
            return False
        self.bot.send(chat, "عملیات دیگری برای پروژه‌ها در حال اجراست. دوباره تلاش کنید.", self.back)
        return True

    def current(self, flow):
        if self.flows.get(flow.key) is not flow:
            raise ValueError("این درخواست قدیمی است. دوباره /up را بزنید.")

    def run_up(self, chat, key, flow=None, *, skip=None, confirmed=None):
        if self.busy(chat):
            return
        try:
            project = self.profile(key)
            if flow is None:
                message = self.bot.send(chat, f"🚀 {project['name']}\n⏳ بررسی وضعیت")
                flow = Progress(chat, key, project["name"], message)
                self.flows[key] = flow
            else:
                self.current(flow)
                flow.steps.clear()
                if skip:
                    flow.accepted[skip.step.part["id"]] = skip
            try:
                result = self.projects.up(key, project, lambda *args: self.notify(flow, *args),
                                          accepted=flow.accepted, confirmed=confirmed)
            except ProjectFailure as error:
                self.failure(flow, project, error)
            else:
                if isinstance(result, RestartNeeded):
                    self.restart_offer(flow, result)
                else:
                    self.edit(flow, result + "\n\n" + flow.text())
                    self.flows.pop(flow.key, None)
        finally:
            self.projects.slot.release()

    def failure(self, flow, project, error, *, stopping=False):
        flow.steps[error.step.label] = "❌"
        self.edit(flow, flow.text() + "\n⏳ آماده‌سازی گزارش خطا")
        prompt = build_prompt(project, error, stopping=stopping)
        visible = next(plain_chunks(prompt, 3200))
        if visible != prompt:
            visible += "\n… متن کامل به Claude فرستاده می‌شود."
        rows = [[self.token(flow.chat, "🛠 بده به Claude تا درست کند", "repair",
                            flow.key, error.step, prompt, stopping)]]
        self.edit(flow, flow.text() + "\n\n" + visible, rows)
        self.flows.pop(flow.key, None)

    def restart_offer(self, flow, request):
        if request.owner is None:
            note = "فرانت از قبل اجرا شده است. آدرس API زمان شروع تنظیم شده و ممکن است localhost باشد."
        else:
            note = "فرانت با تنظیمات اجرای قبلی بالا است و آدرس تونل جدید هنوز در آن اعمال نشده است."
        rows = [[self.token(flow.chat, "♻️ ری‌استارت با آدرس تونل", "restart_preview", flow, request)],
                [self.token(flow.chat, "➡️ بدون ری‌استارت", "skip", flow, request)]]
        self.edit(flow, flow.text() + "\n\n" + note, rows)

    def skip(self, chat, flow, request):
        self.run_up(chat, flow.key, flow, skip=request)

    def restart_preview(self, chat, flow, request):
        if self.busy(chat):
            return
        try:
            self.current(flow)
            project = self.profile(flow.key)
            step = replace(request.step, command=listeners(request.step.port, pids=True),
                           label=request.step.part["id"] + " · شناسایی فرایند")
            try:
                listener = self.projects.run_step(step, lambda: listening_process(step.port))
            except ProjectFailure as exc:
                self.failure(flow, project, exc)
                return
            owner, command = listener
            label = "✅ تأیید توقف دستی در مک" if request.owner is None else "✅ تأیید توقف و اجرای دوباره"
            rows = [[self.token(chat, label, "restart", flow, request, listener)],
                    [self.token(chat, "➡️ بدون ری‌استارت", "skip", flow, request)]]
            note = ("برای اجرای دوباره، فرانت را از ترمینال مک متوقف کنید."
                    if request.owner is None else "توقف این فرایند را تأیید کنید.")
            self.edit(flow, flow.text() + f"\n\nفرایند شنونده روی پورت {step.port} · PID {owner.pid}"
                      f"\n{redact(command)[:1200]}\n\n{note}", rows)
        finally:
            self.projects.slot.release()

    def confirm_restart(self, chat, flow, request, listener):
        if request.owner is None:
            self.current(flow)
            rows = [[self.token(chat, "🔁 دوباره /up", "up", flow.key)]]
            self.edit(flow, "فرانت را در ترمینال مک با Ctrl+C متوقف کنید و سپس دوباره /up را بزنید.", rows)
            return
        self.run_up(chat, flow.key, flow, confirmed=(request, listener))

    def repair(self, chat, key, step, prompt, stopping=False):
        project = self.profile(key)
        part = next((p for p in project["parts"] if p["id"] == step.part["id"]), None)
        if not part or self.projects.step(key, part).cwd != step.cwd or not os.path.isdir(step.cwd):
            raise ValueError("پوشهٔ اجرای جزء در دسترس نیست یا تغییر کرده است.")
        session = RepairSession(None, step.cwd, f"رفع خطا · {project['name']} · {part['id']}")
        turn = self.bot.state.turn(chat, session, text=prompt, required_cwd=step.cwd,
                                   on_finish=lambda: self.retry(chat, key, stopping))
        return self.bot.submit(turn)

    def retry(self, chat, key, stopping=False):
        label, action = ("🔁 دوباره /down", "choose_down") if stopping else ("🔁 دوباره /up", "up")
        rows = [[self.token(chat, label, action, key)]]
        self.bot.send(chat, "نوبت Claude پایان یافت.", self.kb(rows))

    @staticmethod
    def describe(record):
        labels = {"cmd": "فرایند", "tunnel": "تونل", "docker": "Compose"}
        description = f"• {record['part']} · {labels[record['kind']]}"
        if record["kind"] == "tunnel":
            description += f" {record['exposure']} · {record.get('url') or 'در انتظار آدرس'}"
        if record["kind"] == "docker" and not record.get("containers"):
            description += " · مالکیت کانتینر قابل تأیید نیست"
        return description

    def choose_down(self, chat, key):
        project = self.profile(key)
        records = [rec for rec in self.projects.state.live().values()
                   if rec["project"] == key and (rec["kind"] != "docker" or rec.get("containers"))]
        if not records:
            self.bot.send(chat, f"{project['name']}\nبات چیزی برای توقف ثبت نکرده است.", self.back)
            return
        rows = [[self.token(chat, label, "confirm_down" if choice == "all" else "down", key, choice)]
                for choice, label in DOWN_CHOICES.items()]
        self.bot.send(chat, "\n".join([project["name"], *map(self.describe, records)]), self.kb(rows))

    def confirm_down(self, chat, key, choice):
        self.profile(key)
        selected = down_selection(self.projects.state.live(), key, choice)
        if not selected:
            self.bot.send(chat, "موردی برای توقف وجود ندارد.", self.back)
            return
        rows = [[self.token(chat, "✅ تأیید توقف همه", "down", key, choice, selected)], [("❌ لغو", "m:menu")]]
        lines = ["توقف این موارد را تأیید کنید."]
        lines.extend(self.describe(rec) for _, rec in selected)
        self.bot.send(chat, "\n".join(lines), self.kb(rows))

    def run_down(self, chat, key, choice, confirmed=None):
        if self.busy(chat):
            return
        try:
            project = self.profile(key)
            self.flows.pop(key, None)
            try:
                stopped = self.projects.down(key, choice, confirmed, project=project)
            except ProjectFailure as error:
                message = self.bot.send(chat, f"⛔ {project['name']}\n⏳ آماده‌سازی گزارش خطا")
                self.failure(Progress(chat, key, project["name"], message), project, error, stopping=True)
                return
            message = "✅ متوقف شد.\n" + "\n".join(stopped) if stopped else "موردی برای توقف وجود ندارد."
            self.bot.send(chat, message, self.back)
        finally:
            self.projects.slot.release()
