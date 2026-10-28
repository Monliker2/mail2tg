"""Reply service: eligibility, rate limit, send, audit log.

Kept deliberately thin so the bot handler stays readable.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict, deque
from datetime import UTC, datetime

from app.config import get_settings
from app.crypto import decrypt_secret_safe
from app.db.database import get_session_factory
from app.db.models import EventLog, Mailbox, User
from sqlalchemy import select
from app.outbox.smtp import (
    SmtpAccount,
    SmtpAuthError,
    SmtpConfigError,
    SmtpSendError,
    send_reply,
)

log = logging.getLogger(__name__)

# Per-process sliding-window rate limiter (in-memory; acceptable at this
# scale — every mailbox owner is human-paced, and a restart resetting a
# 20/hr window is harmless).
_reply_windows: dict[int, deque[datetime]] = defaultdict(deque)


class ReplyNotAllowed(Exception):
    """Eligibility failed (plan, SMTP not configured, not owner)."""


def _rate_ok(tg_id: int) -> bool:
    limit = get_settings().RATE_REPLY_PER_HOUR
    now = datetime.now(UTC)
    win = _reply_windows[tg_id]
    while win and (now - win[0]).total_seconds() > 3600:
        win.popleft()
    if len(win) >= limit:
        return False
    win.append(now)
    return True


async def can_reply(tg_id: int, mailbox_id: int) -> tuple[bool, str]:
    """(ok, reason) — check global switch, ownership, SMTP config, user status."""
    s = get_settings()
    from app.db.models import Setting

    enabled = s.SMTP_REPLIES_ENABLED
    # Per-user override: User.smtp_allowed — NULL = follow the global switch,
    # False = deny even if global is on, True = allow even if global is off.
    per_user: bool | None = None  # None = unset → follow global
    override = False
    try:
        async with get_session_factory()() as session:
            row = (
                await session.execute(select(Setting).where(Setting.key == "smtp_replies_enabled"))
            ).scalar_one_or_none()
            urow = (await session.execute(select(User).where(User.tg_id == tg_id))).scalar_one_or_none()
        if row is not None:
            enabled = row.value.strip().lower() in ("1", "true", "yes", "on")
        if urow is not None and urow.smtp_allowed is not None:
            per_user = bool(urow.smtp_allowed)
            override = True
    except Exception:  # noqa: BLE001
        pass  # keep env default
    if per_user is None:
        per_user = enabled
    if not per_user:
        return False, "ответы по SMTP выключены" + (" для тебя лично" if override else "") + " администратором"
    async with get_session_factory()() as session:
        mb = await session.get(Mailbox, mailbox_id)
        if mb is None:
            return False, "ящик не найден"
        if mb.user_id != tg_id:
            return False, "это не твой ящик"
        if mb.smtp_host is None or mb.smtp_pass_encrypted is None:
            return False, "у ящика не настроен SMTP — добавь в боте: `/mailbox smtp <id_ящика>`"
    return True, ""


async def send_reply_safe(
    *,
    tg_id: int,
    mailbox_id: int,
    to_addr: str,
    body: str,
    reference_id: str = "",
    in_reply_to: str | None = None,
    subject: str = "",
) -> tuple[bool, str]:
    """Full reply path: checks → rate limit → send → audit. Returns (ok, text)."""
    ok, reason = await can_reply(tg_id, mailbox_id)
    if not ok:
        await _log(tg_id, mailbox_id, "reply_denied", reason)
        return False, reason
    if not _rate_ok(tg_id):
        await _log(tg_id, mailbox_id, "reply_rate_limited", f"лимит {get_settings().RATE_REPLY_PER_HOUR}/ч")
        return False, "лимит ответов в час исчерпан — попробуй позже"

    async with get_session_factory()() as session:
        mb = await session.get(Mailbox, mailbox_id)
        account = SmtpAccount(
            host=mb.smtp_host or "",
            port=int(mb.smtp_port or 587),
            use_ssl=int(mb.smtp_port or 0) == 465,
            starttls=bool(mb.smtp_starttls is not False),
            user=mb.smtp_user or mb.imap_user or "",
            password=decrypt_secret_safe(mb.smtp_pass_encrypted) or "",
            from_addr=mb.smtp_from or mb.imap_user or "",
        )

    def _do() -> str:
        return send_reply(
            account=account,
            to_addr=to_addr,
            body_text=body,
            reference_id=reference_id,
            in_reply_to=in_reply_to,
            subject=subject,
        )

    try:
        mid = await asyncio.get_running_loop().run_in_executor(None, _do)
    except SmtpAuthError as e:
        await _log(tg_id, mailbox_id, "reply_failed", f"auth: {e}")
        return False, "SMTP-авторизация отклонена — проверь логин/пароль у /mailbox smtp"
    except SmtpSendError as e:
        await _log(tg_id, mailbox_id, "reply_failed", str(e)[:200])
        return False, f"не удалось отправить: {str(e)[:160]}"
    except SmtpConfigError as e:
        return False, str(e)
    await _log(tg_id, mailbox_id, "reply_sent", f"to={to_addr} mid={mid}")
    return True, "📨 Отправлено!"


async def _log(tg_id: int, mailbox_id: int, action: str, detail: str) -> None:
    try:
        async with get_session_factory()() as session:
            session.add(EventLog(tg_id=tg_id, action=action, detail=(detail or "")[:500]))
            await session.commit()
    except Exception as e:  # noqa: BLE001 — audit must never break replies
        log.debug("reply audit log failed: %s", e)
