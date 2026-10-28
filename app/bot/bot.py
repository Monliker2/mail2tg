"""Bot-level setup: access middleware + base router (/start, /fallback).

The command router (mailbox, route, admin, …) lives in `app.bot.handlers`
and is included by `app.main`. This module owns cross-cutting concerns:
making sure the calling user is upserted and not banned on every update.
"""
from __future__ import annotations

import logging

from aiogram import Router
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.filters import CommandStart
from aiogram.types import Message, TelegramObject

from app.config import get_settings
from app.db.database import get_session_factory
from app.db.models import User

log = logging.getLogger(__name__)


async def _upsert_user(tg_id: int) -> User | None:
    from sqlalchemy import select

    factory = get_session_factory()
    async with factory() as session:
        user = (
            await session.execute(select(User).where(User.tg_id == tg_id))
        ).scalar_one_or_none()
        if user is None:
            s = get_settings()
            user = User(tg_id=tg_id, is_admin=tg_id in s.admin_tg_id_set)
            session.add(user)
            await session.commit()
            await session.refresh(user)
        return user


async def ensure_user(tg_id: int) -> User | None:
    """Public helper (used by admin + tests) to make sure the row exists."""
    return await _upsert_user(tg_id)


def make_access_middleware():
    """Outer middleware: upsert the user, drop banned users from the chain."""

    class _Access(BaseMiddleware):
        async def __call__(self, handler, event: TelegramObject, data: dict):
            user = getattr(event, "from_user", None)
            if user is None or not getattr(user, "id", None):
                return await handler(event, data)
            row = await _upsert_user(user.id)
            if row is not None and row.status != "active":
                if isinstance(event, Message):
                    await event.answer("⛔ Аккаунт заблокирован администратором.")
                return None
            return await handler(event, data)

    return _Access()


def build_start_router() -> Router:
    r = Router(name="base")

    @r.message(CommandStart())
    async def cmd_start(message: Message) -> None:
        from app.bot.ui import reply_menu_kb

        s = get_settings()
        is_admin = str(message.from_user.id) in s.admin_tg_id_set
        text = (
            "📧 **mail2tg** — пересылка входящих IMAP-писем в Telegram.\n\n"
            "Подключи ящик — и новые письма приходят прямо в чат.\n"
            "Вложения до 50 МБ приходят файлом, письмо больше — уведомление.\n\n"
            "✉️ **Ответ на письмо:** свайпни моё письмо влево (reply) — напиши текст, "
            "и я отправлю его на почту с твоего ящика (нужен SMTP — см. «Как пользоваться»).\n\n"
            "Всё управление — кнопками внизу (меню закреплено)."
        )
        if is_admin:
            text += "\n\n🔧 У тебя права администратора."
        await message.answer(text, parse_mode="Markdown", reply_markup=reply_menu_kb())

    return r


def build_fallback_router() -> Router:
    """Catch-all: include LAST so specific commands win first."""
    r = Router(name="fallback")

    @r.message()
    async def fallback(message: Message) -> None:
        from app.bot.ui import reply_menu_kb

        if message.from_user is None:
            return
        await message.answer(
            "Действуй кнопками меню внизу — нажми любую строку, она сработает как команда. "
            "/start — перечитать приветствие.",
            reply_markup=reply_menu_kb(),
        )

    return r
