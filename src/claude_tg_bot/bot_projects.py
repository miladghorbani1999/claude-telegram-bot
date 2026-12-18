"""Start, expose, inspect and stop allowlisted local projects."""
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import threading
import time

from .config import projects_root
from .bot_project_failure import ProjectFailure, Step
from .bot_project_profiles import identifier, load_profiles, ordered_parts, resolve_env
from .bot_project_runtime import (
    CLOUDFLARED, COMPOSE_UP, CONTAINER_DOWN, CONTAINER_ID, LOGS, ProcessIdentity, ProjectState,
    http_probe, identity, listeners, listening_process, local_url, reachable, run_capture, spawn,
    state_owner, stop_owned, stop_spawned, tail, tunnel_log,
)

DOWN_CHOICES = {
    "tunnels": "⛔ فقط تونل‌ها",
    "front": "⛔ تونل‌ها و فرانت",
    "all": "⛔ همه (شامل کانتینرهای بات)",
}


def down_selection(records, project, choice):
    if choice not in DOWN_CHOICES:
        raise ValueError("گزینهٔ توقف معتبر نیست.")
    group = [(key, rec) for key, rec in records.items() if rec["project"] == project]
    group.reverse()
    return [(key, rec) for kind in ("tunnel", "cmd", "docker") for key, rec in group
            if rec["kind"] == kind and (kind == "tunnel" or (kind == "cmd" and
               (choice == "all" or choice == "front" and rec["role"] == "front"))
               or (kind == "docker" and choice == "all" and rec.get("containers")))]


@dataclass(frozen=True)
class RestartNeeded:
    step: Step
    env_hash: str
    owner: ProcessIdentity | None


def env_hash(values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def wait_until(check, timeout):
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(0.35, remaining))


class Projects:
    def __init__(self, root, *, state=None, logs=None, probe=reachable):
        self.root = root
        self.state = state if state is not None else ProjectState(root)
        self.logs = Path(logs or LOGS).expanduser()
        self.probe = probe
        self.slot = threading.Lock()

    def profiles(self):
        return load_profiles(self.root)

    def step(self, key, part):
        if not identifier(key) or not identifier(part["id"]):
            raise ValueError("شناسهٔ پروژه یا جزء معتبر نیست.")
        cwd = os.path.realpath(os.path.join(projects_root(), os.path.expanduser(part["dir"])))
        return Step(part, cwd, part["up"],
                    self.logs / f"{key}.{part['id']}.log", part["health"]["port"],
                    f"{part['id']} · سرویس")

    def get_host(self, health, *, tcp_only=False):
        return self.probe(health["host_candidates"], health["port"], None if tcp_only else health.get("path"))

    def start_detached(self, step, key, record, *, shell=False, overrides=None):
        proc = spawn(step.command, step.cwd, step.log, shell=shell, overrides=overrides)
        try:
            owner = identity(proc.pid)
            if owner is None or proc.poll() is not None:
                raise ProjectFailure(step, f"فرایند بلافاصله خارج شد. کد خروج: {proc.poll()}")
            if owner.group != proc.pid:
                raise ProjectFailure(step, "گروه فرایند مستقل نیست.")
            self.state.replace(key, record | {"pid": owner.pid, "pgid": owner.group, "started": owner.started})
        except (OSError, ValueError, subprocess.SubprocessError, ProjectFailure) as exc:
            try:
                stop_spawned(proc)
            except OSError as cleanup:
                raise ProjectFailure(step, f"{exc} · پاک‌سازی فرایند کامل نشد ({type(cleanup).__name__}).") from exc
            raise
        return proc, owner

    def blocking_command(self, step, *, overrides=None):
        proc = spawn(step.command, step.cwd, step.log, shell=isinstance(step.command, str), overrides=overrides)
        try:
            code = proc.wait(timeout=300)
        except subprocess.TimeoutExpired as exc:
            stop_spawned(proc)
            raise ProjectFailure(step, "مهلت ۳۰۰ ثانیه‌ای فرمان تمام شد.") from exc
        if code:
            raise ProjectFailure(step, f"کد خروج: {code}")

    @staticmethod
    def compose_containers(step, scope=None):
        command = ["docker", "compose"]
        if scope:
            command += ["-p", scope]
        inspection = replace(step, command=[*command, "ps", "-aq", "--no-trunc"])
        try:
            result = run_capture(inspection.command, step.cwd)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ProjectFailure(inspection, f"بررسی Compose ممکن نبود ({type(exc).__name__}).") from exc
        if result.returncode:
            raise ProjectFailure(inspection, f"کد خروج: {result.returncode}")
        containers = set(result.stdout.split())
        if not all(CONTAINER_ID.fullmatch(cid) for cid in containers):
            raise ProjectFailure(inspection, "شناسهٔ کانتینرهای Compose معتبر نیست.")
        return containers

    def start_docker(self, step, key, record, existing, env, notes):
        scope = (existing or {}).get("scope")
        if step.command != COMPOSE_UP or step.part.get("down") != CONTAINER_DOWN:
            scope = None
        before = self.compose_containers(step, scope)
        if scope is None and before:
            if step.command != COMPOSE_UP:
                raise ProjectFailure(step, "Compose از قبل کانتینر دارد. راه‌اندازی بدون بازسازی را در پروفایل تنظیم کنید.")
            notes.append(f"⚠️ {step.part['id']} از قبل کانتینر Compose داشت و با /down متوقف نمی‌شود.")
        if scope is None and not before and step.command == COMPOSE_UP and step.part.get("down") == CONTAINER_DOWN:
            # An external Compose invocation in the same directory uses its own project name.
            scope = "claude-bot-" + secrets.token_hex(16)
            self.state.replace(key, record | {"cwd": step.cwd, "scope": scope, "containers": []})
        if scope:
            command = step.command.split()
            self.blocking_command(replace(step, command=[*command[:2], "-p", scope, *command[2:]]), overrides=env)
            containers = sorted(self.compose_containers(step, scope))
            if containers:
                self.state.replace(key, record | {"cwd": step.cwd, "scope": scope, "containers": containers})
        else:
            self.blocking_command(step, overrides=env)

    def ensure_part(self, key, step, env, accepted, notes):
        part = step.part
        health = part["health"]
        part_key = f"{key}/{part['id']}"
        owned = self.state.live(persist=True).get(part_key)

        def healthy_host():
            host = self.get_host(health)
            if host and part["mode"] == "docker":
                for exposure in part.get("expose", {}).values():
                    hosts = [exposure["host"]] if "host" in exposure else health["host_candidates"]
                    if exposure["port"] != step.port and not self.probe(hosts, exposure["port"], None):
                        return None
            return host

        host = healthy_host()
        if host:
            owner = state_owner(owned) if owned and owned["kind"] == "cmd" else None
            if (part["mode"] == "cmd" and part["role"] == "front" and env
                    and (not owner or owned.get("env_hash") != env_hash(env))):
                request = RestartNeeded(step, env_hash(env), owner)
                if accepted.get(part["id"]) != request:
                    return request
                warning = ("آدرس API همچنان می‌تواند به localhost اشاره کند." if not owner else
                           "فرانت همچنان از آدرس‌های زمان اجرای قبلی استفاده می‌کند.")
                notes.append(f"⚠️ {part['id']} بدون ری‌استارت بالا است. {warning}")
            return host
        proc = None
        if not owned or owned["kind"] != "cmd":
            if not self.get_host(health) and self.get_host(health, tcp_only=True):
                raise ProjectFailure(step, f"پورت {step.port} اشغال است و بررسی سلامت HTTP موفق نبود.")
            if owned and (owned["cwd"] != step.cwd or part["mode"] != "docker"):
                raise ProjectFailure(step, "پروفایل با Compose ثبت‌شده فرق دارد. ابتدا /down را اجرا کنید.")
            record = {"project": key, "part": part["id"], "role": part["role"], "kind": part["mode"]}
            if part["mode"] == "docker":
                self.start_docker(step, part_key, record, owned, env, notes)
            else:
                proc, _ = self.start_detached(step, part_key, record | {"env_hash": env_hash(env)},
                                             shell=True, overrides=env)

        def healthy():
            if proc and (code := proc.poll()) is not None:
                raise ProjectFailure(step, f"فرایند خارج شد. کد خروج: {code}")
            if owned and owned["kind"] == "cmd" and identity(owned["pid"]) != state_owner(owned):
                raise ProjectFailure(step, "فرایند ثبت‌شده خارج شد و کد خروج در دسترس نیست.")
            return healthy_host()

        host = wait_until(healthy, health.get("timeout", 120))
        if not host:
            raise ProjectFailure(step, "مهلت بررسی سلامت پورت‌های سرویس تمام شد.")
        return host

    def ensure_tunnel(self, key, step, host, name, exposure):
        if not identifier(key) or not identifier(name):
            raise ValueError("شناسهٔ پروژه یا تونل معتبر نیست.")
        part = step.part
        port = exposure["port"]
        executable = os.path.expanduser(os.environ.get("CLOUDFLARED_BIN") or CLOUDFLARED)
        command = [executable, "tunnel", "--no-autoupdate"]
        if header := exposure.get("host_header"):
            command += ["--http-host-header", header]
        hosts = (exposure["host"],) if "host" in exposure else tuple(
            dict.fromkeys((host, *part["health"]["host_candidates"])))
        host = hosts[0]
        label = f"{part['id']} · تونل {name}"
        tunnel = replace(step, command=command + ["--url", local_url(host, port)], port=port, label=label,
                         log=self.logs / f"{key}.{part['id']}.{name}.cloudflared.log")
        return self.run_step(tunnel, lambda: self.open_tunnel(key, tunnel, hosts, name))

    def open_tunnel(self, key, step, hosts, name):
        part_id = step.part["id"]
        tunnel_key = f"{key}/{part_id}/{name}"
        port = step.port
        target = wait_until(lambda: self.probe(hosts, port, None), step.part["health"].get("timeout", 120))
        if not target:
            raise ProjectFailure(step, f"پورت محلی {port} برای تونل پاسخ نداد.")
        step = replace(step, command=[*step.command[:-1], local_url(target, port)])
        recorded = self.state.live(persist=True).get(tunnel_key)
        if recorded and recorded["argv"] != step.command:
            raise ProjectFailure(step, "مبدأ تونل ثبت‌شده تغییر کرده است. ابتدا تونل را با /down متوقف کنید.")
        if recorded and recorded["url"]:
            return recorded["url"], target
        proc = None
        if recorded:
            owner = state_owner(recorded)
        else:
            record = {"project": key, "part": part_id, "kind": "tunnel", "exposure": name,
                      "argv": step.command, "url": None}
            proc, owner = self.start_detached(step, tunnel_key, record)
            recorded = record | {"pid": owner.pid, "pgid": owner.group, "started": owner.started}

        found_url = None
        registered = False

        def ready():
            nonlocal found_url, registered
            code = proc.poll() if proc is not None else None
            if code is not None or identity(owner.pid) != owner:
                reason = "کد خروج در دسترس نیست." if code is None else f"کد خروج: {code}"
                raise ProjectFailure(step, f"cloudflared خارج شد. {reason}")
            seen_url, seen_registration = tunnel_log(tail(step.log, count=500))
            found_url = found_url or seen_url
            registered = registered or seen_registration
            return found_url if registered else None

        url = wait_until(ready, 40)
        if not url:
            stop_owned(owner)
            self.state.replace(tunnel_key)
            raise ProjectFailure(step, "cloudflared در مهلت ۴۰ ثانیه آدرس و ثبت اتصال را اعلام نکرد.")
        self.state.replace(tunnel_key, recorded | {"url": url})
        return url, target

    @staticmethod
    def run_step(step, work):
        try:
            return work()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            if isinstance(exc, OSError) and exc.errno is not None:
                reason += f" · errno {exc.errno}"
            raise ProjectFailure(step, reason) from exc

    def restart(self, key, request, listener):
        step, (owner, _) = request.step, listener
        stop = replace(step, command=[*listeners(step.port, pids=True)], label=step.part["id"] + " · ری‌استارت")
        if request.owner is None:
            raise ProjectFailure(stop, "فرانت را در ترمینال مک متوقف کنید و دوباره /up را بزنید.")
        if self.run_step(stop, lambda: listening_process(step.port)) != listener:
            raise ProjectFailure(stop, "فرایند پورت از زمان تأیید تغییر کرده است.")
        if owner.group != request.owner.group:
            raise ProjectFailure(stop, "شنونده به گروه فرایند ثبت‌شده تعلق ندارد.")
        stop = replace(stop, command=f"SIGTERM / SIGKILL PGID {request.owner.group}")
        if not self.run_step(stop, lambda: stop_owned(request.owner)):
            raise ProjectFailure(stop, "فرایند ثبت‌شده از زمان تأیید تغییر کرده است.")
        self.state.replace(f"{key}/{step.part['id']}")
        if not wait_until(lambda: not self.get_host(step.part["health"], tcp_only=True), 5):
            raise ProjectFailure(stop, "پورت بعد از توقف آزاد نشد.")

    def up(self, key, project, notify, *, accepted=None, confirmed=None):
        urls, hosts, notes = {}, {}, []
        accepted = accepted or {}
        for part in ordered_parts(project):
            step = self.step(key, part)
            notify(step.label, "⏳")
            env = self.run_step(step, lambda: resolve_env(part, urls))
            if confirmed and confirmed[0].step.part["id"] == part["id"]:
                request, listener = confirmed
                owned = self.state.live().get(f"{key}/{part['id']}")
                current_owner = state_owner(owned) if owned and owned["kind"] == "cmd" else None
                if request != RestartNeeded(step, env_hash(env), current_owner):
                    raise ProjectFailure(step, "پروفایل، محیط یا مالک فرایند از زمان تأیید تغییر کرده است.")
                self.run_step(step, lambda: self.restart(key, request, listener))
            result = self.run_step(step, lambda: self.ensure_part(key, step, env, accepted, notes))
            if isinstance(result, RestartNeeded):
                return result
            notify(step.label, "✅")
            hosts[part["id"]] = result
            for name, exposure in part.get("expose", {}).items():
                label = f"{part['id']} · تونل {name}"
                notify(label, "⏳")
                url, target = self.ensure_tunnel(key, step, result, name, exposure)
                notify(label, "✅")
                urls[(part["id"], name)] = url
                hosts[(part["id"], name)] = target
        return result_text(project, urls, hosts, notes)

    def down(self, key, choice, confirmed=None, *, project=None):
        if not identifier(key):
            raise ValueError("شناسهٔ پروژه معتبر نیست.")
        records = self.state.live(persist=True)
        selected = down_selection(records, key, choice)
        if choice == "all" and selected != confirmed:
            raise ValueError("فهرست فرایندها تغییر کرده است. دوباره /down را بزنید و تأیید کنید.")
        compose_steps = {}
        parts = {part["id"]: part for part in project["parts"]} if project else {}
        for record_key, record in selected:
            if record["kind"] != "docker":
                continue
            part = parts.get(record["part"])
            if not part or part["mode"] != "docker" or part.get("down") != CONTAINER_DOWN:
                raise ValueError("فرمان توقف Compose در projects.json معتبر نیست.")
            step = self.step(key, part)
            if step.cwd != record["cwd"] or step.command != COMPOSE_UP:
                raise ValueError("پروفایل با Compose ثبت‌شده فرق دارد.")
            compose_steps[record_key] = replace(step, command=part["down"],
                                                log=self.logs / f"{key}.{part['id']}.down.log",
                                                label=part["id"] + " · توقف Compose")
        stopped = []
        for record_key, record in selected:
            if record["kind"] == "docker":
                step = compose_steps[record_key]
                current = self.compose_containers(step, record["scope"])
                owned = current.intersection(record["containers"])
                if owned:
                    stop = replace(step, command=[*step.command.split(), *sorted(owned)])
                    self.run_step(stop, lambda: self.blocking_command(stop))
                self.state.replace(record_key, record | {"containers": []})
                if owned:
                    stopped.append(record_key)
                continue
            owner = state_owner(record)
            part = parts.get(record["part"])
            if owner and part:
                step = self.step(key, part)
                if record["kind"] == "tunnel":
                    name = record["exposure"]
                    log = self.logs / f"{key}.{part['id']}.{name}.cloudflared.log"
                    exposure = part.get("expose", {}).get(name, {})
                    step = replace(step, log=log, port=exposure.get("port", step.port))
                step = replace(step, command=f"SIGTERM / SIGKILL PGID {owner.group}", label=part["id"] + " · توقف")
                was_stopped = self.run_step(step, lambda: stop_owned(owner))
            else:
                was_stopped = owner and stop_owned(owner)
            if not was_stopped:
                self.state.replace(record_key)
                continue
            self.state.replace(record_key)
            stopped.append(record_key)
        return stopped

    def status(self, profiles):
        records = self.state.live()
        for key, project in profiles.items():
            lines = [project["name"]]
            for part in ordered_parts(project):
                part_key = f"{key}/{part['id']}"
                host = self.get_host(part["health"])
                record = records.get(part_key)
                tracked = record and (record["kind"] == "cmd" or record.get("containers"))
                owner = " · راه‌اندازی بات" if tracked else ""
                health_port = part["health"]["port"]
                lines.append(f"{'✅ بالا' if host else '❌ پایین'} · {part['id']}:{health_port}{owner}")
                for name, exposure in part.get("expose", {}).items():
                    port = exposure["port"]
                    if port == health_port and "host" not in exposure:
                        target = host
                    else:
                        candidates = [exposure["host"]] if "host" in exposure else part["health"]["host_candidates"]
                        target = self.probe(candidates, port, None)
                    tunnel = records.get(f"{part_key}/{name}", {})
                    url = tunnel.get("url") or "تونل آماده نیست"
                    lines.append(f"  {'✅' if target else '❌'} {name}:{port} · {url}")
            yield "\n".join(lines)


def result_text(project, urls, hosts, notes, *, request=http_probe):
    front_ids = {part["id"] for part in project["parts"] if part["role"] == "front"}
    front_urls = [url for (part, _), url in urls.items() if part in front_ids]
    lines = front_urls.copy() or ["✅ پروژه آماده است."]
    lines += [f"{part}.{name} · {url}" for (part, name), url in urls.items() if part not in front_ids]
    if urls:
        lines.append("🔓 تونل‌ها رمز ندارند. آدرس‌ها با ساخت تونل جدید تغییر می‌کنند. /up تونل فعال را دوباره استفاده می‌کند.")
    for backend in project["parts"]:
        if not front_urls or backend["role"] != "backend":
            continue
        endpoint = (backend["id"], "http")
        health = backend["health"]
        path = health.get("cors_path", "/api")
        if path is None:
            continue
        port = backend.get("expose", {}).get("http", {}).get("port", health["port"])
        host = hosts.get(endpoint) or hosts[backend["id"]]
        for origin in front_urls:
            status, allowed = request(host, port, path, "OPTIONS",
                                 {"Origin": origin, "Access-Control-Request-Method": "GET"})
            if status is None or not 200 <= status < 300 or allowed not in ("*", origin):
                return "\n".join(lines + notes + ["⚠️ ممکن است CORS اجازه ندهد"])
    return "\n".join(lines + notes)
