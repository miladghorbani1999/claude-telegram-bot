"""Receive Telegram attachments and prepare checked multipart uploads."""
import mimetypes
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid

MB = 1024 * 1024
DOWNLOAD_LIMIT = 20 * MB
UPLOAD_LIMIT = 45 * MB
OFFER_LIMIT = 10 * MB
INBOX_MAX_AGE = 7 * 86400
VOICE_DISABLED = "ویس فعلاً غیرفعال است؛ لطفاً متن یا عکس بفرستید."
IMAGE_EXT = {".avif", ".bmp", ".gif", ".heic", ".heif", ".jpeg", ".jpg",
             ".png", ".svg", ".tif", ".tiff", ".webp"}
OFFER_EXT = IMAGE_EXT | {".pdf", ".zip", ".csv", ".txt", ".md"}


def protected_path(path, root):
    protected = [Path.home() / folder for folder in
                 (".ssh", ".aws", ".gnupg", "Library/Keychains")]
    protected += [Path(root) / ".env", Path("/Library/Keychains"), Path("/System/Library/Keychains")]
    destinations = [str(candidate).casefold() for candidate in (path, path.resolve())]
    for base in protected:
        for spelling in {str(base).casefold(), str(base.resolve()).casefold()}:
            if any(name == spelling or name.startswith(spelling + "/") for name in destinations):
                return True
    return False


def checked_path(value, cwd, root, limit=UPLOAD_LIMIT):
    path = Path(value).expanduser()
    if not path.is_absolute():
        if not cwd:
            raise ValueError("برای مسیر نسبی ابتدا جلسه‌ای با پوشهٔ معتبر باز کنید.")
        path = Path(cwd) / path
    if protected_path(path, root):
        raise ValueError("ارسال فایل از این مسیر مجاز نیست.")
    path = path.resolve(strict=True)
    metadata = path.stat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("فقط فایل عادی قابل ارسال است.")
    if metadata.st_size > limit:
        raise ValueError(f"حجم فایل بیشتر از {limit // MB} مگابایت است.")
    return path


def file_payload(path, root):
    path = checked_path(path, None, root)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as fh:
        metadata = os.fstat(fh.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("فقط فایل عادی قابل ارسال است.")
        if metadata.st_nlink > 1:
            try:
                env_metadata = os.stat(Path(root) / ".env")
            except FileNotFoundError:
                pass
            else:
                if os.path.samestat(metadata, env_metadata):
                    raise ValueError("ارسال فایل از این مسیر مجاز نیست.")
        if metadata.st_size > UPLOAD_LIMIT:
            raise ValueError("حجم فایل بیشتر از ۴۵ مگابایت است.")
        data = fh.read(UPLOAD_LIMIT + 1)
    if len(data) > UPLOAD_LIMIT:
        raise ValueError("حجم فایل بیشتر از ۴۵ مگابایت است.")
    return data


def multipart(chat, field, name, data):
    boundary = uuid.uuid4().hex
    filename = re.sub(r'[\x00-\x1f\x7f"\\]', "_", name)
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    head = (f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n'
            f'{chat}\r\n--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
            f'filename="{filename}"\r\nContent-Type: {mime}\r\n\r\n')
    body = head.encode() + data + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def incoming_file(msg):
    if msg.get("voice") or msg.get("audio"):
        raise ValueError(VOICE_DISABLED)
    if msg.get("photo"):
        return msg["photo"][-1], ".jpg", True
    doc = msg.get("document") or {}
    if not doc:
        raise ValueError("عکس یا فایل بفرستید.")
    suffix = Path(doc.get("file_name") or "").suffix
    mime = doc.get("mime_type") or ""
    if not suffix:
        suffix = mimetypes.guess_extension(mime) or ""
    if not re.fullmatch(r"\.[a-zA-Z0-9]{1,16}", suffix):
        suffix = ""
    return doc, suffix, mime.startswith("image/") or suffix.lower() in IMAGE_EXT


def media_prompt(messages, inbox, get_file, open_download):
    files, saved = [], []
    caption = next((msg["caption"].strip() for msg in messages
                    if (msg.get("caption") or "").strip()), "")
    try:
        for msg in messages:
            item, suffix, image = incoming_file(msg)
            if (item.get("file_size") or 0) > DOWNLOAD_LIMIT:
                raise ValueError("حجم هر فایل باید حداکثر ۲۰ مگابایت باشد.")
            info = get_file(item["file_id"])
            if (info.get("file_size") or 0) > DOWNLOAD_LIMIT:
                raise ValueError("حجم هر فایل باید حداکثر ۲۰ مگابایت باشد.")
            with open_download(info["file_path"]) as response:
                with tempfile.NamedTemporaryFile(dir=inbox, prefix="telegram-", suffix=suffix,
                                                 delete=False) as out:
                    saved.append(out.name)
                    remaining = DOWNLOAD_LIMIT
                    while chunk := response.read(65536):
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise ValueError("حجم هر فایل باید حداکثر ۲۰ مگابایت باشد.")
                        out.write(chunk)
            instruction = "Use Read for this image." if image else "Use Read or Bash as appropriate."
            original = item.get("file_name")
            name = f" ({original!r})" if original else ""
            files.append(f"- {saved[-1]}{name} — {instruction}")
    except (OSError, ValueError, KeyError):
        for path in saved:
            Path(path).unlink(missing_ok=True)
        raise
    return (caption or "Review the attached files and respond.") + "\n\n[User attachments]\n" + "\n".join(files)


def clean_inbox(inbox, now):
    inbox = Path(inbox)
    inbox.mkdir(mode=0o700, exist_ok=True)
    for path in inbox.iterdir():
        try:
            if not path.is_dir() and path.lstat().st_mtime < now - INBOX_MAX_AGE:
                path.unlink()
        except OSError:
            continue
