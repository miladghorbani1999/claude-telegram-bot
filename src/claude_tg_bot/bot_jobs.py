"""Schedule Claude turns and keep session selection independent of workers."""
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date
import json
import math
import os
import re
import secrets
import signal
import subprocess
import threading
import time

from .bot_sessions import Session, text_of
from .bot_shell import approval_rule, child_env, kill_group

MODES = {
    "bypassPermissions": "🔓 دسترسی کامل",
    "acceptEdits": "✏️ ویرایش خودکار",
    "plan": "🧭 فقط برنامه‌ریزی",
    "default": "🔒 پیش‌فرض",
}
MODELS = ("default", "opus", "sonnet", "haiku")
EFFORTS = ("low", "medium", "high", "xhigh")
MAX_QUEUE = 10
MAX_JOBS = 3
JOB_TIMEOUT = 3600
STATUS_INTERVAL = 3
HINT = ("You are being driven remotely from a phone via Telegram. Keep replies concise. "
        "If you need a decision or information from the user, ask it in plain text at the "
        "end of your reply and stop; the user will answer in the next message.")
RATE_LIMIT = re.compile(r"\b(?:usage|rate)[ -]limit\b|\btoo many requests\b|\b(?:HTTP|status)\s*[:=]?\s*429\b", re.I)


def number(value):
    return value if type(value) in (int, float) and 0 <= value < 1e15 and math.isfinite(value) else 0


def usage_of(result):
    usage = result.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    return {"cost": number(result.get("total_cost_usd")),
            "ms": number(result.get("duration_ms")), "turns": int(number(result.get("num_turns"))),
            "input": int(number(usage.get("input_tokens"))),
            "output": int(number(usage.get("output_tokens"))),
            "cache_read": int(number(usage.get("cache_read_input_tokens"))),
            "cache_create": int(number(usage.get("cache_creation_input_tokens")))}


def usage_footer(usage):
    return f"⏱ {usage['ms'] / 1000:.0f}s · 💲{usage['cost']:.2f} · {usage['turns']} turns"


def limited(result, diagnostics):
    errors = result.get("errors") or []
    texts = [str(result.get("result") or ""), str(errors), diagnostics]
    return (any(RATE_LIMIT.search(text) for text in texts)
            or bool(re.search(r"\b429\b", diagnostics + str(errors)))
            or (result.get("is_error") and bool(re.search(r"\b429\b", texts[0])))
            or texts[0].strip() == "429")


@dataclass(eq=False)
class Turn:
    chat: int
    session: Session
    mode: str
    model: str
    effort: str
    text: str = ""
    media: tuple = ()
    allowed: tuple = ()
    approval_cwd: str = ""
    ready: bool = True
    required_cwd: str = ""
    on_finish: Callable[[], None] | None = None

    @property
    def label(self):
        if self.media:
            return f"📎 {len(self.media)} فایل"
        return self.text.replace("\n", " ")[:65]


@dataclass
class Job:
    turn: Turn
    proc: subprocess.Popen | None = None
    stopped: bool = False
    timed_out: bool = False
    escalator: threading.Timer | None = None
    finished_stream: bool = False
    key: tuple = field(init=False)

    def __post_init__(self):
        self.key = self.turn.session.key


class Preview:
    def __init__(self, bot, chat, title):
        self.bot, self.chat, self.title = bot, chat, title
        self.lock = threading.Lock()
        self.timer = None
        self.last = float("-inf")
        self.latest = self.sent = ""
        self.message_id = None
        self.closed = False

    def show(self, text):
        with self.lock:
            if not text or text == self.latest:
                return
            self.latest = text
            delay = max(0, self.last + STATUS_INTERVAL - time.monotonic())
            if self.timer is None:
                self.timer = threading.Timer(delay, self._publish)
                self.timer.daemon = True
                self.timer.start()

    def _publish(self):
        with self.lock:
            self.timer = None
            if self.closed or self.latest == self.sent:
                return
            self.last = time.monotonic()
            message = f"💬 {self.title}\n{self.latest[:3500]}"
            try:
                if self.message_id:
                    self.bot.edit(self.chat, self.message_id, message)
                else:
                    self.message_id = self.bot.send(self.chat, message)
                self.sent = self.latest
            except (OSError, ValueError) as exc:
                self.bot.log("preview", exc)

    def close(self, final):
        with self.lock:
            self.closed = True
            if self.timer:
                self.timer.cancel()
            if self.message_id and final and self.sent[:3500].strip() == final[:3500].strip():
                self.bot.delete(self.chat, self.message_id)


def claude_command(executable, inbox, turn, prompt, effort_supported):
    cmd = [executable, "-p", "--output-format", "stream-json", "--verbose",
           "--permission-mode", turn.mode, "--append-system-prompt", HINT, "--add-dir", inbox]
    if turn.session.id:
        cmd += ["--resume", turn.session.id]
    if turn.model != "default":
        cmd += ["--model", turn.model]
    if effort_supported and turn.effort:
        cmd += ["--effort", turn.effort]
    if turn.allowed:
        cmd += ["--allowedTools", *turn.allowed]
    return cmd + ["--", prompt]


class State:
    def __init__(self, path, bot):
        self.path, self.bot = path, bot
        self.lock = threading.RLock()
        self.current = self.draft = None
        self.mode = "bypassPermissions"
        self.model = "default"
        self.effort = ""
        self.usage = {}
        self.jobs = {}
        self.queue = deque()
        self.approvals = {}
        self.closing = False
        self._load()

    @property
    def selected(self):
        with self.lock:
            return self.draft or self.current

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        cur = data.get("current")
        if (isinstance(cur, dict) and isinstance(cur.get("id"), str)
                and isinstance(cur.get("title"), str)
                and (cur.get("cwd") is None or isinstance(cur["cwd"], str))):
            self.current = Session(cur["id"], cur.get("cwd"), cur["title"])
        if isinstance(data.get("mode"), str) and data["mode"] in MODES:
            self.mode = data["mode"]
        if data.get("model") in MODELS:
            self.model = data["model"]
        if data.get("effort") in EFFORTS:
            self.effort = data["effort"]
        totals = data.get("usage")
        if isinstance(totals, dict):
            self.usage = {day: {key: number(value) for key, value in figures.items()}
                          for day, figures in totals.items() if isinstance(figures, dict)}

    def save(self):
        with self.lock:
            data = {"current": asdict(self.current) if self.current else None, "mode": self.mode,
                    "model": self.model, "effort": self.effort, "usage": self.usage}
            tmp = self.path + ".tmp"
            fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, self.path)

    def choose(self, session):
        with self.lock:
            if session.id:
                self.current = session
                self.draft = None
                self.save()
            else:
                active = self.jobs.get(session.key)
                waiting = next((turn for turn in self.queue if turn.session.key == session.key), None)
                if active:
                    session = active.turn.session
                elif waiting:
                    session = waiting.session
                self.draft = session

    def turn(self, chat, session, **kwargs):
        with self.lock:
            return Turn(chat, session, self.mode, self.model, self.effort, **kwargs)

    def submit(self, turn):
        """Return the waiting position, zero for started, or None for a full queue."""
        with self.lock:
            if self.closing:
                return None
            self._schedule()
            active = self.jobs.get(turn.session.key)
            waiting = next((item for item in self.queue if item.session.key == turn.session.key), None)
            if active:
                turn.session = active.turn.session
            elif waiting:
                turn.session = waiting.session
            if turn.ready and not active and not waiting and len(self.jobs) < MAX_JOBS:
                self._start(turn)
                return 0
            if len(self.queue) >= MAX_QUEUE:
                return None
            self.queue.append(turn)
            self._schedule()
            return next((pos for pos, entry in enumerate(self.queue, 1) if entry is turn), 0)

    def _schedule(self):
        if self.closing:
            return
        while len(self.jobs) < MAX_JOBS:
            blocked = set(self.jobs)
            turn = None
            for entry in self.queue:
                key = entry.session.key
                if key in blocked:
                    continue
                if entry.ready:
                    turn = entry
                    break
                blocked.add(key)
            if turn is None:
                break
            self.queue.remove(turn)
            self._start(turn)

    def release(self, turn):
        with self.lock:
            turn.ready = True
            self._schedule()

    def _start(self, turn):
        job = Job(turn)
        self.jobs[job.key] = job
        self.approvals = {token: entry for token, entry in self.approvals.items()
                          if entry[1].session.key != job.key and entry[0] > time.monotonic()}
        worker = threading.Thread(target=self._worker, args=(job,), daemon=True)
        try:
            worker.start()
        except RuntimeError:
            self.jobs.pop(job.key)
            raise

    def _worker(self, job):
        try:
            run_job(self.bot, self, job)
        except Exception as exc:
            self.bot.report_failure(job.turn.chat, exc, job.turn.session.title)
        finally:
            with self.lock:
                if job.escalator:
                    job.escalator.cancel()
                self.jobs.pop(job.key, None)
                self._schedule()
            if job.turn.on_finish and not self.closing:
                try:
                    job.turn.on_finish()
                except Exception as exc:
                    self.bot.log("job completion", exc)

    def identify(self, job, sid, title):
        if not isinstance(sid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,60}", sid):
            return
        with self.lock:
            session = job.turn.session
            if session.id or ("id", sid) in self.jobs:
                return
            self.jobs.pop(job.key)
            session.id, session.title = sid, title
            job.key = session.key
            self.jobs[job.key] = job

    def finish_stream(self, job):
        with self.lock:
            job.finished_stream = True
            session = job.turn.session
            if self.draft is session and session.id:
                self.current, self.draft = session, None
                try:
                    self.save()
                except OSError as exc:
                    self.bot.log("state", exc)

    def stop(self, all_jobs=False, clear=False):
        with self.lock:
            if clear:
                self.queue.clear()
            session = self.draft or self.current
            selected = self.jobs.get(session.key) if session else None
            jobs = list(self.jobs.values()) if all_jobs else [selected] if selected else []
            stopping = [job for job in jobs if not job.stopped and not job.finished_stream]
            for job in stopping:
                job.stopped = True
                if job.proc:
                    try:
                        kill_group(job.proc, signal.SIGTERM)
                        job.escalator = threading.Timer(4, kill_group, (job.proc, signal.SIGKILL))
                        job.escalator.daemon = True
                        job.escalator.start()
                    except OSError as exc:
                        self.bot.log("stop", exc)
            return len(stopping)

    def shutdown(self):
        with self.lock:
            self.closing = True
            self.stop(all_jobs=True, clear=True)
            children = [job.proc for job in self.jobs.values() if job.proc]
        deadline = time.monotonic() + 1
        for proc in children:
            try:
                proc.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                try:
                    kill_group(proc, signal.SIGKILL)
                except OSError as exc:
                    self.bot.log("shutdown", exc)

    def add_usage(self, result):
        today = date.today().isoformat()
        turn_usage = usage_of(result)
        with self.lock:
            prior = self.usage.get(today, {})
            self.usage[today] = {key: number(prior.get(key)) + value for key, value in turn_usage.items()}
            self.usage = dict(sorted(self.usage.items())[-31:])
            try:
                self.save()
            except OSError as exc:
                self.bot.log("state", exc)
        return turn_usage

    def totals(self):
        with self.lock:
            return usage_of({}) | self.usage.get(date.today().isoformat(), {})

    def offer_approval(self, job, denials, rules, cwd):
        turn = job.turn
        follow_up = Turn(turn.chat, turn.session, turn.mode, turn.model, turn.effort,
                         text="ادامه بده. Continue; the previously denied actions are now permitted.",
                         allowed=rules, approval_cwd=cwd)
        with self.lock:
            token = secrets.token_hex(8)
            if len(self.approvals) >= 100:
                del self.approvals[next(iter(self.approvals))]
            self.approvals[token] = (time.monotonic() + 1800, follow_up)
        self.bot.show_approval(turn.chat, turn.session, denials, rules, token, cwd)

    def decide(self, chat, token, approve):
        with self.lock:
            entry = self.approvals.get(token)
            if not entry or entry[0] <= time.monotonic() or entry[1].chat != chat:
                self.approvals.pop(token, None)
                return "این درخواست منقضی شده است."
            if not approve:
                del self.approvals[token]
                return "❌ رد شد."
            turn = entry[1]
            if not turn.allowed or not turn.session.id:
                return "ادامه با مجوز محدود در دسترس نیست."
            if any(waiting.session.key == turn.session.key for waiting in self.queue):
                return "برای این جلسه پیام دیگری در صف است؛ این درخواست دوباره اجرا نشد."
            # Consume before submitting, since scheduling invalidates older cards.
            del self.approvals[token]
            pos = self.submit(turn)
            if pos is None:
                self.approvals[token] = entry
                return "صف پر است. دوباره تلاش کنید."
            return f"در صف ({pos})" if pos else "✅ ادامهٔ جلسه شروع شد."


def run_job(bot, state, job):
    turn, session = job.turn, job.turn.session
    title = session.title[:70]
    if turn.required_cwd and (not os.path.isdir(turn.required_cwd)
                              or os.path.realpath(turn.required_cwd) != turn.required_cwd):
        raise ValueError("پوشهٔ اجرای درخواست تغییر کرده است یا در دسترس نیست.")
    cwd = turn.required_cwd or turn.approval_cwd or (
        session.cwd if session.cwd and os.path.isdir(session.cwd) else bot.root)
    if turn.approval_cwd and (not os.path.isdir(cwd) or os.path.realpath(cwd) != cwd):
        raise ValueError("پوشهٔ اجرای درخواست تأییدشده تغییر کرده است.")
    cwd = os.path.realpath(cwd)
    status_id = None
    result, diagnostics, written, failed = {}, deque(maxlen=12), {}, set()
    last_status = float("-inf")
    preview = Preview(bot, turn.chat, title)

    def timeout(proc):
        with state.lock:
            if proc.poll() is None:
                job.timed_out = True
                kill_group(proc, signal.SIGKILL)

    try:
        if job.stopped:
            return
        try:
            status_id = bot.send(turn.chat, f"⏳ {title} · در حال کار…")
        except (OSError, ValueError) as exc:
            bot.log("status", exc)
        prompt = bot.receive(turn.media) if turn.media else turn.text
        new_title = turn.label if turn.media else prompt.replace("\n", " ")[:50]
        cmd = claude_command(bot.claude, bot.inbox, turn, prompt, bot.effort_supported)
        with state.lock:
            if job.stopped:
                bot.send(turn.chat, f"⛔ {title} · متوقف شد.")
                return
            job.proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, errors="replace", env=child_env(),
                                        start_new_session=True)
        with job.proc as proc:
            timer = threading.Timer(JOB_TIMEOUT, timeout, (proc,))
            timer.daemon = True
            timer.start()
            try:
                for line in proc.stdout:
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        diagnostics.append(line[-3800:])
                        continue
                    if not isinstance(obj, dict):
                        continue
                    kind = obj.get("type")
                    if kind == "system" and obj.get("subtype") == "init":
                        state.identify(job, obj.get("session_id"), new_title)
                    elif kind == "assistant":
                        message = obj.get("message")
                        if not isinstance(message, dict):
                            continue
                        blocks = message.get("content", [])
                        now = time.monotonic()
                        preview.show(text_of(blocks).strip())
                        for block in blocks if isinstance(blocks, list) else ():
                            if not isinstance(block, dict) or block.get("type") != "tool_use":
                                continue
                            args = block.get("input")
                            if not isinstance(args, dict):
                                continue
                            detail = args.get("command") or args.get("file_path") or args.get("pattern") or ""
                            if status_id and now - last_status >= STATUS_INTERVAL:
                                bot.edit(turn.chat, status_id, f"⏳ {title}\n🔧 {block.get('name')}: {str(detail)[:80]}")
                                last_status = now
                            path = args.get("file_path")
                            if (block.get("name") in ("Write", "Edit") and isinstance(path, str)
                                    and isinstance(block.get("id"), str)):
                                written[block["id"]] = path
                    elif kind == "user":
                        message = obj.get("message")
                        if not isinstance(message, dict):
                            continue
                        blocks = message.get("content")
                        for block in blocks if isinstance(blocks, list) else ():
                            if (isinstance(block, dict) and block.get("type") == "tool_result"
                                    and block.get("is_error") and isinstance(block.get("tool_use_id"), str)):
                                failed.add(block.get("tool_use_id"))
                    elif kind == "result":
                        result = obj
                        state.identify(job, obj.get("session_id"), new_title)
                proc.wait()
            finally:
                timer.cancel()
                if proc.poll() is None:
                    kill_group(proc, signal.SIGKILL)
    finally:
        raw = result.get("result")
        raw = raw if isinstance(raw, str) else ""
        state.finish_stream(job)
        preview.close(raw)
        if status_id:
            bot.delete(turn.chat, status_id)

    if job.stopped:
        reply = "⛔ متوقف شد."
    elif job.timed_out:
        reply = "⏱ مهلت اجرای Claude تمام شد."
    elif limited(result, "".join(diagnostics)):
        reply = "⚠️ به سقف مصرف یا تعداد درخواست‌های Claude رسیدید. بعداً دوباره تلاش کنید."
    else:
        errors = result.get("errors")
        details = "\n".join(str(error) for error in errors) if isinstance(errors, list) else ""
        reply = raw or details or "".join(diagnostics)[-3800:] or "پاسخی دریافت نشد."
    denials = result.get("permission_denials")
    denials = [item for item in denials if isinstance(item, dict)] if isinstance(denials, list) else []
    denied_paths = [item["tool_input"].get("file_path") for item in denials
                    if isinstance(item.get("tool_input"), dict)]
    paths = (path for tool_id, path in written.items() if tool_id not in failed and path not in denied_paths)
    footer = "\n\n" + usage_footer(state.add_usage(result)) if result else ""
    bot.send_result(turn.chat, session.title, reply + footer, paths, cwd)
    if denials and turn.mode != "bypassPermissions" and not job.stopped:
        candidates = [approval_rule(item, cwd) for item in denials]
        rules = tuple(dict.fromkeys(candidates)) if all(candidates) and not turn.allowed else ()
        state.offer_approval(job, denials, rules, cwd)
