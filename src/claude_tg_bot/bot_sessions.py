"""Index Claude transcripts and extract user-visible history."""
from collections import deque
from dataclasses import dataclass
import hashlib
import json
import os
import re
import time

from .config import projects_root

PROJECTS_DIR = os.path.expanduser("~/.claude/projects")
AUTO_PREFIX = "Below is a conversation log"
NO_FOLDER = "(بدون پوشه)"
SCAN_SECONDS = 1.0
SCAN_CACHE_SECONDS = 5.0
MAX_LINE = 1024 * 1024
_info_cache = {}
_catalog = []
_catalog_until = 0.0


@dataclass
class Session:
    id: str | None
    cwd: str | None
    title: str

    @property
    def key(self):
        return ("id", self.id) if self.id else ("cwd", self.cwd)


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b["text"] for b in content if isinstance(b, dict)
                         and b.get("type") == "text" and isinstance(b.get("text"), str))
    return ""


def message_text(obj):
    if obj.get("type") not in ("user", "assistant"):
        return ""
    if obj.get("isMeta") or obj.get("isSidechain"):
        return ""
    message = obj.get("message")
    text = text_of(message.get("content")) if isinstance(message, dict) else ""
    text = text.strip()
    return "" if text.startswith("<") else text


def transcript(path, deadline):
    with open(path, "rb") as fh:
        oversized = False
        while time.monotonic() < deadline:
            line = fh.readline(MAX_LINE + 1)
            if not line:
                break
            if oversized or len(line) > MAX_LINE:
                oversized = not line.endswith(b"\n")
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj


def session_info(path, mtime, deadline):
    hit = _info_cache.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    cwd, first, title = None, "", None
    for obj in transcript(path, min(deadline, time.monotonic() + 0.08)):
        if not cwd and isinstance(obj.get("cwd"), str):
            cwd = obj["cwd"]
        if obj.get("type") in ("ai-title", "custom-title"):
            candidate = obj.get("customTitle") or obj.get("aiTitle")
            if isinstance(candidate, str) and candidate.strip():
                title = candidate
        if not first and obj.get("type") == "user":
            first = message_text(obj)
    info = {"id": os.path.basename(path)[:-6], "cwd": cwd, "mtime": mtime,
            "title": title or first.replace("\n", " ")[:50] or "(بدون عنوان)",
            "first": first, "path": path}
    _info_cache[path] = (mtime, info)
    return info


def session_files(deadline):
    try:
        directory = os.path.expanduser(os.environ.get("CLAUDE_PROJECTS_DIR") or PROJECTS_DIR)
        with os.scandir(directory) as folders:
            for folder in folders:
                if time.monotonic() >= deadline:
                    break
                try:
                    if not folder.is_dir():
                        continue
                    with os.scandir(folder.path) as entries:
                        for item in entries:
                            if time.monotonic() >= deadline:
                                return
                            if item.name.endswith(".jsonl"):
                                try:
                                    yield item.stat().st_mtime_ns, item.path
                                except OSError:
                                    continue
                except OSError:
                    continue
    except OSError:
        return


def all_sessions():
    global _catalog, _catalog_until
    now = time.monotonic()
    if now < _catalog_until:
        return _catalog
    files = sorted(session_files(now + SCAN_SECONDS / 2), reverse=True)
    found = {}
    for mtime, path in files:
        if time.monotonic() >= now + SCAN_SECONDS:
            break
        try:
            item = session_info(path, mtime, now + SCAN_SECONDS)
        except OSError:
            continue
        if not item["title"].startswith(AUTO_PREFIX):
            found.setdefault(item["id"], item)
    if len(_info_cache) > 4096:
        _info_cache.clear()
    _catalog, _catalog_until = list(found.values()), time.monotonic() + SCAN_CACHE_SECONDS
    return _catalog


def history(sid):
    if not sid or not re.fullmatch(r"[\w-]{1,60}", sid, re.ASCII):
        return []
    path = next((s["path"] for s in all_sessions() if s["id"] == sid), None)
    if not path or not os.path.isfile(path):
        path = next((path for _, path in session_files(time.monotonic() + SCAN_SECONDS)
                     if os.path.basename(path) == sid + ".jsonl"), None)
    if not path:
        return []
    # Walk back from EOF so large transcripts still return recent messages.
    messages, remainder = deque(), b""
    deadline = time.monotonic() + SCAN_SECONDS
    try:
        with open(path, "rb") as fh:
            cursor = fh.seek(0, os.SEEK_END)
            while cursor and len(messages) < 6 and time.monotonic() < deadline:
                count = min(cursor, 65536)
                cursor -= count
                fh.seek(cursor)
                lines = (fh.read(count) + remainder).split(b"\n")
                remainder = lines.pop(0) if cursor else b""
                if len(remainder) > MAX_LINE:
                    # An oversized partial line cannot be parsed; retain a sentinel
                    # so its prefix is also discarded when the next newline appears.
                    remainder = b"\x00"
                for line in reversed(lines):
                    if len(line) > MAX_LINE or line.endswith(b"\x00"):
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    text = message_text(obj) if isinstance(obj, dict) else ""
                    if text:
                        messages.appendleft((obj["type"], text[:300] + ("…" if len(text) > 300 else "")))
                        if len(messages) == 6:
                            break
    except OSError:
        return []
    return list(messages)


def project_key(cwd):
    return hashlib.sha256((cwd or "").encode()).hexdigest()[:10]


def project_name(cwd, title=None):
    if not cwd:
        return NO_FOLDER
    if "scratch-workspaces" in cwd:
        match = re.search(r"scratch-\d{4}-(\d{2})-(\d{2})", cwd)
        day = f"{match[1]}/{match[2]} " if match else ""
        return f"💭 {day}{(title or '')[:22]}".strip()
    root = projects_root()
    if cwd != root and os.path.commonpath((os.path.abspath(cwd), root)) == root:
        return os.path.relpath(cwd, root)
    return "/".join(cwd.rstrip("/").split("/")[-2:])


def projects():
    groups = {}
    for item in all_sessions():
        groups.setdefault(item["cwd"] or "", []).append(item)
    return list(groups.items())


def search(query):
    query = query.casefold()
    return [s for s in all_sessions() if any(query in field.casefold() for field in
            (s["title"], s["first"], s["cwd"] or "", project_name(s["cwd"], s["title"])))]


def stamp(mtime):
    return time.strftime("%m/%d %H:%M", time.localtime(mtime / 1e9))
