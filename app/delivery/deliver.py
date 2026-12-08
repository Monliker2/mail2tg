"""Delivery pipeline: raw mail → Telegram chats.

Steps:
 1. oversize guard (total payload > ATTACHMENT_MAX_BYTES → notify, skip)
 2. format (app.mail.format)
 3. dedup by (mailbox_id, message_id) via the ledger table
 4. fan out to every route chat: header, body chunks, attachments
 5. ledger row: success only. Failed deliveries are NOT recorded, so the
    worker's next cycle retries them (UID watermark advances only when the
    whole batch delivered cleanly).

Senders are injected → testable without aiogram / Telegram.
The ledger uses the sync SQLite engine (fast, thread-safe inserts).
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial

from app.config import get_settings
from app.delivery.ledger import ledger_exists, record_ledger
from app.mail.format import (
    FormattedMessage,
    format_email,
    message_id_or_hash,
)

log = logging.getLogger(__name__)


@dataclass
class DeliveryReport:
    delivered: int = 0
    skipped_oversize: bool = False
    duplicate: bool = False
    gave_up: bool = False
    errors: list[str] = field(default_factory=list)


SenderFn = Callable[[int, str], Awaitable[None]]
FileSenderFn = Callable[[int, str, bytes], Awaitable[None]]

MAX_DELIVERY_ATTEMPTS = 3
# (mailbox_id, message_id) → consecutive failed attempts (in-memory)
_fail_counts: dict[tuple[int, str], int] = {}


async def deliver_message(
    mailbox_id: int,
    uid: int,
    raw: bytes,
    *,
    text_sender: SenderFn,
    file_sender: FileSenderFn,
    oversize: bool = False,
    msg_size: int = 0,
    folder: str | None = None,
) -> DeliveryReport:
    settings = get_settings()
    report = DeliveryReport()
    # Authoritative total size (prefer RFC822.SIZE the worker already knew,
    # else the in-memory length).
    total = msg_size or len(raw)

    # ---- 1. oversize guard: explicit flag OR length over Telegram limit ----
    if oversize or total > settings.ATTACHMENT_MAX_BYTES:
        fmt = _cheap_header(raw)
        mid = message_id_or_hash(fmt)
        total_mb = total / (1024 * 1024)
        await _fanout_text(
            mailbox_id,
            (
                f"⚠️ **Письмо пропущено — слишком большое**\n"
                f"{fmt.subject}\nот: {fmt.from_addr}\n"
                f"размер: {total_mb:.1f} МБ "
                f"(лимиты: {settings.ATTACHMENT_MAX_BYTES // (1024 * 1024)} МБ/вложение, "
                f"{settings.MAX_MAIL_BYTE_CAP // (1024 * 1024)} МБ/письмо — "
                f"скачай его напрямую в ящике)"
            ),
            text_sender,
        )
        if not ledger_exists(mailbox_id, mid):
            record_ledger(
                mailbox_id, mid, uid, fmt.subject, total, "skipped_oversize"
            )
        report.skipped_oversize = True
        return report

    # ---- 2. format ----
    fmt = format_email(raw)
    mid = message_id_or_hash(fmt)

    # ---- 3. dedup (sync check, fast) ----
    if ledger_exists(mailbox_id, mid):
        report.duplicate = True
        log.info("duplicate skipped mb=%s mid=%s", mailbox_id, mid[:48])
        return report

    routes = _route_targets(mailbox_id)
    chat_ids = [chat_id for chat_id, _ in routes]
    if not chat_ids:
        log.warning("mailbox %s has no routes; nothing to deliver", mailbox_id)
        report.errors.append("нет подключённых чатов (routes)")
        return report

    # ---- 4. archive FIRST (best-effort) → record id powers inline-reply tagging ----
    rid = await _record_if_enabled(mailbox_id, uid, fmt, raw, chat_ids[0] if chat_ids else 0, folder=folder)

    # ---- 5. deliver to each chat ----
    failures = 0
    for chat_id, thread_id in routes:
        try:
            await _deliver_one(
                chat_id=chat_id,
                fmt=fmt,
                text_sender=partial(text_sender, message_thread_id=thread_id) if thread_id is not None else text_sender,
                file_sender=partial(file_sender, message_thread_id=thread_id) if thread_id is not None else file_sender,
                settings=settings,
                record_id=rid,
            )
            report.delivered += 1
        except Exception as e:
            log.exception("delivery to chat %s failed", chat_id)
            report.errors.append(f"chat {chat_id}: {e}")
            failures += 1

    # ---- 5. ledger: success only → failures retry next cycle ----
    if failures < len(chat_ids):
        _fail_counts.pop((mailbox_id, mid), None)
        if not ledger_exists(mailbox_id, mid):
            record_ledger(
                mailbox_id, mid, uid,
                fmt.subject[:512], len(raw), "delivered", chat_ids[0],
            )
    else:
        # All chats failed: retry a limited number of times, then park as
        # failed so one permanently-broken chat can't clog the mailbox.
        key = (mailbox_id, mid)
        _fail_counts[key] = _fail_counts.get(key, 0) + 1
        report.gave_up = _fail_counts[key] >= MAX_DELIVERY_ATTEMPTS
        if report.gave_up and not ledger_exists(mailbox_id, mid):
            record_ledger(
                mailbox_id, mid, uid,
                fmt.subject[:512], len(raw), "failed", 0,
            )
    return report


# ---------------------------------------------------------------------------
# internals
# ---------------------------------------------------------------------------

async def _record_if_enabled(
    mailbox_id: int, uid: int, fmt, raw: bytes, chat_id: int, *, folder: str | None = None
) -> int | None:
    """Archive the raw .eml + metadata. Never raises (best-effort).

    Returns the record id (powers inline-reply tagging / `/reply` /source)
    or None when archival is skipped/fails.
    """
    try:
        from sqlalchemy import select

        from app.db.models import Mailbox
        from app.delivery import records
        from app.imap._syncdb import _factory

        F = _factory()
        with F() as s:
            owner = (
                s.execute(select(Mailbox.user_id).where(Mailbox.id == mailbox_id))
            ).scalar_one_or_none()
        if owner is None:
            return None
        mid = message_id_or_hash(fmt)
        rid = await records.record_delivery(
            mailbox_id=mailbox_id,
            tg_id=owner,
            message_id=mid,
            uid=uid,
            folder=folder,
            subject=fmt.subject,
            from_addr=fmt.from_addr,
            to_addr=fmt.to_addrs,
            body=fmt.body,
            raw=raw,
            chat_id=chat_id,
        )
        log.info("archived mb=%s mid=%s → record %s", mailbox_id, mid[:24], rid)
        return rid
    except Exception:
        log.exception("archival step failed mb=%s", mailbox_id)
        return None


def _route_targets(mailbox_id: int) -> list[tuple[int, int | None]]:
    from sqlalchemy import select

    from app.db.models import Route
    from app.imap._syncdb import _factory

    F = _factory()
    with F() as s:
        return [
            (row[0], row[1])
            for row in s.execute(select(Route.chat_id, Route.message_thread_id).where(Route.mailbox_id == mailbox_id))
        ]


async def _fanout_text(mailbox_id: int, text: str, text_sender: SenderFn) -> None:
    for chat_id, thread_id in _route_targets(mailbox_id):
        import contextlib

        with contextlib.suppress(Exception):
            kwargs = {"message_thread_id": thread_id} if thread_id is not None else {}
            await text_sender(chat_id, text, **kwargs)


def _combine_messages(parts: list[str], limit: int) -> list[str]:
    """Join small parts (header + body chunks + notes) into as few
    messages as possible, breaking on newlines, capped at *limit*."""
    out: list[str] = []
    buf = ""
    for part in parts:
        candidate = buf + ("\n\n" if buf else "") + part
        if len(candidate) <= limit:
            buf = candidate
            continue
        if buf:
            out.append(buf)
            buf = ""
        # oversized single part → hard-split
        while len(part) > limit:
            cut = part[:limit]
            nl = cut.rfind("\n")
            if nl > limit // 2:
                cut = part[:nl]
            out.append(cut)
            part = part[len(cut):].lstrip("\n")
        buf = part
    if buf:
        out.append(buf)
    return [c for c in out if c]


def _mail_action_kb(record_id: int):
    """Inline «Исходник» button for one delivered email.

    Reply on purpose has NO button: answering is done by replying (swipe left)
    to the mail message — the bot reads the record tag from the quoted message.
    """
    try:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    except Exception:  # noqa: BLE001 — test context without aiogram
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📄 Исходник", callback_data=f"src:{record_id}"),
            ]
        ]
    )


async def _send_text_maybe_kb(text_sender, chat_id: int, text: str, kb) -> None:
    """Send text, attaching the keyboard where the sender supports it."""
    if kb is None:
        await text_sender(chat_id, text)
        return
    try:
        await text_sender(chat_id, text, kb)
    except TypeError:
        # 2-arg sender (tests/stubs) — no keyboard, text still goes through.
        await text_sender(chat_id, text)


async def _deliver_one(
    *,
    chat_id: int,
    fmt: FormattedMessage,
    text_sender: SenderFn,
    file_sender: FileSenderFn,
    settings,
    record_id: int | None = None,
) -> None:
    limit = int(settings.MESSAGE_CHUNK_CHARS or 4000)
    kb = _mail_action_kb(record_id) if record_id is not None else None

    # ---- header + body in as few messages as possible (ideally one) ----
    header_lines = [f"📩 **{fmt.subject}**"]
    if fmt.from_addr:
        header_lines.append(f"от: {fmt.from_addr}")
    if fmt.forwarding:
        header_lines.append(f"⤵ пересылка: {fmt.forwarding}")
    if fmt.date_display:
        header_lines.append(fmt.date_display[:40])
    if record_id is not None:
        # hidden-from-eye-but-not-from-text record tag: quoting THIS message
        # lets the inline-reply router find the email (see app/bot/inline_reply.py)
        header_lines.append(f"\u200dmail2tg:{record_id}")
    header = "\n".join(header_lines)

    body = (fmt.body or "").strip()
    if not body:
        body = "(письмо без текста" + (", см. кнопки/вложение" if fmt.html_body else "") + ")"
    # Split on paragraph/line boundaries — a hard slice at `limit` can cut a
    # code fence or a [label](url) link mid-token and break its formatting.
    from app.mail.format import split_into_chunks
    body_parts = split_into_chunks(body, limit) if len(body) > limit else [body]

    # header sticks to the FIRST body chunk — never its own message
    first = header + "\n\n" + body_parts[0]
    parts = [first]
    parts.extend(body_parts[1:])

    # ---- attachments first (files + summary line built after) ----
    notes: list[str] = []
    attachments = fmt.attachments
    if attachments:
        ok, skipped = 0, 0
        for a in attachments:
            if a.size > settings.ATTACHMENT_MAX_BYTES:
                notes.append(
                    f"⚠️ вложение `{a.sanitized_filename()}` — "
                    f"{a.size // (1024 * 1024)} МБ, пропущено "
                    f"(лимит {settings.attachment_max_mb} МБ — скачай в ящике)"
                )
                skipped += 1
                continue
            try:
                await file_sender(chat_id, a.sanitized_filename(), a.payload)
                ok += 1
            except Exception as e:  # noqa: BLE001
                log.warning(
                    "attachment send failed %s → %s: %s",
                    a.sanitized_filename(), chat_id, e,
                )
                skipped += 1
        suffix = ", пропущено {}".format(skipped) if skipped else ""
        notes.append(f"📎 вложений: {len(attachments)} (отправлено {ok}{suffix})")

    if notes:
        parts.append("\n".join(notes))
    combined = _combine_messages(parts, limit)
    for i, m in enumerate(combined):
        await _send_text_maybe_kb(text_sender, chat_id, m, kb if i == 0 else None)


def _cheap_header(raw: bytes) -> FormattedMessage:
    """Minimal parse (never raises), used only for oversize notifications."""
    try:
        import email

        msg = email.message_from_bytes(raw)
        return FormattedMessage(
            subject=_decode_header(msg.get("Subject")) or "(no subject)",
            from_addr=_decode_header(msg.get("From")),
            to_addrs="",
            date_display=str(msg.get("Date") or ""),
            body="",
            html_body="",
            message_id=str(msg.get("Message-ID") or "").strip(),
            raw_eml=b"",
        )
    except Exception:  # noqa: BLE001
        return FormattedMessage(
            subject="(no subject)", from_addr="?", to_addrs="",
            date_display="", body="", html_body="", message_id="", raw_eml=b"",
        )
