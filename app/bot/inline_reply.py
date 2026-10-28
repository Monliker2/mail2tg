"""Inline email reply: quote a delivered mail message and write your answer.

The delivery pipeline stamps each mail message with a hidden record tag
(`\u200dmail2tg:<record_id>` in the header). When the user replies to such a
message (drag-left in Telegram), this router turns the typed text into an SMTP
reply to the original sender. No commands, no menus, no buttons.

Security model (a stray/pasted `mail2tg:<N>` must never divert a reply):
  • The tag is read ONLY from the quoted message (``reply_to_message``) —
    NEVER from the user's own typed text. Pasting `mail2tg:999` into your
    reply body has no effect (it's even stripped from the sent body).
  • The quoted message must be authored by THIS bot (we verify the sender id
    against our own bot id). So quoting your own message, another app's
    message, or a forwarded copy that an attacker crafted cannot trigger it.
  • Even with a valid tag, the record must exist AND belong to this user
    (``get_record`` checks ``tg_id``) and the mailbox must be SMTP-configured.
  Flow:
  • reply has a valid tag + text → send SMTP reply immediately, confirm;
  • reply is to a tagless mail (delivered before the tag existed) → explain
    that only new mails (with the internal mark) can be answered;
  • reply empty / no mail quote → pass through to the generic handling.
"""
from __future__ import annotations

import logging
import re

from aiogram import Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

log = logging.getLogger(__name__)

_TAG_RE = re.compile(r"mail2tg:(\d+)")


# ---------------------------------------------------------------------------
# pure helpers (unit-testable without aiogram runtime)
# ---------------------------------------------------------------------------

def extract_tag(text: str | None) -> int | None:
    """First `mail2tg:<id>` marker in a string, or None."""
    if not text:
        return None
    m = _TAG_RE.search(text)
    return int(m.group(1)) if m else None


def pick_record_id(
    *,
    quoted_text: str | None,
    quoted_is_own_bot: bool,
) -> int | None:
    """Decide which email a reply targets — from the QUOTED message only.

    The user's own typed text is deliberately NOT consulted: this is what
    makes manually-pasted `mail2tg:<N>` harmless.
    """
    if quoted_text is None or not quoted_is_own_bot:
        return None
    return extract_tag(quoted_text)


def clean_body(text: str | None) -> str:
    """Reply text with any pasted marker stripped (defense in depth)."""
    if not text:
        return ""
    return _TAG_RE.sub("", text).strip()


# ---------------------------------------------------------------------------
# aiogram-facing
# ---------------------------------------------------------------------------

def _quoted(message: Message) -> tuple[str | None, bool]:
    """(text/caption of the quoted message, whether it's ours)."""
    rtm = message.reply_to_message
    if rtm is None:
        return None, False
    text = rtm.text or rtm.caption or None
    is_own = _is_own_bot_message(message, rtm)
    return text, is_own


def _is_own_bot_message(message: Message, rtm: Message) -> bool:
    """True if the quoted message was sent by THIS bot (not the user/other)."""
    try:
        from app.bot import runtime

        bot = runtime.app.bot if runtime.app else None
        me = getattr(bot, "id", None)
    except Exception:  # noqa: BLE001 — test/offline context
        me = None

    candidates = [
        getattr(rtm, "from_user", None),
        getattr(rtm, "sender_chat", None),
    ]
    ids = [c.id for c in candidates if c is not None]
    if me is not None:
        return me in ids
    # no bot id available: at minimum require that it came from a bot, not us
    for c in candidates:
        if c is not None:
            if c.id == getattr(message.from_user, "id", None):
                return False
            if getattr(c, "is_bot", False):
                return True
    return False


def _looks_like_mail_message(message: Message) -> bool:
    rtm = message.reply_to_message
    if rtm is None:
        return False
    t = rtm.text or rtm.caption or ""
    return "📩" in t or "от: " in t[:200]


async def _show_recent(message: Message) -> None:
    await message.answer(
        "Это письмо доставлено раньше, чем в боте появилась внутренняя метка — "
        "на него нельзя ответить reply-свайпом.\n"
        "Отвечай на свежие письма (после обновления бота) — или открой его "
        "«Исходник» и ответь из своего почтового клиента."
    )


async def on_email_reply(message: Message, state: FSMContext) -> None:
    """Reply-to-a-bot-mail-message → SMTP reply to the original sender."""
    from app.delivery.records import get_record
    from app.outbox.reply import send_reply_safe

    quoted_text, quoted_own = _quoted(message)
    rec_id = pick_record_id(quoted_text=quoted_text, quoted_is_own_bot=quoted_own)

    if rec_id is None:
        if _looks_like_mail_message(message):
            await message.answer(
                "Это письмо без живой метки (старое, доставлено до кнопки/метки).\n"
                "Подсвечу из списка:",
            )
            await _show_recent(message)
        return  # not a mail quote → the generic fallback router handles it

    tg = message.from_user.id
    rec = await get_record(rec_id, tg)
    if rec is None:
        await message.answer(
            "Это письмо уже очищено (записи не осталось) — возьми свежее письмо."
        )
        return

    body = clean_body(message.text or message.caption or "")

    if body:
        real_mid = (rec.message_id or "").strip()
        if real_mid in ("", "no-id"):
            real_mid = None
        ok, text = await send_reply_safe(
            tg_id=tg,
            mailbox_id=rec.mailbox_id,
            to_addr=_addr_of(rec.from_addr),
            body=body,
            reference_id=real_mid or "",
            in_reply_to=real_mid,
            subject=rec.subject or "",
        )
        await message.answer(("✅ " if ok else "❌ ") + text)
        return

    # empty reply → nothing to send; point back at a tagged mail
    await message.answer(
        "Пустой ответ. Напиши текст ответа прямо здесь (reply на это письмо) — "
        "и он уйдёт на почту. Или отмени просто, ничего не отправится."
    )


def _addr_of(header: str) -> str:
    from email.utils import getaddresses

    parts = getaddresses([header])
    return parts[0][1].strip() if parts and parts[0][1] else ""


def build_inline_reply_router() -> Router:
    r = Router(name="mail2tg-inline-reply")
    # wizards are registered in earlier routers, so
    # we only act at a clean state — otherwise wizard input would be swallowed.
    r.message(StateFilter(None))(on_email_reply)
    return r
