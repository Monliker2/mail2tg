"""Render typed text runs only after pagination. Incoming HTML is never trusted."""
from dataclasses import dataclass
from html import escape
import re
from typing import Literal


@dataclass(frozen=True)
class Run:
    text: str
    style: Literal["", "b", "i", "code", "pre"] = ""
    url: str = ""

    def render(self, text: str) -> str:
        value = escape(text, quote=False)
        if self.url and re.fullmatch(r'(?:https?://|mailto:)[^\s<>"\x00-\x1f]+', self.url, re.I):
            return f'<a href="{escape(self.url)}">{value}</a>'
        if self.style:
            return f"<{self.style}>{value}</{self.style}>"
        return value


@dataclass
class Block:
    runs: list[Run]
    summary: str | None = None

    def plain(self) -> str:
        return (self.summary + "\n" if self.summary else "") + "".join(r.text for r in self.runs)


class TelegramText(str):
    """String value is the plain fallback, with separate generated markup."""
    markup: str

    def __new__(cls, plain: str, markup: str):
        result = super().__new__(cls, plain)
        result.markup = markup
        return result


_TOKEN = re.compile(
    r"(?P<pre>```\n[\s\S]*?\n```)|(?P<code>`[^`\n]+`)"
    r"|\[(?P<label>[^\[\]\n]+)\]\((?P<url>https?://[^\s)]+)\)"
    r"|(?P<b>\*\*[^*\n]+\*\*)|(?P<i>\*[^*\n]+\*)"
    r"|(?P<escaped>\\[\\*_`\[\]()#|~])"
)


def markdown_runs(text: str) -> list[Run]:
    """Parse the legacy converter's Markdown subset in one pass."""
    runs = []
    pos = 0
    for m in _TOKEN.finditer(text):
        if m.start() > pos:
            runs.append(Run(text[pos:m.start()]))
        if m["escaped"]:
            runs.append(Run(m[0][1:]))
        elif m["url"]:
            runs.append(Run(re.sub(r"\\([*_\[\]`])", r"\1", m["label"]), url=m["url"]))
        else:
            width = {"pre": 4, "code": 1, "b": 2, "i": 1}[m.lastgroup]
            value = m[0][width:-width]
            if m.lastgroup in ("b", "i"):
                value = re.sub(r"\\([*_\[\]`])", r"\1", value)
            runs.append(Run(value, m.lastgroup))
        pos = m.end()
    if pos < len(text):
        runs.append(Run(text[pos:]))
    return runs


def paginate(blocks: list[Block], limit: int) -> list[TelegramText]:
    """Budget UTF-16 units conservatively. Close each quote on every page."""
    limit = min(4096, max(2, limit))
    pages = []
    plain = markup = ""
    used = 0

    def flush():
        nonlocal plain, markup, used
        if plain.strip():
            pages.append(TelegramText(plain, markup))
        plain = markup = ""
        used = 0

    def size(value):
        return len(value.encode("utf-16-le")) // 2

    for block in blocks:
        quote = block.summary is not None
        title = (block.summary or "") + ("\n" if block.summary and block.runs else "")
        repeat = title if size(title) <= min(limit // 2, limit - 2) else ""
        runs = block.runs
        if title and not repeat:
            runs = [Run(title, "b"), *runs]
        total = size(repeat) + sum(size(r.text) for r in runs)
        if not total:
            continue
        if used and used + 2 + total > limit:
            flush()
        if used:
            plain += "\n\n"
            markup += "\n\n"
            used += 2

        def start():
            nonlocal plain, markup, used
            if quote:
                markup += "<blockquote expandable>"
            plain += repeat
            markup += escape(repeat, quote=False)
            used += size(repeat)

        start()
        for index, run in enumerate(runs):
            # Keep list markers and inline styles together on ordinary lines.
            if quote and run.text == "\n":
                line_size = 0
                for j in range(index + 1, len(runs)):
                    following = runs[j]
                    if following.text == "\n":
                        break
                    line_size += size(following.text)
                if used + 1 + line_size > limit and line_size <= limit - size(repeat):
                    markup += "</blockquote>"
                    flush()
                    start()
                    continue
            offset = 0
            remaining = size(run.text)
            while remaining:
                room = limit - used
                end = len(run.text)
                if remaining > room:
                    end = offset + min(room, len(run.text) - offset)
                    while end > offset and size(run.text[offset:end]) > room:
                        excess = size(run.text[offset:end]) - room
                        end -= (excess + 1) // 2
                    nl = run.text.rfind("\n", offset, end)
                    if nl >= offset and not run.url:
                        end = nl + 1
                    elif remaining <= limit - size(repeat) and used > size(repeat):
                        end = offset
                if end > offset:
                    piece = run.text[offset:end]
                    plain += piece
                    markup += run.render(piece)
                    units = size(piece)
                    used += units
                    remaining -= units
                    offset = end
                if remaining:
                    if quote:
                        markup += "</blockquote>"
                    flush()
                    start()
        if quote:
            markup += "</blockquote>"
    flush()
    return pages
