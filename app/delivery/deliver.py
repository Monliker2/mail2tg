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
) -> DeliveryReport:
    settings = get_settings()
    report = DeliveryReport()

    # ---- 1. oversize guard (TOTAL payload) ----
    if len(raw) > settings.ATTACHMENT_MAX_BYTES:
        fmt = _cheap_header(raw)
        mid = message_id_or_hash(fmt)
        total_mb = len(raw) / (1024 * 1024)
        await _fanout_text(
            mailbox_id,
            (
                f"⚠️ **Письмо пропущено — слишком большое**\n"
                f"{fmt.subject}\nот: {fmt.from_addr}\n"
                f"размер: {total_mb:.1f} МБ "
                f"(лимит пересылки {settings.attachment_max_mb} МБ — ограничение Telegram)"
            ),
            text_sender,
        )
        if not ledger_exists(mailbox_id, mid):
            record_ledger(
                mailbox_id, mid, uid, fmt.subject, len(raw), "skipped_oversize"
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

    chat_ids = _route_chat_ids(mailbox_id)
    if not chat_ids:
        log.warning("mailbox %s has no routes; nothing to deliver", mailbox_id)
        report.errors.append("нет подключённых чатов (routes)")
        return report

    # ---- 4. deliver to each chat ----
    failures = 0
    for chat_id in chat_ids:
        try:
            await _deliver_one(
                chat_id=chat_id,
                fmt=fmt,
                text_sender=text_sender,
                file_sender=file_sender,
                settings=settings,
            )
            report.delivered += 1
        except Exception as e:
            log.exception("delivery to chat %s failed", chat_id)
            report.errors.append(f"chat {chat_id}: {e}")
            failures += 1

    # ---- 4b. best-effort archival (powers /reply <id>, /source <id>) ----
    await _record_if_enabled(mailbox_id, uid, fmt, raw, chat_ids[0] if chat_ids else 0)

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
    mailbox_id: int, uid: int, fmt, raw: bytes, chat_id: int
) -> None:
    """Archive the raw .eml + metadata. Never raises (best-effort)."""
    try:
        from sqlalchemy import select

        from app.delivery import records
        from app.imap._syncdb import _factory
        from app.db.models import Mailbox

        F = _factory()
        with F() as s:
            owner = (
                s.execute(select(Mailbox.user_id).where(Mailbox.id == mailbox_id))
            ).scalar_one_or_none()
        if owner is None:
            return
        mid = message_id_or_hash(fmt)
        rid = await records.record_delivery(
            mailbox_id=mailbox_id,
            tg_id=owner,
            message_id=mid,
            uid=uid,
            subject=fmt.subject,
            from_addr=fmt.from_addr,
            to_addr=fmt.to_addrs,
            body=fmt.body,
            raw=raw,
            chat_id=chat_id,
        )
        log.info("archived mb=%s mid=%s → record %s", mailbox_id, mid[:24], rid)
    except Exception:  # noqa: BLE001 — archival must never break fan-out
        log.exception("archival step failed mb=%s", mailbox_id)


def _route_chat_ids(mailbox_id: int) -> list[int]:
    from sqlalchemy import select

    from app.db.models import Route
    from app.imap._syncdb import _factory

    F = _factory()
    with F() as s:
        return [
            row[0]
            for row in s.execute(select(Route.chat_id).where(Route.mailbox_id == mailbox_id))
        ]


async def _fanout_text(mailbox_id: int, text: str, text_sender: SenderFn) -> None:
    for chat_id in _route_chat_ids(mailbox_id):
        import contextlib

        with contextlib.suppress(Exception):
            await text_sender(chat_id, text)


async def _deliver_one(
    *,
    chat_id: int,
    fmt: FormattedMessage,
    text_sender: SenderFn,
    file_sender: FileSenderFn,
    settings,
) -> None:
    # header + first body chunk
    lines = [f"📩 **{fmt.subject}**"]
    if fmt.from_addr:
        lines.append(f"от: {fmt.from_addr}")
    if fmt.date_display:
        lines.append(fmt.date_display[:40])
    first = "\n".join(lines)[:4096]
    await text_sender(chat_id, first)

    chunks = fmt.split_body(settings.MESSAGE_CHUNK_CHARS)
    if chunks:
        for c in chunks:
            await text_sender(chat_id, c)
    else:
        if fmt.html_body:
            await text_sender(chat_id, "(тело письма — HTML, см. кнопки/вложение)")
        else:
            await text_sender(chat_id, "(письмо без текста)")

    attachments = fmt.attachments
    if attachments:
        ok, skipped = 0, 0
        for a in attachments:
            if a.size > settings.ATTACHMENT_MAX_BYTES:
                await text_sender(
                    chat_id,
                    f"⚠️ вложение `{a.sanitized_filename()}` — "
                    f"{a.size // (1024 * 1024)} МБ, пропущено "
                    f"(лимит {settings.attachment_max_mb} МБ)",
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
        await text_sender(chat_id, f"📎 вложений: {len(attachments)} " 
                                   f"(отправлено {ok}{', пропущено ' + str(skipped) if skipped else ''})")


def _cheap_header(raw: bytes) -> FormattedMessage:
    """Minimal parse (never raises), used only for oversize notifications."""
    try:
        import email

        msg = email.message_from_bytes(raw)
        return FormattedMessage(
            subject=(msg.get("Subject") or "(no subject)").strip()[:300],
            from_addr=str(msg.get("From") or "").strip(),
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
