"""Validate the local project allowlist and expand tunnel references."""
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib.parse import urlsplit

ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}", re.ASCII)
# Match the public Quick Tunnel suffix at runtime.
QUICK_TUNNEL_DOMAIN = "try" "cloudflare.com"
URL = re.compile(rf"https://[a-z0-9](?:[a-z0-9-]{{0,61}}[a-z0-9])?\.{re.escape(QUICK_TUNNEL_DOMAIN)}", re.ASCII)
REFERENCE = re.compile(r"\{([a-z0-9_-]+)\.([a-z0-9_-]+)\.(url|host)\}")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", re.ASCII)
SECRET_ENV = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|PRIVATE|COOKIE|DATABASE_URL|DSN",
                        re.IGNORECASE)


def override_name(name):
    return (bool(ENV_NAME.fullmatch(name)) and not SECRET_ENV.search(name)
            and name not in {"PATH", "HOME", "ENV", "BASH_ENV"}
            and not name.startswith(("DOCKER_", "COMPOSE_", "LD_", "DYLD_")))


def read_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Expected a regular JSON file")
        return json.load(file)


def write_json(path, value, *, create=False):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=path.name + "-", delete=False) as file:
        pending = Path(file.name)
        try:
            json.dump(value, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
            if create:
                os.link(pending, path)
            else:
                os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def load_profiles(root):
    path = Path(root) / "projects.json"
    try:
        try:
            data = read_json(path)
        except FileNotFoundError:
            try:
                write_json(path, {}, create=True)
            except FileExistsError:
                # A concurrent reader created the allowlist.
                data = read_json(path)
            else:
                data = {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"خواندن یا ساخت projects.json ممکن نیست ({type(exc).__name__}).") from exc
    return validate_profiles(data)


def require(condition, where, description):
    if not condition:
        raise ValueError(f"projects.json · {where} · {description}")


def check_fields(value, required, optional, where):
    require(isinstance(value, dict), where, "باید یک شیء JSON باشد.")
    require(required <= value.keys(), where, "فیلد لازم: " + "، ".join(sorted(required - value.keys())))
    require(value.keys() <= required | optional, where, "فیلد ناشناخته: " +
            "، ".join(sorted(value.keys() - required - optional)))


def text(value):
    return isinstance(value, str) and bool(value.strip()) and not any(ord(ch) < 32 for ch in value)


def identifier(value):
    return isinstance(value, str) and bool(ID.fullmatch(value))


def local_address(value):
    try:
        return isinstance(value, str) and ipaddress.ip_address(value).is_loopback and "%" not in value
    except ValueError:
        return False


def port(value):
    return type(value) is int and 1 <= value <= 65535


def path_value(value):
    return (text(value) and value.startswith("/") and not value.startswith("//")
            and all(33 <= ord(ch) < 127 for ch in value) and "#" not in value)


def validate_part(part, where):
    check_fields(part, {"id", "role", "dir", "mode", "up", "health"},
                 {"down", "expose", "env_from_tunnels", "start_after"}, where)
    require(identifier(part["id"]), where, "شناسهٔ جزء معتبر نیست.")
    where += f".{part['id']}"
    require(part["role"] in ("backend", "front", "service"), where, "role معتبر نیست.")
    require(part["mode"] in ("docker", "cmd"), where, "mode معتبر نیست.")
    require(text(part["dir"]) and (not part["dir"].startswith("~") or part["dir"].startswith("~/")),
            where, "dir باید یک مسیر معتبر باشد.")
    require(text(part["up"]), where, "فرمان up معتبر نیست.")
    require(part.get("down") is None or text(part["down"]), where, "فرمان down معتبر نیست.")
    health = part["health"]
    check_fields(health, {"host_candidates", "port"}, {"path", "timeout", "cors_path"}, where + ".health")
    hosts = health["host_candidates"]
    require(isinstance(hosts, list) and hosts and all(map(local_address, hosts)), where,
            "host_candidates باید شامل IPهای loopback باشد.")
    require(port(health["port"]), where, "پورت health معتبر نیست.")
    for key in ("path", "cors_path"):
        require(key not in health or health[key] is None or path_value(health[key]), where,
                f"health.{key} باید مسیر HTTP محلی باشد.")
    timeout = health.get("timeout", 120)
    require(type(timeout) is int and 1 <= timeout <= 3600, where, "health.timeout باید ۱ تا ۳۶۰۰ ثانیه باشد.")
    exposures = part.get("expose", {})
    require(isinstance(exposures, dict), where, "expose باید یک شیء JSON باشد.")
    for name, exposure in exposures.items():
        require(identifier(name), where, "نام exposure معتبر نیست.")
        check_fields(exposure, {"port", "tunnel"}, {"host", "host_header"}, where + f".expose.{name}")
        require(port(exposure["port"]) and exposure["tunnel"] is True, where, "پورت و tunnel: true لازم‌اند.")
        require("host" not in exposure or local_address(exposure["host"]), where, "مبدأ تونل باید loopback باشد.")
        header = exposure.get("host_header")
        require(header is None or (text(header) and re.fullmatch(r"[a-zA-Z0-9.\[\]:_-]+", header)),
                where, "host_header معتبر نیست.")
    deps = part.get("start_after", [])
    require(isinstance(deps, list) and all(map(identifier, deps)) and len(deps) == len(set(deps)),
            where, "start_after باید فهرست شناسه‌های یکتا باشد.")
    env = part.get("env_from_tunnels", {})
    require(isinstance(env, dict), where, "env_from_tunnels باید یک شیء JSON باشد.")
    for key, value in env.items():
        require(override_name(key) and isinstance(value, str)
                and "\x00" not in value, where, "نام یا مقدار متغیر محیطی معتبر نیست.")
        require(not any(ch in REFERENCE.sub("", value) for ch in "{}"), where, f"جای‌گذار {key} معتبر نیست.")


def ordered_parts(project):
    pending = {part["id"]: part for part in project["parts"]}
    done = {}
    while pending:
        ready = [key for key, part in pending.items() if all(dep in done for dep in part.get("start_after", []))]
        require(ready, project["name"], "وابستگی ناموجود یا چرخه در start_after.")
        for key in ready:
            done[key] = pending.pop(key)
    return tuple(done.values())


def validate_profiles(data):
    require(isinstance(data, dict), "پروژه‌ها", "ساختار اصلی باید یک شیء با شناسهٔ پروژه باشد.")
    for key, project in data.items():
        require(identifier(key), "پروژه‌ها", "شناسهٔ پروژه معتبر نیست.")
        check_fields(project, {"name", "parts"}, set(), key)
        require(text(project["name"]), key, "name معتبر نیست.")
        parts = project["parts"]
        require(isinstance(parts, list) and parts, key, "parts باید فهرست غیرخالی باشد.")
        for part in parts:
            validate_part(part, key)
        require(len(parts) == len({p["id"] for p in parts}), key, "شناسهٔ جزء تکراری است.")
        ancestors = {}
        by_id = {p["id"]: p for p in parts}
        for part in ordered_parts(project):
            deps = set(part.get("start_after", []))
            deps.update(a for dep in tuple(deps) for a in ancestors[dep])
            ancestors[part["id"]] = deps
            for value in part.get("env_from_tunnels", {}).values():
                for source, name, _ in REFERENCE.findall(value):
                    require(source in deps and name in by_id[source].get("expose", {}), key,
                            f"جای‌گذار {source}.{name} به تونل یکی از وابستگی‌ها نیاز دارد.")
    return data


def resolve_env(part, urls):
    def replace(match):
        source, name, kind = match.groups()
        url = urls.get((source, name), "")
        if not isinstance(url, str) or not URL.fullmatch(url):
            raise ValueError(f"آدرس تونل {source}.{name} در دسترس نیست یا معتبر نیست.")
        return url if kind == "url" else urlsplit(url).hostname

    return {key: REFERENCE.sub(replace, value) for key, value in part.get("env_from_tunnels", {}).items()}
