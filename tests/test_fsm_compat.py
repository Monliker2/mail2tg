"""Regression: FSM wizards must use aiogram-3 state.set_state(...).

Catch the aiogram-2 idiom `await SomeGroup.field.set()` — it blows up at
runtime with `AttributeError: 'State' object has no attribute 'set'` and the
falling-through update hits the fallback router ("Не понял.").

Seen live in the test deployment 2026-10-20: `/mailbox add <host>` started
the wizard, then the user's host reply was swallowed into the fallback.
"""
from __future__ import annotations

import inspect
import re
from pathlib import Path

BOT_PKG = Path(__file__).resolve().parent.parent / "app" / "bot"

AI2_IDIOM = re.compile(r"await\s+\w+\.\w+\.set\(\)")


def test_no_aiogram2_state_set_calls_in_bot_pkg() -> None:
    bad = []
    for path in BOT_PKG.glob("*.py"):
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if AI2_IDIOM.search(line):
                bad.append(f"{path.name}:{i}: {line.strip()}")
    assert not bad, "aiogram-2 FSM idiom found (use `await state.set_state(Group.field)`):\n" + "\n".join(bad)


def test_wizard_steps_advance_state() -> None:
    """Every wizard entry/step function that should advance must call set_state."""
    import app.bot.handlers as h
    import app.bot.handlers_extras as e

    steps = [
        h.wizard_start, h.wiz_host, h.wiz_port, h.wiz_ssl, h.wiz_login,
        e.cmd_mailbox_smtp, e.wiz_smtp_host, e.wiz_smtp_port,
        e.wiz_smtp_tls, e.wiz_smtp_login,
        e._reply_start,  # sets ReplyText.text
    ]
    for fn in steps:
        src = inspect.getsource(fn)
        assert "set_state(" in src, f"{fn.__name__} must advance FSM via state.set_state(...)"


def test_fsm_roundtrip_with_real_storage() -> None:
    import asyncio

    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.memory import MemoryStorage

    from app.bot.state import AddMailbox, AddSmtp, ReplyText

    async def run() -> None:
        ctx = FSMContext(storage=MemoryStorage(), key=("chat", 1, "user", 1))
        await ctx.set_state(AddMailbox.host)
        assert await ctx.get_state() == "AddMailbox:host"
        await ctx.update_data(host="imap.ex.ru", port=993)
        data = await ctx.get_data()
        assert (data["host"], data["port"]) == ("imap.ex.ru", 993)
        await ctx.set_state(AddSmtp.tls)
        assert await ctx.get_state() == "AddSmtp:tls"
        await ctx.set_state(ReplyText.text)
        assert await ctx.get_state() == "ReplyText:text"
        await ctx.clear()
        assert await ctx.get_state() is None

    asyncio.run(run())
