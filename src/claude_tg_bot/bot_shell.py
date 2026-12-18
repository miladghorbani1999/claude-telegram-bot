"""Build conservative shell shortcuts and scoped Claude permission rules."""
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import tempfile

from .bot_media import protected_path

_SAFE_COMMAND = re.compile(r"[a-zA-Z0-9 _./:@+%-]+")
_GIT_OPTIONS = {
    "status": {"--short", "-s", "--branch", "-b", "--porcelain"},
    "log": {"--oneline", "--stat", "--no-merges"},
    "diff": {"--stat", "--cached", "--staged", "--name-only", "--name-status"},
}
_READ_OPTIONS = {
    "ls": {"-a", "-l", "-h", "-la", "-lah", "-al", "-lh", "-1"},
    "pwd": {"-L", "-P"},
    "cat": {"-n", "-b"},
    "tail": {"-n"},
    "df": {"-h", "-k"},
    "ps": {"aux", "-ax", "-A", "-e", "-f", "-ef"},
    "uptime": set(),
}
_MAC_BIN = {
    "ls": "/bin/ls", "pwd": "/bin/pwd", "cat": "/bin/cat", "tail": "/usr/bin/tail",
    "df": "/bin/df", "ps": "/bin/ps", "uptime": "/usr/bin/uptime",
}


def quick_shell(command, cwd, root):
    """Return a literal command for the supported read-only forms, or None."""
    if not _SAFE_COMMAND.fullmatch(command):
        return None
    words = command.split()
    if not words:
        return None
    name, *args = words
    if name == "git" and args and args[0] in _GIT_OPTIONS:
        subcommand, *options = args
        if not all(arg in _GIT_OPTIONS[subcommand] or
                   (subcommand == "log" and re.fullmatch(r"-[0-9]{1,4}", arg))
                   for arg in options):
            return None
        flags = [] if subcommand == "status" else ["--no-ext-diff", "--no-textconv"]
        return shlex.join(["/usr/bin/git", "--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false",
                           subcommand, *flags, *options])
    if name not in _READ_OPTIONS:
        return None
    option_end = False
    count_next = False
    for arg in args:
        if count_next:
            if not arg.isdecimal():
                return None
            count_next = False
        elif arg == "--" and not option_end and name in ("ls", "cat", "tail", "df"):
            option_end = True
        elif arg.startswith("-") and not option_end:
            if arg not in _READ_OPTIONS[name]:
                return None
            count_next = name == "tail" and arg == "-n"
        elif not (name == "ps" and arg == "aux"):
            if name in ("ps", "pwd", "uptime"):
                return None
            path = Path(cwd) / arg
            if protected_path(path, root):
                return None
            if name in ("cat", "tail") and not path.is_file():
                return None
    if count_next:
        return None
    return shlex.join([_MAC_BIN[name], *args])


def child_env():
    return {key: value for key, value in os.environ.items() if key != "TELEGRAM_BOT_TOKEN"}


def kill_group(proc, sig):
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass


def shell_result(command, cwd, scratch_dir):
    timed_out = False
    with tempfile.TemporaryFile(dir=scratch_dir) as output:
        with subprocess.Popen(command, shell=True, cwd=cwd, stdin=subprocess.DEVNULL,
                              stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
                              env=child_env()) as proc:
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                timed_out = True
                kill_group(proc, signal.SIGKILL)
                proc.wait()
        size = output.seek(0, os.SEEK_END)
        output.seek(max(0, size - 14000))
        tail = output.read().decode("utf-8", errors="replace")[-3500:]
    status = "⏱ مهلت ۶۰ ثانیه تمام شد." if timed_out else f"کد خروج: {proc.returncode}"
    return status, tail or "(بدون خروجی)"


def approval_rule(denial, cwd):
    name = denial.get("tool_name")
    args = denial.get("tool_input")
    if not isinstance(args, dict):
        return None
    if name == "Bash":
        command = args.get("command")
        # Shell operators, substitutions and CLI rule metacharacters can
        # cause Claude to split or broaden the rule. Only use literal commands.
        if (isinstance(command, str) and command == command.strip()
                and re.fullmatch(r"[a-zA-Z0-9_./:@+%= -]+", command)
                and re.match(r"[a-zA-Z0-9_./]", command) and command.split()[0].find("=") < 0):
            return f"Bash({command})"
    if name in ("Edit", "Write"):
        value = args.get("file_path")
        if not isinstance(value, str) or not re.fullmatch(r"[/a-zA-Z0-9_. -]+", value):
            return None
        path = Path(cwd) / value
        if not path.is_absolute() or path != path.resolve() or path.is_dir():
            return None
        if re.fullmatch(r"/[a-zA-Z0-9_./ -]+", str(path)) and not str(path).endswith(" "):
            # Claude applies Edit(path) rules to both Edit and Write.
            return f"Edit(/{path})"
    return None
