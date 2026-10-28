"""Reconfigure-IMAP wizard (EditImap) — three scenarios:
  1) happy path: credentials updated, UID watermark preserved
  2) failed live connect: nothing changes, state cleared
  3) too-short password: state cleared, nothing written

All three run against the shared session DB (conftest env) using distinct
mailbox ids so they don't collide with other tests' rows.
"""
from __future__ import annotations

import asyncio

from sqlalchemy import select


class FakeChat:
    type = "private"
    id = 1


class FakeUser:
    id = 777


def make_message(text: str) -> object:
    class FakeMessage:
        def __init__(self) -> None:
            self.text = text
            self.chat = FakeChat()
            self.from_user = FakeUser()
            self.logged: list[str] = []

        async def answer(self, *a: object, **k: object) -> None:
            self.logged.append(str(a[0]) if a else "")

    return FakeMessage()


def test_imap_reconfig() -> None:
    import app.bot.handlers_extras as _x

    _x.test_connection = lambda *a, **k: None  # default: connect succeeds

    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage

    from app.bot.state import EditImap
    from app.crypto import decrypt_secret, encrypt_secret
    from app.db.database import get_session_factory
    from app.db.models import Mailbox, User
    from app.imap.manager import ImapAuthError

    TG = 777

    async def _seed(mb_id: int) -> None:
        async with get_session_factory()() as s:
            if (await s.execute(select(User).where(User.tg_id == TG))).scalar_one_or_none() is None:
                s.add(User(tg_id=TG, status="active"))
            row = Mailbox(
                id=mb_id,
                user_id=TG,
                name=f"m{mb_id}",
                host="old.example.net",
                port=993,
                use_ssl=True,
                folder="INBOX",
                imap_user="old@example.test",
                pass_encrypted=encrypt_secret("old-pass"),
                status="active",
                last_seen_uid=1234,
            )
            s.add(row)
            await s.commit()

    async def _mb(mb_id: int) -> Mailbox:
        async with get_session_factory()() as s:
            mb = await s.get(Mailbox, mb_id)
            assert mb is not None
            return mb

    async def _ctx(mb_id: int) -> FSMContext:
        ctx = FSMContext(storage=MemoryStorage(), key=("chat", 1, "user", TG))
        await ctx.update_data(
            host="new.example.org",
            port=143,
            use_ssl=False,
            imap_user="new@example.test",
            mailbox_id=mb_id,
        )
        await ctx.set_state(EditImap.password)
        return ctx

    async def run() -> None:
        # --- scenario 1: happy path -----------------------------------------
        await _seed(901)
        ctx = await _ctx(901)
        await _x.wiz_imap_password(make_message("fresh-pass-123"), ctx)  # type: ignore[arg-type]

        mb = await _mb(901)
        assert mb.host == "new.example.org"
        assert mb.port == 143
        assert mb.use_ssl is False
        assert mb.imap_user == "new@example.test"
        assert decrypt_secret(mb.pass_encrypted) == "fresh-pass-123"
        assert mb.last_seen_uid == 1234, "watermark must be preserved"
        assert await ctx.get_state() is None, "state cleared after finish"
        # active mailbox → worker restart path runs (runtime.app is None in
        # tests, so no real worker touched — guarded by `if runtime.app is not None`).

        # --- scenario 2: failed live connect → nothing changes ----------------
        _x.test_connection = (  # type: ignore[assignment]
            lambda *a, **k: (_ for _ in ()).throw(ImapAuthError("bad creds"))
        )
        await _seed(902)
        ctx = await _ctx(902)
        msg = make_message("wrong-pass-123")
        await _x.wiz_imap_password(msg, ctx)  # type: ignore[arg-type]

        assert any("не удалось" in t for t in msg.logged)  # type: ignore[attr-defined]
        mb = await _mb(902)
        assert mb.host == "old.example.net", "credentials must NOT change"
        assert mb.imap_user == "old@example.test"
        assert await ctx.get_state() is None, "state must be cleared on rejection"

        # --- scenario 3: too-short password → cancel, nothing written ---------
        _x.test_connection = lambda *a, **k: None
        await _seed(903)
        ctx = await _ctx(903)
        await _x.wiz_imap_password(make_message("ab"), ctx)  # type: ignore[arg-type]

        assert await ctx.get_state() is None
        mb = await _mb(903)
        assert mb.host == "old.example.net", "old credentials kept"
        assert decrypt_secret(mb.pass_encrypted) == "old-pass"

    asyncio.run(run())
