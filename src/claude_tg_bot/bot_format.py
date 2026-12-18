"""Render a small Markdown subset as independently valid Telegram messages."""
import html
import re

MAX_MSG = 3800
FENCE = re.compile(r"^[ \t]*```[^`\n]*\n(.*?)(?:^[ \t]*```[ \t]*(?:\n|\Z)|\Z)", re.M | re.S)
INLINE = re.compile(r"`([^`\n]+)`|\*\*(.+?)\*\*")
HEADER = re.compile(r"^ {0,3}#{1,6}[ \t]+(.*)$")


def inline_parts(text, outer=""):
    start = 0
    for match in INLINE.finditer(text):
        yield outer, text[start:match.start()]
        if match[1] is not None:
            yield outer + "code ", match[1]
        elif outer:
            yield outer, match[2]
        else:
            yield from inline_parts(match[2], "b ")
        start = match.end()
    yield outer, text[start:]


def prose_parts(text):
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        heading = HEADER.fullmatch(body)
        yield from inline_parts(heading[1] if heading else body, "b " if heading else "")
        yield "", line[len(body):]


def markdown_parts(text):
    start = 0
    for match in FENCE.finditer(text):
        yield from prose_parts(text[start:match.start()])
        yield "pre code", match[1]
        if match[0].endswith("\n") and match.end() < len(text):
            yield "", "\n"
        start = match.end()
    yield from prose_parts(text[start:])


def telegram_html(text, limit=MAX_MSG):
    """Yield (HTML, original visible text) pairs for delivery with a fallback."""
    rendered, plain, size = [], [], 0
    for style, value in markdown_parts(text):
        tags = style.split()
        opening = "".join(f"<{tag}>" for tag in tags)
        closing = "".join(f"</{tag}>" for tag in reversed(tags))
        overhead = len(opening) + len(closing)
        if limit < overhead + 5:
            raise ValueError("message limit too small")
        encoded, raw, part_size = [], [], 0
        for char in value:
            escaped = html.escape(char, quote=False)
            width = max(len(escaped), 2 if ord(char) > 0xFFFF else 1)
            if size + overhead + part_size + width > limit:
                if raw:
                    rendered.append(opening + "".join(encoded) + closing)
                    plain.extend(raw)
                yield "".join(rendered), "".join(plain)
                rendered, plain, size = [], [], 0
                encoded, raw, part_size = [], [], 0
            encoded.append(escaped)
            raw.append(char)
            part_size += width
        if raw:
            rendered.append(opening + "".join(encoded) + closing)
            plain.extend(raw)
            size += overhead + part_size
    if rendered:
        yield "".join(rendered), "".join(plain)


def plain_chunks(text, limit=MAX_MSG):
    start, size = 0, 0
    for index, char in enumerate(text):
        width = 2 if ord(char) > 0xFFFF else 1
        if size + width > limit:
            yield text[start:index]
            start, size = index, 0
        size += width
    if start < len(text):
        yield text[start:]
