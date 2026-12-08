"""rt:addchat one-tap: current chat becomes a route destination for the mailbox."""
from __future__ import annotations

import asyncio

from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, User
from sqlalchemy import select

CHAT = 601721138


class FakeBot(Bot):
    def __init__(self, *a: object, **k: object) -> None:
        super().__init__(token="123:fake")
        self.calls: list[str] = []

    async def __call__(self, method: object, *a: object) -> object:
        self.calls.append(type(method).__name__)
        return None


def make_callback(bot: FakeBot, mid: int, presser: int, thread_id: int | None = None) -> CallbackQuery:
    chat = Chat(id=CHAT, type="private", title="Home")
    msg = Message(message_id=1, text="", date=0, chat=chat, message_thread_id=thread_id, is_topic_message=thread_id is not None)
    cb = CallbackQuery(
        id="1",
        from_user=User(id=presser, is_bot=False, first_name="T"),
        chat_instance="1",
        data=f"rt:addchat:{mid}",
        message=msg,
    )
    cb._bot = bot  # type: ignore[misc]  # bind FakeBot so .answer()/.send() resolve to it
    msg._bot = bot  # type: ignore[misc]
    return cb


def test_rt_addchat() -> None:
    from app.bot.menu import cb_rt_addchat
    from app.bot.ui import routes_kb
    from app.crypto import encrypt_secret
    from app.db.database import get_session_factory
    from app.db.models import Mailbox, Route, User

    TG = 811
    MB = 911

    async def _seed() -> None:
        async with get_session_factory()() as s:
            if (await s.execute(select(User).where(User.tg_id == TG))).scalar_one_or_none() is None:
                s.add(User(tg_id=TG, status="active"))
            s.add(Mailbox(
                id=MB, user_id=TG, name="routeadd",
                host="h", port=993, use_ssl=True, folder="INBOX",
                imap_user="u@x", pass_encrypted=encrypt_secret("p"),
                status="active",
            ))
            await s.commit()

    async def run() -> None:
        await _seed()

        bot = FakeBot()
        cb = make_callback(bot, MB, TG)
        await cb_rt_addchat(cb)

        # ack (AnswerCallbackQuery) + confirmation reply (SendMessage) issued
        assert "AnswerCallbackQuery" in bot.calls
        assert "SendMessage" in bot.calls
        # route created for the CURRENT chat (from the callback message)
        async with get_session_factory()() as s:
            row = (await s.execute(
                select(Route).where(Route.mailbox_id == MB, Route.chat_id == CHAT)
            )).scalar_one()
            assert row.label == "Home"

        # idempotent: second press → no duplicate
        await cb_rt_addchat(make_callback(bot, MB, TG))
        async with get_session_factory()() as s:
            n = len((await s.execute(
                select(Route.id).where(Route.mailbox_id == MB, Route.chat_id == CHAT)
            )).all())
        assert n == 1

        # Reconnect an existing group route from a topic: update, don't duplicate.
        topic_cb = make_callback(bot, MB, TG, thread_id=42)
        await cb_rt_addchat(topic_cb)
        async with get_session_factory()() as s:
            updated = (await s.execute(
                select(Route).where(Route.mailbox_id == MB, Route.chat_id == CHAT)
            )).scalar_one()
            assert updated.message_thread_id == 42
        await cb_rt_addchat(topic_cb)

        # foreign mailbox is rejected (no new ack-less path, no route row)
        async with get_session_factory()() as s:
            if (await s.execute(select(User).where(User.tg_id == 999))).scalar_one_or_none() is None:
                s.add(User(tg_id=999, status="active"))
            s.add(Mailbox(
                id=912, user_id=999, name="foreign",
                host="h", port=993, use_ssl=True, folder="INBOX",
                imap_user="u@x", pass_encrypted=encrypt_secret("p"),
                status="active",
            ))
            await s.commit()
        await cb_rt_addchat(make_callback(bot, 912, TG))
        async with get_session_factory()() as s:
            assert (await s.execute(
                select(Route.id).where(Route.mailbox_id == 912, Route.chat_id == CHAT)
            )).scalar_one_or_none() is None

        # keyboard: «＋ Этот чат» offered for OTHER chat, absent for the same one
        route_row = {"route_id": row.id, "mailbox_id": MB, "mailbox_name": "routeadd",
                     "status": "active", "chat_id": CHAT, "route_label": "Home"}
        kb_same = routes_kb([route_row], chat_id=CHAT)
        assert all(
            b.callback_data.startswith("rt:delask:")
            for r in kb_same.inline_keyboard for b in r
        )
        kb_other = routes_kb([route_row], chat_id=CHAT + 1)
        assert any(
            b.callback_data == f"rt:addchat:{MB}"
            for r in kb_other.inline_keyboard for b in r
        )
        kb_none = routes_kb([route_row])
        assert all(
            b.callback_data.startswith("rt:delask:")
            for r in kb_none.inline_keyboard for b in r
        )

    asyncio.run(run())
