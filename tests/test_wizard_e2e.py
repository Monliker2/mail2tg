"""End-to-end: /mailbox add wizard — password step.

Covers the post-FSM chain: duplicate check (func.lower), approval gate,
Fernet encryption, Route creation. Catches runtime AttributeErrors that
unit tests miss (deploy 2026-10-20: `Mailbox.host.lower()` crashed live).
"""
from __future__ import annotations

import asyncio
import os

from cryptography.fernet import Fernet
from sqlalchemy import select

from app.bot.state import AddMailbox
from app.imap import manager as imap_mgr


def _fake_message(text: str, tg_id: int) -> object:
    class FakeChat:
        type = "private"
        id = 1

    class FakeUser:
        id = tg_id

    class FakeMessage:
        def __init__(self) -> None:
            self.text = text
            self.chat = FakeChat()
            self.from_user = FakeUser()
            self.logged = []

        async def answer(self, *a: object, **k: object) -> None:
            self.logged.append(str(a[0]) if a else "")

    return FakeMessage()


def test_wizard_password_persists_mailbox(tmp_path) -> None:
    os.environ.update(
        {
            "DB_PATH": str(tmp_path / "t.sqlite3"),
            "BOT_TOKEN": "123:test",
            "ADMIN_USER": "admin",
            "ADMIN_PASSWORD": "secret",
            "ADMIN_COOKIE_SECRET": "x" * 64,
            "ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "PUBLIC_BASE_URL": "https://example.test",
        }
    )
    from app.config import get_settings

    get_settings.cache_clear()

    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage

    import app.bot.handlers as _h
    from app.db.database import get_session_factory, init_db
    from app.db.models import Mailbox, Route, User
    from app.db.seed import seed_defaults

    # handlers.py does `from app.imap.manager import test_connection` — patch
    # the NAME INSIDE handlers to keep the stub in effect.
    imap_mgr.test_connection = lambda host, port, use_ssl, user, pw: None
    imap_mgr.highest_uid_for = (
        lambda host, port, use_ssl, user, pw, folder="INBOX", timeout=None: 42
    )
    _h.test_connection = imap_mgr.test_connection
    _h.highest_uid_for = imap_mgr.highest_uid_for

    async def run() -> None:
        await init_db()
        await seed_defaults()
        async with get_session_factory()() as s:
            if (await s.execute(select(User).where(User.tg_id == 555))).scalar_one_or_none() is None:
                s.add(User(tg_id=555, status="active"))
                await s.commit()

        # --- 1) full happy path ---
        ctx = FSMContext(storage=MemoryStorage(), key=("chat", 1, "user", 555))
        await ctx.update_data(host="mail.Ex.RU", port=993, use_ssl=True, imap_user="user@example.test")
        await ctx.set_state(AddMailbox.password)
        await _h.wiz_password(_fake_message("super-secret-pw", 555), ctx)  # type: ignore[arg-type]

        async with get_session_factory()() as s:
            mbs = (await s.execute(select(Mailbox).where(Mailbox.user_id == 555))).scalars().all()
            assert len(mbs) == 1, "mailbox must persist"
            mb = mbs[0]
            assert mb.host.lower() == "mail.ex.ru"
            assert mb.status in ("pending", "active")
            from app.crypto import decrypt_secret

            assert decrypt_secret(mb.pass_encrypted) == "super-secret-pw"
            routes = (await s.execute(select(Route).where(Route.mailbox_id == mb.id))).scalars().all()
            assert len(routes) == 1 and routes[0].chat_id == 1

        # --- 2) duplicate: same host+user, other case — must be rejected ---
        ctx2 = FSMContext(storage=MemoryStorage(), key=("chat", 1, "user", 555))
        await ctx2.update_data(host="MAIL.EX.RU", port=993, use_ssl=True, imap_user="USER@Example.TEST")
        await ctx2.set_state(AddMailbox.password)
        async with get_session_factory()() as s2:
            before_n = len((await s2.execute(select(Mailbox.id).where(Mailbox.user_id == 555))).scalars().all())
        await _h.wiz_password(_fake_message("another-pw", 555), ctx2)  # type: ignore[arg-type]
        async with get_session_factory()() as s3:
            after_n = len((await s3.execute(select(Mailbox.id).where(Mailbox.user_id == 555))).scalars().all())
        assert after_n == before_n, "duplicate mailbox must be rejected"

        # --- 3) too-short password → state cleared, no mailbox ---
        ctx3 = FSMContext(storage=MemoryStorage(), key=("chat", 1, "user", 555))
        await ctx3.update_data(host="h", port=993, use_ssl=True, imap_user="u@x")
        await ctx3.set_state(AddMailbox.password)
        await _h.wiz_password(_fake_message("ab", 555), ctx3)  # type: ignore[arg-type]
        assert await ctx3.get_state() is None, "state must be cleared on rejection"

    asyncio.run(run())
