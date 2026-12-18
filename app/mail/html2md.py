"""HTML → clean Telegram Markdown converter (parse-safe, layout-preserving).

Rules:
- noise stripped: <script><style><head><meta><title><iframe><svg>…
- headings → **bold** (TG markdown has no # headings)
- links → [text](url); email links kept
- lists → «•» / «1.», 4-space indent per depth
- <table> → aligned block inside ``` fence (readable in chat)
- <pre> / <code> → ``` fenced block (preserves layout)
- **bold** / *italic* / ~~strike~~ / `inline code` kept
- escape: backslash, stars, underscores, brackets, backticks — Markdown
  is never broken (the "NetAlertX_Report" incident)
- output capped at max_chars, tail-cut at line boundary
"""
from __future__ import annotations

import re
from bs4 import BeautifulSoup, Comment, NavigableString, Tag

_STRIP = {
    "script", "style", "head", "meta", "title", "iframe", "canvas",
    "svg", "form", "button", "input", "select", "option",
    "noscript", "xml", "template", "applet", "object",
}
_BLOCK = {
    "h1", "h2", "h3", "h4", "h5", "h6", "p", "ul", "ol", "li",
    "table", "pre", "blockquote", "hr", "dt", "dd", "dl",
}
_BLOCKISH = _BLOCK | {"div", "section", "article", "header", "footer",
                      "main", "nav", "aside", "details", "summary",
                      "body", "span"}
_ESCAPE_RE = re.compile(r"([\\*_`\[\]])")
_URL_RE = re.compile(r"^(https?://|mailto:)", re.I)
_CELL_MAX, _COL_MAX, _PRE_MAX = 160, 30, 8000
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Outlook / MJML conditional-comment noise (Grafana, Mailchimp, MS Word mails)
#
# These mails wrap the duplicated Outlook layout branches ENTIRELY inside
# HTML comments:
#   <!--[if mso | IE]><table …spacer…><![endif]-->     (whole branch in a comment)
#   <!--[if !mso]><!--> … real body … <!--<![endif]--> (markers only, body between)
# The single real copy of every row sits BETWEEN comments, never as a comment
# payload (verified on a 100 KB real Grafana alert: 0 comment-pairs hold text).
# So stripping every `<!-- … -->` comment cleanly kills all conditional noise
# and its duplicated spacer tables while preserving the actual body exactly once.
# ---------------------------------------------------------------------------
_COMMENT_PAIR_RE = re.compile(r"<!--.*?-->", re.S)
_LEAKED_MSO_ROW_RE = re.compile(
    r"\[if\s+(?:!?\s*mso|lte|gte?|lt|IE)(?:\s+\S+)*\s*\|\s*IE[^\]]*\]", re.I
)


def _strip_mso(html: str) -> str:
    """Remove Outlook/MJML conditional-comment noise. Never raises."""
    try:
        html = _COMMENT_PAIR_RE.sub(" ", html)   # well-formed comment pairs
        # defensive: any escaped `<![endif]>` / leaked `[if mso…]` a malformed
        # builder left outside a comment pair
        html = re.sub(r"<!\s*\\?\[?\s*endif\s*\\?\\?\]?\s*>?", " ", html, flags=re.I)
        html = _LEAKED_MSO_ROW_RE.sub(" ", html)
    except Exception:  # noqa: BLE001
        pass
    return html


def _esc(text: str) -> str:
    return _ESCAPE_RE.sub(r"\\\1", text)


# ---------------------------------------------------------------------------
# inline rendering — one place, used everywhere (cells, list items, headings)
# ---------------------------------------------------------------------------

def _inline(node) -> str:
    if isinstance(node, NavigableString):
        return _esc(" ".join(str(node).split()))
    if not isinstance(node, Tag):
        return ""
    n = (node.name or "").lower()
    if n in _STRIP:
        return ""
    kids = "".join(_inline(c) for c in node.children)
    t = " ".join(kids.split()).strip()
    if n in ("b", "strong"):
        # kids is already escaped by _inline() on children (leaf text, spans,
        # nested emphasis) — do NOT re-escape or underscores become \\\\_.
        inner = " ".join(kids.split()).strip()
        return f"**{inner}**" if inner else ""
    if n in ("i", "em"):
        inner = " ".join(kids.split()).strip()
        return f"*{inner}*" if inner else ""
    if n in ("s", "strike", "del"):
        inner = " ".join(kids.split()).strip()
        return f"~~{inner}~~" if inner else ""
    if n == "code":
        # <code> content must be a raw literal — re-escapes only `\`.
        raw = " ".join(node.get_text().split())
        inline = raw.replace("\\", "\\\\").replace("`", "'")
        return f"`{inline}`" if inline.strip() else ""
    if n == "a" and node.get("href"):
        href = (node.get("href") or "").strip()
        # label is already _inline-escaped; t = whitespace-normalised of it
        label = t or href
        if _URL_RE.match(href):
            return f"[{label}]({href})"
        return label
    if n == "br":
        return "  "
    if n == "img":
        alt = " ".join((node.get("alt") or "").split())
        return f"[картинка: {_esc(alt)}]" if alt else ""
    if n in _BLOCK:  # block nested inline → flatten with a break
        return "  " if t else ""
    return kids


def _inline_text(tag: Tag) -> str:
    """Inline text of *tag*, markdown preserved, whitespace normalised."""
    s = "".join(_inline(c) for c in tag.children)
    return " ".join(s.split())


# ---------------------------------------------------------------------------
# block rendering — tables
# ---------------------------------------------------------------------------

_INLINE_LEAF = {
    "a", "b", "strong", "i", "em", "u", "s", "strike", "del", "ins",
    "code", "br", "img", "span", "small", "sub", "sup", "mark", "time", "cite",
}


def _node_pieces(node: Tag, _depth: int = 0) -> list[str]:
    """Render a container node (td, th, div, p) into an ordered list of
    *blocks*. A block is a string that may contain newlines.

    HTML-flow rules:
      * inline children (text, a, b, em, code, span, …) are concatenated
        into a single block with spaces — preserves "label value" inline
        runs and keeps sentences from breaking.
      * block children (table, div, section, pre, ul, ol, p, h1-6, …) are
        rendered as their own block, which gives each MJML / Grafana card
        column its own visual line.
    """
    if _depth > 16:
        return []
    n = (node.name or "").lower()
    if n in _STRIP:
        return []
    if n in _INLINE_LEAF:
        p = _inline(node)
        return [p.strip()] if p.strip() else []

    out: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if buf:
            txt = " ".join(x.strip() for x in buf if x.strip())
            if txt:
                out.append(txt)
            buf.clear()

    for ch in node.children:
        if isinstance(ch, NavigableString):
            t = " ".join(str(ch).split())
            if t:
                buf.append(_esc(t))
            continue
        if not isinstance(ch, Tag):
            continue
        cn = (ch.name or "").lower()
        if cn in _STRIP:
            continue
        if cn in _INLINE_LEAF:
            p = _inline(ch)
            if p.strip():
                buf.append(p.strip())
            continue
        flush()  # block child → close pending inline run first
        if cn == "table":
            p = _table_md(ch, _depth + 1)
            if p:
                out.append(p)
        elif cn in ("ul", "ol"):
            p = _list_md(ch)
            if p:
                out.append(p)
        elif cn == "pre":
            p = _pre_md(ch)
            if p:
                out.append(p)
        else:
            out.extend(_node_pieces(ch, _depth + 1))
    flush()
    return out


def _table_md(table: Tag, _depth: int = 0) -> str:
    """Render a table:

    * data table (≥3 rows, ≥2 cols in the majority of rows, mostly flat
      cells) → fenced ``` block in column-aligned layout
    * layout / card table → stacked DOM-order content lines, label:value
      when a row is a clean pair, else bullets between the cells.
    """
    if _depth > 16:  # safety
        return ""
    scope = table.find("tbody", recursive=False) or table
    rows = scope.find_all("tr", recursive=False, limit=300)

    # Detect a real data table before doing heavy per-piece rendering
    n_rows = len(rows)
    wide_like = False
    if n_rows >= 3:
        multi = 0
        flat = 0
        total = 0
        max_cols = 1
        for tr in rows:
            cells = tr.find_all(["td", "th"], recursive=False)
            if len(cells) < 2:
                continue
            multi += 1
            max_cols = max(max_cols, len(cells))
            if all(c.find("table") is None for c in cells):
                flat += 1
        total = max(multi, 1)
        if multi * 2 >= n_rows and max_cols >= 2 and flat * 2 >= total:
            wide_like = True

    if wide_like:
        # Render each cell's full content (preserving markdown) and align
        out_rows: list[list[str]] = []
        for tr in rows:
            cells = tr.find_all(["td", "th"], recursive=False)
            if not cells:
                continue
            r: list[str] = []
            for c in cells[:30]:
                pieces = _node_pieces(c, _depth + 1)
                flat = " ".join(p.strip() for p in pieces if p.strip())
                if not flat:
                    flat = " "
                r.append(flat[:60])
            out_rows.append(r)
        col_n = max(len(r) for r in out_rows) if out_rows else 0
        if col_n == 0:
            return ""
        # pad short rows
        out_rows = [r + [""] * (col_n - len(r)) for r in out_rows]
        widths = [0] * col_n
        for r in out_rows:
            for i, c in enumerate(r):
                if len(c) > widths[i]:
                    widths[i] = min(len(c), 30)
        body: list[str] = []
        for i, r in enumerate(out_rows):
            parts = [c.ljust(widths[j]).rstrip() for j, c in enumerate(r)]
            line = "   ".join(parts).rstrip()
            if line.strip():
                body.append(line)
            if i == 0:
                sep = "   ".join("-" * widths[j] for j in range(col_n))
                body.append("-" * min(len(sep), 60))
        return "```\n" + "\n".join(body) + "\n```"

    # non-wide path: every `_node_pieces` block becomes its own visual line.
    # That is what gives MJML cards their natural shape: a column of "Summary"
    # / "Description" / "Values" / "Labels" reads as a stack of rows.
    lines: list[str] = []
    for tr in rows:
        cells = tr.find_all(["td", "th"], recursive=False)
        if not cells:
            continue
        row_blocks: list[str] = []
        for cell in cells:
            for p in _node_pieces(cell, _depth + 1):
                p = p.strip()
                if p:
                    row_blocks.append(p)
        if not row_blocks:
            continue
        if len(row_blocks) == 1:
            lines.extend(row_blocks)
        elif len(row_blocks) == 2:
            # two short inline blocks in the same row → label : value
            a, b = row_blocks
            if (
                len(a) <= 60
                and len(b) <= 60
                and "\n" not in a
                and "\n" not in b
                and not a.startswith("```")
                and not b.startswith("```")
            ):
                lines.append(f"{a}: {b}")
            else:
                lines.extend(row_blocks)
        else:
            lines.extend(row_blocks)
    # collapse consecutive identical lines (Outlook layout doubles)
    clean: list[str] = []
    for l in lines:
        if clean and l == clean[-1]:
            continue
        clean.append(l)
    return "\n".join(clean).strip()


def _pre_md(tag: Tag) -> str:
    text = tag.get_text().replace("\r", "").rstrip("\n")
    if not text.strip():
        return ""
    if len(text) > _PRE_MAX:
        text = text[:_PRE_MAX]
    text = text.replace("```", "'''").replace("\t", "    ")
    return "```\n" + text + "\n```"


def _list_md(tag: Tag, depth: int = 0) -> str:
    ordered = (tag.name or "").lower() == "ol"
    ind = "    " * depth
    out, idx = [], 1
    for li in tag.find_all("li", recursive=False, limit=300):
        inline_bits: list[str] = []
        sublists: list[Tag] = []
        for c in li.children:
            if isinstance(c, Tag) and (c.name or "").lower() in ("ul", "ol"):
                sublists.append(c)
            elif isinstance(c, Tag) and (c.name or "").lower() in _BLOCK:
                p = _block_inline_flatten(c)
                if p:
                    inline_bits.append(p)
            else:
                p = _inline(c)
                if p.strip():
                    inline_bits.append(p)
        # flatten: normalize whitespace only (inline pieces are already escaped)
        text = " ".join(b.strip() for b in inline_bits if b.strip())
        text = " ".join(text.replace("\n", " ").split())
        bullet = f"{idx}." if ordered else "•"
        if text:
            out.append(f"{ind}{bullet} {text[:400]}")
        for sl in sublists:
            sub = _list_md(sl, depth + 1).strip()
            if sub:
                out.append(sub)
        idx += 1
    return "\n".join(out)


def _block_inline_flatten(tag: Tag) -> str:
    """Inline text for a block tag appearing inside a list item / cell."""
    n = (tag.name or "").lower()
    if n in ("ul", "ol"):
        return "; ".join(
            " ".join(_inline_text(li).split())[:120]
            for li in tag.find_all("li", recursive=False, limit=10)
        )
    if n == "table":
        return " (таблица) "
    if n == "p":
        return _inline_text(tag)
    return _inline_text(tag)


def _walk(node: Tag) -> list[str]:
    pieces: list[str] = []
    buf: list[str] = []

    def emit() -> None:
        if not buf:
            return
        t = " ".join(" ".join(b.split()) for b in buf if b.strip()).strip()
        if t:
            pieces.append(t)
        buf.clear()

    for c in node.children:
        if isinstance(c, NavigableString):
            if str(c).strip():
                buf.append(_esc(" ".join(str(c).split())))
            continue
        if not isinstance(c, Tag):
            continue
        n = (c.name or "").lower()
        if n in _STRIP:
            continue
        if n == "table":
            emit()
            p = _table_md(c)
            if p:
                pieces.append(p)
        elif n == "pre":
            emit()
            p = _pre_md(c)
            if p:
                pieces.append(p)
        elif n == "code":
            # <code> is ALWAYS inline code (only <pre> makes a fenced block).
            txt = " ".join(c.get_text().split())
            buf.append("`" + _esc(txt) + "`")
        elif n in ("ul", "ol"):
            emit()
            p = _list_md(c)
            if p:
                pieces.append(p)
        elif n in ("h1", "h2", "h3", "h4", "h5", "h6"):
            emit()
            t = _inline_text(c).strip()
            if t:
                pieces.append(f"**{t}**")
        elif n == "blockquote":
            sub = _walk(c)
            for s in sub:
                buf.append(s)
            if sub:
                emit()
        elif n == "hr":
            emit()
            pieces.append("— • —")
        elif n in _BLOCKISH:
            sub = _walk(c)
            if sub:
                emit()
                pieces.extend(sub)
            else:
                t = _inline_text(c)
                if t:
                    buf.append(t)
        else:
            t = _inline(c)
            if t.strip():
                buf.append(t)
    emit()
    return pieces


def html_to_markdown(html: str, max_chars: int = 12000) -> str:
    """Convert *html* to clean, Telegram-safe markdown. Never raises."""
    # kill Outlook/conditional-comment noise BEFORE parsing (Grafana/MJML)
    html = _strip_mso(html)
    try:
        # "html.parser" is stdlib-backed and always available (no lxml needed).
        soup = BeautifulSoup(html, "html.parser")
    except Exception:  # noqa: BLE001
        return re.sub(r"<[^>]+>", " ", html)[:max_chars]

    for t in soup.find_all(list(_STRIP)):
        t.decompose()

    # comments become Comment nodes under html.parser — strip them all
    # (the last line of defence against `[if mso | IE]` text leaking out)
    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()

    root = soup.body if soup.body else soup
    pieces = _walk(root)
    md = "\n\n".join(p for p in pieces if p and p.strip())
    md = re.sub(r"\n{3,}", "\n\n", md).strip()
    md = _dedupe_lines(md)
    if len(md) > max_chars:
        cut = md[:max_chars]
        nl = cut.rfind("\n")
        if nl > max_chars // 2:
            cut = cut[:nl]
        md = cut + "\n\n… (обрезано — см. исходник письма)"
    return md


def _dedupe_lines(md: str) -> str:
    """Collapse exact-duplicate adjacent lines (Outlook layout doubles rows).

    Keeps the first occurrence of a run; cheap, line-level, cannot break
    markdown.  Handles the 'Row / Row / Row' and 'Row, Row, Row' patterns that
    leak out of Outlook/MSO conditional branches.
    """
    lines = md.split("\n")
    out: list[str] = []
    for ln in lines:
        if ln.strip() and out and ln.rstrip() == out[-1].rstrip():
            continue
        out.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def expandable_blocks(html: str):
    """Walk layout tables in document order without cell caps or deduplication."""
    from app.mail.telegram import Block, Run

    if not re.search(r"<details\b", html, re.I):
        return []
    soup = BeautifulSoup(_strip_mso(html), "html.parser")
    for tag in soup.find_all(list(_STRIP)):
        tag.decompose()
    root = soup.body or soup
    if not root.find("details"):
        return []
    blocks = []
    runs = []

    def boundary():
        if runs and not runs[-1].text.endswith("\n"):
            runs.append(Run("\n"))

    def finish(summary=None):
        while runs and not runs[-1].text.strip():
            runs.pop()
        if runs or summary:
            blocks.append(Block(runs.copy(), summary))
        runs.clear()

    def visit(node, nested=False, depth=0, style="", url=""):
        if isinstance(node, Comment):
            return
        if isinstance(node, NavigableString):
            value = re.sub(r"\s+", " ", str(node))
            if not runs or runs[-1].text.endswith((" ", "\n")):
                value = value.lstrip()
            if value:
                runs.append(Run(value, style, url))
            return
        name = node.name
        if name == "details":
            summary = node.find("summary", recursive=False)
            title = " ".join(summary.stripped_strings) if summary else ""
            if nested:
                boundary()
                runs.append(Run("  " * depth + "• " + (title or "Подробности"), "b"))
                boundary()
            else:
                finish()
            for child in node.children:
                if child is not summary:
                    visit(child, True, depth + 1)
            if nested:
                boundary()
            else:
                finish(title)
            return
        if name == "br":
            boundary()
            return
        if name in ("td", "th") and runs and not runs[-1].text.endswith("\n"):
            runs.append(Run(" │ "))
        line = name in _BLOCKISH - {"span"} or name == "tr"
        if line:
            boundary()
        if name in ("ol", "ul"):
            for i, item in enumerate(node.find_all("li", recursive=False), 1):
                prefix = f"{i}. " if name == "ol" else "• "
                runs.append(Run("  " * max(0, depth - 1) + prefix))
                for child in item.children:
                    visit(child, nested, depth + 1)
                boundary()
            return
        if name == "a":
            url = node.get("href", "").strip()
        if name in ("strong", "b", "th", "h1", "h2", "h3"):
            style = "b"
        elif name in ("em", "i"):
            style = "i"
        if name == "pre":
            runs.append(Run(node.get_text(), "" if nested else "pre"))
        else:
            for child in node.children:
                visit(child, nested, depth, style, url)
        if line:
            boundary()

    visit(root)
    finish()
    return blocks if any(b.summary is not None for b in blocks) else []
