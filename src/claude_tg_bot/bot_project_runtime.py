"""Local probes, detached subprocesses and atomically persisted project ownership."""
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import errno
from functools import lru_cache
import http.client
import os
from pathlib import Path
import re
import signal
import socket
import stat
import subprocess
import threading
import time

from .bot_project_profiles import URL, identifier, override_name, read_json, write_json
from .bot_shell import child_env

CLOUDFLARED = "/opt/homebrew/bin/cloudflared"
LSOF = "/usr/sbin/lsof"
PS = "/bin/ps"
LOGS = "~/Library/Logs/claude-telegram-bot/projects"
TUNNEL_URL = re.compile(rf"(?:^|[\s|])({URL.pattern})(?=[\s|]|$)", re.ASCII)
REGISTERED = re.compile(r"\bRegistered tunnel connection\b")
BASE_ENV = {"HOME", "USER", "LOGNAME", "PATH", "SHELL", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TERM"}
COMPOSE_UP = "docker compose up -d --no-recreate"
CONTAINER_DOWN = "docker container rm -f"
CONTAINER_ID = re.compile(r"[a-f0-9]{64}", re.ASCII)
COMPOSE_SCOPE = re.compile(r"claude-bot-[a-f0-9]{32}", re.ASCII)


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    started: str
    group: int


def local_url(host, port, path=""):
    address = f"[{host}]" if ":" in host else host
    return f"http://{address}:{port}{path}"


def tcp_open(host, port):
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def http_probe(host, port, path, method="GET", headers=None):
    connection = http.client.HTTPConnection(host, port, timeout=1.5)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.getheader("Access-Control-Allow-Origin")
    except (OSError, http.client.HTTPException):
        return None, None
    finally:
        connection.close()


def reachable(hosts, port, path=None, *, connect=tcp_open, request=http_probe):
    for host in hosts:
        if connect(host, port):
            if path is None:
                return host
            status, _ = request(host, port, path)
            if status is not None and 200 <= status < 400:
                return host
    return None


def tunnel_log(text):
    match = TUNNEL_URL.search(text)
    return (match[1] if match else None), bool(REGISTERED.search(text))


@contextmanager
def log_directory(path, *, create=False):
    """Open each directory without following links and pin it for the file operation."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    path = Path(os.path.abspath(path))
    fd = os.open(path.anchor, flags)
    try:
        for name in path.parts[1:]:
            if create:
                try:
                    os.mkdir(name, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def tail(path, count=60):
    try:
        with log_directory(path.parent) as directory:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("Expected a regular log file")
            size = file.seek(0, os.SEEK_END)
            offset = max(size - 65536, 0)
            file.seek(offset)
            data = file.read(65536)
    except OSError as exc:
        return f"(لاگ در دسترس نیست: {type(exc).__name__})"
    if offset:
        _, _, data = data.partition(b"\n")
    return "\n".join(data.decode("utf-8", "replace").splitlines()[-count:])


def project_env(overrides=None):
    env = {key: value for key, value in child_env().items() if key in BASE_ENV}
    env["PATH"] = os.pathsep.join((env.get("PATH") or os.defpath, "/opt/homebrew/bin", "/usr/local/bin"))
    env.update({key: value for key, value in (overrides or {}).items() if override_name(key)})
    return env


def run_capture(argv, cwd=None):
    return subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, errors="replace", timeout=6, env=project_env())


def diagnostic(argv, cwd=None):
    try:
        result = run_capture(argv, cwd)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"(اجرای {' '.join(argv)} ممکن نبود: {type(exc).__name__})"
    output = "\n".join(item for item in (result.stdout.strip(), result.stderr.strip()) if item)
    return f"[exit {result.returncode}]\n{output[-12000:]}"


class ProcBSDInfo(ctypes.Structure):
    # Layout from the macOS SDK's sys/proc_info.h.
    _fields_ = [
        ("flags", ctypes.c_uint32), ("status", ctypes.c_uint32), ("xstatus", ctypes.c_uint32),
        ("pid", ctypes.c_uint32), ("parent_and_credentials", ctypes.c_uint32 * 8),
        ("names", ctypes.c_char * 48), ("nfiles", ctypes.c_uint32), ("pgid", ctypes.c_uint32),
        ("jobc_tty_nice", ctypes.c_uint32 * 4), ("start_sec", ctypes.c_uint64), ("start_usec", ctypes.c_uint64),
    ]


@lru_cache(maxsize=1)
def proc_pidinfo():
    read = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidinfo
    read.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    read.restype = ctypes.c_int
    return read


def identity(pid):
    if type(pid) is not int or not 1 < pid <= 2**31 - 1:
        return None
    info = ProcBSDInfo()
    ctypes.set_errno(0)
    # PROC_PIDTBSDINFO returns the birth timestamp and process group in one read.
    size = proc_pidinfo()(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))
    if size == 0 and ctypes.get_errno() == errno.ESRCH:
        return None
    if size != ctypes.sizeof(info) or info.pid != pid:
        raise OSError("خواندن هویت فرایند ممکن نیست.")
    if info.status == 5:  # SZOMB
        return None
    return ProcessIdentity(pid, f"{info.start_sec}.{info.start_usec:06d}", info.pgid)


def listeners(port, *, pids=False):
    return [LSOF, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", *(["-t"] if pids else [])]


def listening_process(port):
    result = run_capture(listeners(port, pids=True))
    ids = set(result.stdout.split())
    if result.returncode or len(ids) != 1 or not all(item.isascii() and item.isdecimal() for item in ids):
        raise ValueError(f"برای پورت {port} یک فرایند شنوندهٔ یکتا پیدا نشد.")
    pid = int(ids.pop())
    if pid in (os.getpid(), os.getppid()) or pid <= 1:
        raise ValueError("توقف این فرایند مجاز نیست.")
    owner = identity(pid)
    result = run_capture([PS, "-ww", "-p", str(pid), "-o", "command="])
    if not owner or result.returncode or not result.stdout.strip() or identity(pid) != owner:
        raise ValueError("فرایند شنونده تغییر کرده است. دوباره /up را بزنید.")
    return owner, result.stdout.strip()


def group_exists(group):
    try:
        os.killpg(group, 0)
        return True
    except ProcessLookupError:
        return False


def signal_group(group, sig):
    try:
        os.killpg(group, sig)
    except ProcessLookupError:
        return


def reap_child(pid):
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return


def stop_group(group, *, still_owned, poll=None):
    if not still_owned():
        return False
    signal_group(group, signal.SIGTERM)

    def wait_for_exit(timeout):
        deadline = time.monotonic() + timeout
        while True:
            poll() if poll is not None else reap_child(group)
            if not group_exists(group):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)

    if not wait_for_exit(5):
        if not still_owned():
            raise OSError("مالک گروه خارج شده است و توقف بقیهٔ گروه قابل تأیید نیست.")
        signal_group(group, signal.SIGKILL)
        if not wait_for_exit(2):
            raise OSError("گروه فرایند بعد از SIGKILL هنوز فعال است.")
    return True


def stop_owned(owner):
    return stop_group(owner.group, still_owned=lambda: identity(owner.pid) == owner)


def stop_spawned(proc):
    def still_owned():
        try:
            return proc.poll() is None and os.getpgid(proc.pid) == proc.pid
        except ProcessLookupError:
            return False

    return stop_group(proc.pid, still_owned=still_owned, poll=proc.poll)


def spawn(command, cwd, log, *, overrides=None, shell=False):
    with log_directory(log.parent, create=True) as directory:
        try:
            os.unlink(log.name, dir_fd=directory)
        except FileNotFoundError:
            pass
        fd = os.open(log.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    with os.fdopen(fd, "wb") as output:
        return subprocess.Popen(command, shell=shell, cwd=cwd, stdin=subprocess.DEVNULL,
                                stdout=output, stderr=subprocess.STDOUT, env=project_env(overrides),
                                start_new_session=True)


def state_owner(record):
    pid, started = record.get("pid"), record.get("started")
    if (type(pid) is int and 1 < pid <= 2**31 - 1 and record.get("pgid", pid) == pid
            and isinstance(started, str) and started):
        return ProcessIdentity(pid, started, pid)
    return None


def reconcile(records, lookup):
    kept = {}
    for key, record in records.items():
        if record["kind"] == "docker":
            kept[key] = record
        elif (owner := state_owner(record)) and lookup(owner.pid) == owner:
            kept[key] = record
    return kept


class ProjectState:
    def __init__(self, root, lookup=identity):
        self.path = Path(root) / "state_projects.json"
        self.lookup = lookup
        self.lock = threading.RLock()

    def read(self):
        try:
            records = read_json(self.path)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise ValueError("خواندن state_projects.json ممکن نیست.") from exc
        if not isinstance(records, dict) or not all(valid_record(key, record) for key, record in records.items()):
            raise ValueError("ساختار state_projects.json معتبر نیست.")
        return records

    def live(self, *, persist=False):
        with self.lock:
            records = self.read()
            live = reconcile(records, self.lookup)
            if persist and records != live:
                write_json(self.path, live)
            return live

    def replace(self, key, record=None):
        with self.lock:
            records = self.read()
            if record is None:
                records.pop(key, None)
            else:
                records[key] = record
            write_json(self.path, records)


def valid_record(key, record):
    if not isinstance(record, dict):
        return False
    project, part, kind = (record.get(field) for field in ("project", "part", "kind"))
    if not identifier(project) or not identifier(part) or kind not in ("cmd", "docker", "tunnel"):
        return False
    if kind == "tunnel":
        name = record.get("exposure")
        url = record.get("url")
        return (identifier(name) and key == f"{project}/{part}/{name}" and state_owner(record) is not None
                and (url is None or isinstance(url, str) and URL.fullmatch(url) is not None)
                and isinstance(record.get("argv"), list)
                and all(isinstance(arg, str) for arg in record["argv"]))
    if key != f"{project}/{part}" or record.get("role") not in ("backend", "front", "service"):
        return False
    if kind == "cmd":
        return state_owner(record) is not None
    containers = record.get("containers", [])
    scope = record.get("scope")
    return (isinstance(record.get("cwd"), str) and os.path.isabs(record["cwd"])
            and isinstance(containers, list)
            and all(isinstance(cid, str) and CONTAINER_ID.fullmatch(cid) for cid in containers)
            and (isinstance(scope, str) and COMPOSE_SCOPE.fullmatch(scope) is not None
                 or scope is None and not containers))
