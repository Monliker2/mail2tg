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
from email.header import decode_header, make_header
from email.message import Message

from app.mail.telegram import Block

log = logging.getLogger(__name__)

# Telegram hard limit for a single text message.
TG_MESSAGE_LIMIT = 4096
_SAFE_FILENAME_RE = re.compile(r"[^\w.\-@\u0400-\u04FF]", re.UNICODE)
_FOR_RE = re.compile(r"\bfor\s*<([^<>]+)>", re.I)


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
    forwarding: str = ""  # "a → b → c" path when the mail was bounced/forwarded

    body_is_html: bool = False
    blocks: list[Block] = field(default_factory=list)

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
    """Return (text_or_markdown, raw_html). Pick best body part first.

    HTML is rendered to clean markdown (tables as aligned code blocks,
    lists, bold), plain text used as-is.
    """
    ctype = part.get_content_type()
    if ctype == "text/html":
        payload, _ = _decode_part(part)
        html = _detect_and_decode(payload, part)
        try:
            from app.mail.html2md import html_to_markdown

            md = html_to_markdown(html).strip()
        except Exception:  # noqa: BLE001 — converter broke: fallback
            import html2text

            h2t = html2text.HTML2Text()
            h2t.body_width = 0
            h2t.ignore_images = True
            md = h2t.handle(html)
            md = re.sub(r"\[View original\]\([^)]*\)\s*", "", md)
        return md, html
    if ctype and ctype.startswith("text/"):
        payload, _ = _decode_part(part)
        text = _detect_and_decode(payload, part)
        lines = [ln.rstrip() for ln in text.splitlines()]
        text = "\n".join(lines)
        return text, ""
    return "", ""


def _decode_header(value: str | None) -> str:
    """Decode RFC 2047 encoded-words (=?utf-8?Q?...?=) into plain text."""
    if not value:
        return ""
    raw_value = str(value)
    try:
        decoded = str(make_header(decode_header(raw_value)))
    except Exception:  # noqa: BLE001 — malformed header: use raw
        return raw_value.replace("\r", " ").replace("\n", " ").strip()
    return decoded.replace("\r", " ").replace("\n", " ").strip()


# ---------------------------------------------------------------------------
# Charset detection.
#
# Real-world mail frequently has a text/plain or text/html leaf that either
# omits charset entirely (very common in 90s-era forwarded chains and in
# Russian corporate mail using KOI8-R / CP866 / MacCyr) or declares one that
# doesn't match the byte sequence. We pick the best from a fixed candidate
# set using:
#   1) declared charset first (if the codec even exists and the bytes decode);
#   2) otherwise each candidate codec that decodes the whole payload cleanly;
#   3) score the resulting text by Cyrillic letter frequency, with a heavy
#      penalty for uppercase Cyrillic mid-word (a signature of double-decoded
#      or single-byte-charset text);
#   4) fall back to utf-8 with replacement so we never raise.
# ---------------------------------------------------------------------------

_RU_FREQ: dict[str, float] = {
    # Lowercase Cyrillic — weights are relative letter frequencies in Russian
    # prose (lowercased) so that "п/е/р/с/т/в/л/м/д/н/а/и" dominate, while rare
    # letters (ц, щ, ш, х, ф, ъ, е) weigh low. Uppercase Cyrillic mid-word is a
    # strong anti-signal, handled below.
    "е": 5.0, "а": 5.0, "о": 4.0, "и": 4.0, "т": 3.2, "н": 3.2,
    "с": 3.0, "м": 3.0, "р": 3.0, "в": 2.6, "л": 2.4, "к": 2.3,
    "д": 2.1, "г": 2.0, "б": 2.0, "з": 1.9, "я": 1.9, "ч": 1.8,
    "п": 1.8, "ю": 1.7, "х": 1.6, "ш": 1.4, "щ": 1.1, "ц": 1.0,
    "ф": 1.0, "ы": 0.9, "ь": 0.9, "э": 0.8, "ъ": 0.5, "ё": 0.6,
}

_RU_VOWELS = "аеиоуэяы"          # most common vowels in Russian (incl. и/ы/э)
_RU_RARE  = "йцшщъёю"           # rare letters — a high density of these is a
                                # red flag for UTF-8 bytes misread as cp1251/koi8

_CANDIDATE_CODECS: tuple[str, ...] = (
    "utf-8",
    "windows-1251",
    "koi8-r",
    "cp866",
    "mac-cyrillic",
    "iso-8859-5",
)


def _score_single_byte(text: str) -> float:
    """Rate a decoded single-byte text by Cyrillic quality.

    Real Russian prose decodes to mostly lowercase/common Cyrillic with few
    mid-word capitals.  A WRONG single-byte codec applied to the same bytes
    yields mid-word capitals and rare letters, which we penalise.
    """
    score = 0.0
    prev_space = True
    for ch in text:
        code = ord(ch)
        if 0x0430 <= code <= 0x044F:        # lowercase Cyrillic а-я
            score += _RU_FREQ.get(ch, 0.0)
            prev_space = False
        elif 0x0410 <= code <= 0x042F:      # uppercase Cyrillic А-Я
            if prev_space:
                score += 0.6 * _RU_FREQ.get(ch.lower(), 0.3)
            else:
                score -= 1.8                # mid-word capital → wrong codec
            prev_space = False
        elif ch.lower() in _RU_VOWELS:
            prev_space = False
        elif ch == " ":
            prev_space = True
        else:
            prev_space = False
    return score


def _detect_and_decode(raw: bytes, part: Message | None = None) -> str:
    """Decode a text/* leaf's byte payload, selecting the right charset.

    Strategy (ordered, each step only if the previous one is inconclusive):
      1. Declared ``charset=`` if it decodes the bytes strictly.
      2. Strict UTF-8 if the whole payload is valid UTF-8 — real-world UTF-8
         mail never happens to be a valid single-byte Cyrillic stream, so this
         is the correct pick by far.
      3. Byte payload is not valid UTF-8 → it's a single-byte legacy charset.
         Decode with each candidate codec (all accept any byte) and keep the
         highest-scoring Russian text.
      4. Last resort: UTF-8 with replacement so we never raise.
    """
    # 1) declared charset
    declared = None
    if part is not None:
        ct = part.get("Content-Type") or ""
        m = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9_\-\+]+)", ct, re.I)
        if m:
            declared = m.group(1).lower()
    if declared:
        try:
            return raw.decode(declared)
        except (LookupError, UnicodeDecodeError):
            pass

    # 2) valid UTF-8?
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass

    # 3) legacy single-byte cascade
    best_text: str | None = None
    best_score = float("-inf")
    for enc in ("windows-1251", "koi8-r", "cp866", "mac-cyrillic", "iso-8859-5"):
        try:
            candidate = raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
        sc = _score_single_byte(candidate)
        if sc > best_score:
            best_score = sc
            best_text = candidate
    if best_text is not None:
        return best_text

    # 4) safe fallback
    return raw.decode("utf-8", "replace")


def _forwarding_chain(msg: Message) -> str:
    """Reconstruct the send→deliver path when a mail was bounced/forwarded.

    `Received:` headers stack newest-on-top and each carries `for <recipient>`.
    Reversing them yields the chronological hop order; prepending the author
    gives `author → mid-hop(s) → final`.  Works for rules/bounce/forward
    regardless of the provider (no reliance on X-Yandex-Fwd / Delivered-To,
    which are hints used only to avoid a spurious "forwarded" flag).

    Returns "" for a direct (two-address) mail so it renders nothing.
    """
    try:
        recv = msg.get_all("Received") or []
    except Exception:  # noqa: BLE001
        recv = []
    hops_rev = []
    for rcv in recv:
        m = _FOR_RE.search(str(rcv))
        if m:
            hop = m.group(1).strip().lower()
            if hop:
                hops_rev.append(hop)
    hops = list(reversed(hops_rev))  # oldest hop first

    author = ""
    m = re.search(r"<([^<>]+)>", str(msg.get("From") or ""))
    if m:
        author = m.group(1).strip().lower()
    if not author:
        author = str(msg.get("From") or "").strip().lower()

    # de-duplicate adjacent repeats (mailers sometimes repeat the target)
    seq = [author]
    for h in sorted(set(hops), key=hops.index):
        if h and (not seq or seq[-1] != h):
            seq.append(h)
    while len(seq) > 1 and seq[0] == seq[1]:
        seq.pop(1)

    if len(seq) < 2:
        return ""
    # Direct mail: author → single recipient is NOT a forward.
    if len(seq) == 2:
        return ""
    return " → ".join(s for s in seq if s)


def format_email(raw: bytes, *, chunk_limit: int = TG_MESSAGE_LIMIT) -> FormattedMessage:
    """Parse raw .eml bytes into a FormattedMessage without raising.

    Uses the classic (compat32) Message API for maximum compatibility with
    get_payload(decode=...), is_multipart(), iter_parts().
    Never raises on malformed mail; degrades gracefully.
    """
    msg = email.message_from_bytes(raw)

    subject = _decode_header(msg.get("Subject"))
    if not subject:
        subject = "(no subject)"
    if len(subject) > 300:
        subject = subject[:300] + "…"

    from_addr = _decode_header(msg.get("From"))
    to_addrs = _decode_header(msg.get("To"))
    date_obj = msg.get("Date")
    date_display = str(date_obj) if date_obj else ""

    text_body = ""
    html_body = ""
    from app.mail.html2md import expandable_blocks

    blocks = []
    html_part = None

    def body_parts(part):
        if part.get_content_disposition() == "attachment" or part.get_filename():
            return
        if part.get_content_maintype() == "message":
            return
        if part.is_multipart():
            for child in part.get_payload():
                yield from body_parts(child)
        else:
            yield part

    for leaf in body_parts(msg):
        if leaf.get_content_type() == "text/plain" and not text_body:
            text_body, _ = _to_text_or_md(leaf)
        elif leaf.get_content_type() == "text/html":
            candidate = _detect_and_decode(_decode_part(leaf)[0], leaf)
            try:
                blocks = expandable_blocks(candidate)
            except Exception:
                log.warning("Cannot render details, using standard body", exc_info=True)
            if blocks:
                html_body = candidate
                text_body = "\n\n".join(block.plain() for block in blocks)
                break
            if not html_body:
                html_body = candidate
                html_part = leaf
    body_is_html = bool(blocks or (not text_body and html_part is not None))
    if not text_body and html_part is not None:
        text_body, _ = _to_text_or_md(html_part)

    attachments = _extract_attachments(msg)
    total = sum(a.size for a in attachments) + len(raw)

    message_id = str(msg.get("Message-ID") or "").strip()
    forwarding = _forwarding_chain(msg)

    return FormattedMessage(
        subject=subject,
        from_addr=from_addr,
        to_addrs=to_addrs,
        date_display=date_display,
        body=text_body.strip(),
        blocks=blocks,
        body_is_html=body_is_html,
        html_body=html_body,
        attachments=attachments,
        total_size=total,
        raw_eml=raw,
        message_id=message_id,
        forwarding=forwarding,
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
