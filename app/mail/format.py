"""MIME parsing + formatting for Telegram delivery.

Design goals:
- Robust to any reasonable RFC 822 / MIME mail (multipart, nested, HTML, text).
- No crashes on missing headers, weird encodings, or binary parts.
- Split bodies to fit Telegram's 4096-char message limit.
- Surface attachments with filename/size so callers can decide delivery.
- Preserve the raw .eml for the "source" button.
"""
from __future__ import annotations

import email
import logging
import re
from dataclasses import dataclass, field
from email.message import Message

import html2text

log = logging.getLogger(__name__)

# Telegram hard limit for a single text message.
TG_MESSAGE_LIMIT = 4096
_SAFE_FILENAME_RE = re.compile(r"[^\w.\-@\u0400-\u04FF]", re.UNICODE)


@dataclass
class Attachment:
    filename: str
    content_type: str
    size: int
    payload: bytes  # decoded bytes

    def sanitized_filename(self) -> str:
        base = self.filename or "attachment"
        # Keep extension, strip path + weird control chars.
        name = base.replace("\\", "/").split("/")[-1] or "attachment"
        cleaned = _SAFE_FILENAME_RE.sub("_", name).strip() or "attachment"
        return cleaned[:150]


@dataclass
class FormattedMessage:
    subject: str
    from_addr: str
    to_addrs: str
    date_display: str
    body: str  # already html2text-processed, markdown-ish text
    html_body: str  # raw html fallback
    attachments: list[Attachment] = field(default_factory=list)
    total_size: int = 0
    raw_eml: bytes = b""
    message_id: str = ""

    def split_body(self, limit: int = TG_MESSAGE_LIMIT) -> list[str]:
        return split_into_chunks(self.body, limit)


def _decode_part(part: Message) -> tuple[bytes, str]:
    """Return (payload_bytes, content_type) for a single MIME part.

    Handles CTE (base64/quoted-printable) and falls back to raw payload.
    """
    ctype = part.get_content_type() or "application/octet-stream"
    raw = part.get_payload(decode=True)
    if raw is None:
        # Fallback: raw string payload (rare, no CTE).
        payload = part.get_payload()
        raw = payload.encode("utf-8", "replace") if isinstance(payload, str) else b""
    return raw or b"", ctype


def _iter_leaves(msg: Message):
    """Yield non-multipart leaf parts in document order (classic API)."""
    if not msg.is_multipart():
        yield msg
        return
    for part in msg.walk():
        if not part.is_multipart():
            yield part


def _extract_attachments(msg: Message) -> list[Attachment]:
    out: list[Attachment] = []
    seen_ids = set()
    for part in _iter_leaves(msg):
        is_att = part.get_content_disposition() == "attachment"
        if not (is_att or part.get_filename()):
            continue
        filename = part.get_filename() or "attachment"
        try:
            payload, ctype = _decode_part(part)
        except Exception as e:  # noqa: BLE001 — corrupt part: keep going
            log.debug("skipping undecodable attachment %r: %s", filename, e)
            continue
        att = Attachment(filename=filename, content_type=ctype, size=len(payload), payload=payload)
        key = (att.sanitized_filename(), att.size)
        if key not in seen_ids:
            seen_ids.add(key)
            out.append(att)
    return out


def _to_text_or_md(part: Message) -> tuple[str, str]:
    """Return (text_or_markdown, raw_html). Pick best body part first."""
    ctype = part.get_content_type()
    if ctype == "text/html":
        payload, _ = _decode_part(part)
        html = payload.decode("utf-8", "replace")
        h2t = html2text.HTML2Text()
        h2t.body_width = 0  # no wrapping
        h2t.ignore_images = True
        md = h2t.handle(html)
        # Strip the auto "View original" link that html2text inserts.
        md = re.sub(r"\[View original\]\([^)]*\)\s*", "", md)
        return md, html
    if ctype and ctype.startswith("text/"):
        payload, _ = _decode_part(part)
        text = payload.decode("utf-8", "replace")
        # Normalise hard wraps / trailing spaces
        lines = [ln.rstrip() for ln in text.splitlines()]
        text = "\n".join(lines)
        return text, ""
    return "", ""


def format_email(raw: bytes, *, chunk_limit: int = TG_MESSAGE_LIMIT) -> FormattedMessage:
    """Parse raw .eml bytes into a FormattedMessage without raising.

    Uses the classic (compat32) Message API for maximum compatibility with
    get_payload(decode=...), is_multipart(), iter_parts().
    Never raises on malformed mail; degrades gracefully.
    """
    msg = email.message_from_bytes(raw)

    subject = (msg.get("Subject") or "(no subject)").strip().replace("\n", " ")
    if len(subject) > 300:
        subject = subject[:300] + "…"

    def _addr(header: str) -> str:
        raw_header = msg.get(header) or ""
        # email.policy.default returns formatted "Name <a@b>" already.
        return str(raw_header).strip()

    from_addr = _addr("From")
    to_addrs = _addr("To")
    date_obj = msg.get("Date")
    date_display = str(date_obj) if date_obj else ""

    text_body = ""
    html_body = ""
    if msg.is_multipart():
        # Prefer newest-looking text body: first text/plain then first text/html.
        leaves = list(_iter_leaves(msg))
        for leaf in leaves:
            if leaf.get_content_type() == "text/plain" and not text_body:
                text_body, _ = _to_text_or_md(leaf)
        for leaf in leaves:
            if leaf.get_content_type() == "text/html" and not html_body:
                _, html_body = _to_text_or_md(leaf)
                # Also grab markdown if we don't have text
                if not text_body:
                    t, _ = _to_text_or_md(leaf)
                    text_body = t
    else:
        text_body, html_body = _to_text_or_md(msg)

    attachments = _extract_attachments(msg)
    total = sum(a.size for a in attachments) + len(raw)

    message_id = str(msg.get("Message-ID") or "").strip()

    return FormattedMessage(
        subject=subject,
        from_addr=from_addr,
        to_addrs=to_addrs,
        date_display=date_display,
        body=text_body.strip(),
        html_body=html_body,
        attachments=attachments,
        total_size=total,
        raw_eml=raw,
        message_id=message_id,
    )


def split_into_chunks(text: str, limit: int = TG_MESSAGE_LIMIT) -> list[str]:
    """Naive splitter that respects paragraph boundaries when possible."""
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    # Try to break on blank lines, then single newlines, then hard cut.
    paras = re.split(r"\n\s*\n", text)
    buf = ""
    for p in paras:
        candidate = (buf + "\n\n" + p).strip("\n") if buf else p
        if len(candidate) <= limit:
            buf = candidate
            continue
        if buf:
            chunks.append(buf)
            buf = ""
        while len(p) > limit:
            cut = p[:limit]
            # Prefer to break at last newline within the window.
            nl = cut.rfind("\n")
            if nl > limit // 2:
                cut = cut[:nl]
            chunks.append(cut)
            p = p[len(cut):].lstrip("\n")
        buf = p
    if buf:
        chunks.append(buf)
    return [c for c in chunks if c]


def display_attachment_lines(fmt: FormattedMessage) -> str:
    """Human-friendly attachment list for the delivery message."""
    if not fmt.attachments:
        return ""
    lines = []
    for i, a in enumerate(fmt.attachments, 1):
        size_mb = a.size / (1024 * 1024)
        size_str = f"{size_mb:.2f} MB" if a.size >= 1024 * 1024 else f"{a.size // 1024} KB"
        lines.append(f"{i}. {a.sanitized_filename()} — {size_str}")
    return "\n".join(lines)


def message_id_or_hash(fmt: FormattedMessage) -> str:
    """Stable dedup key: prefer Message-ID, else sha1(envelope+body-head)."""
    if fmt.message_id:
        return fmt.message_id.strip()
    import hashlib

    h = hashlib.sha1()
    h.update(fmt.from_addr.encode("utf-8", "replace"))
    h.update(fmt.to_addrs.encode("utf-8", "replace"))
    h.update(fmt.subject.encode("utf-8", "replace"))
    h.update(fmt.date_display.encode("utf-8", "replace"))
    return "sha1:" + h.hexdigest()
