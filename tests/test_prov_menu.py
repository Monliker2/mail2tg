"""Provider-preset menu (prov:* callbacks) — wiring + gating regression tests.

NOTE: the SQLAlchemy engine is session-scoped and shared by every test in the
suite (see tests/conftest.py), so this test must not assume a fresh DB or a
fresh tg_id: it claims a unique user id (TG) and an explicit per-user limit
so the gate is deterministic regardless of which tests ran before it.
"""
from __future__ import annotations

import asyncio
import os

from cryptography.fernet import Fernet

TG = 98341  # unique to this test; no other test uses it


def _fake_query(data: str, tg_id: int = TG, message_reply: bool = True) -> object:
    async def answer(*a, **k):
        return None

    async def safe_msg_answer(msg: object, text: str, **kw: object) -> None:
        return None

    class FakeFrom:
        id = tg_id

    class FakeMessageRef:
        def __init__(self) -> None:
            self._logged: list[str] = []

        async def answer(self, text: str = "", **kw: object) -> None:
            self._logged.append(text)

    class FakeQuery:
        def __init__(self) -> None:
            self.data = data
            self.answer = answer
            self.from_user = FakeFrom()
            self.message = FakeMessageRef() if message_reply else None

    q = FakeQuery()
    q.safe_msg_answer = safe_msg_answer
    return q


def test_prov_menu_prefills_and_cancels(tmp_path) -> None:
    os.environ.update(
        {
            "DB_PATH": str(tmp_path / "t.sqlite3"),
            "BOT_TOKEN": "123:test",
            "ADMIN_USER": "admin",
            "ADMIN_PASSWORD": "secret",
            "ADMIN_COOKIE_SECRET": "x" * 64,
            "ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "PER_USER_MAX_MAILBOXES": "2",
            # the DB is shared by the whole test session — other tests create
            # mailboxes, so lift the GLOBAL gate for this user (user-level limit
            # is still enforced via per_user_max_mailboxes above).
            "GLOBAL_MAX_MAILBOXES": "1000",
        }
    )
    from app.config import get_settings

    get_settings.cache_clear()

    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage

    import app.bot.handlers as h
    from app.db.database import get_session_factory, init_db
    from app.db.models import User
    from app.db.seed import seed_defaults

    async def run() -> None:
        await init_db()
        await seed_defaults()
        # The gate treats the admin-panel DB setting as the authority over the
        # static env default; lift the global cap in the DB so this user can
        # add a mailbox regardless of delivery mailboxes other tests created.
        from sqlalchemy import select as _sel

        from app.db.models import Setting

        async with get_session_factory()() as s:
            row = (await s.execute(_sel(Setting).where(Setting.key == "global_max_mailboxes"))).scalar_one_or_none()
            if row is None:
                s.add(Setting(key="global_max_mailboxes", value="1000"))
            else:
                row.value = "1000"
            await s.commit()
        async with get_session_factory()() as s:
            u = User(tg_id=TG, status="active", per_user_max_mailboxes=2)
            s.add(u)
            await s.commit()

        ctx = FSMContext(storage=MemoryStorage(), key=("chat", 1, "user", TG))
        from app.bot.state import AddMailbox

        # wizard_start puts the FSM in the provider state before the menu is shown
        await ctx.set_state(AddMailbox.provider)

        # --- first tap: instructions shown, wizard not advanced yet ---
        await h.cb_prov(_fake_query("prov:gmail"), ctx)
        st = await ctx.get_state()
        assert st == AddMailbox.provider, f"first tap keeps provider state, got {st}"

        # --- confirm (prov:go:<key>): prefills host/port, advances to login ---
        await h.cb_prov(_fake_query("prov:go:gmail"), ctx)
        st = await ctx.get_state()
        assert st == AddMailbox.login, f"expected AddMailbox.login, got {st}"
        data = await ctx.get_data()
        assert data.get("host") == "imap.gmail.com", f"prefill: {data}"
        assert data.get("port") == 993

        # manual preset (no public IMAP): prefills host=None → host step
        ctx3 = FSMContext(storage=MemoryStorage(), key=("chat", 1, "user", TG))
        await ctx3.set_state(AddMailbox.provider)
        await h.cb_prov(_fake_query("prov:go:other"), ctx3)
        st3 = await ctx3.get_state()
        assert st3 == AddMailbox.host, f"manual go expected host, got {st3}"

        # cancel
        ctx2 = FSMContext(storage=MemoryStorage(), key=("chat", 1, "user", TG))
        await ctx2.set_state(AddMailbox.provider)
        await h.cb_prov(_fake_query("prov:cancel"), ctx2)
        assert await ctx2.get_state() is None, "cancel must clear state"

    asyncio.run(run())
