"""Integration test: the bot's normal menu, driven through the real Dispatcher.

Bot.send_message / send_document / answer_callback_query are stubbed — the
test captures what WOULD be sent (SENT) instead of touching the network.
"""
import asyncio
import base64
import os
import sys
import tempfile
from pathlib import Path

tmp = Path(tempfile.mkdtemp(prefix="m2tgmenu-"))
os.environ.update({
    "BOT_TOKEN": "123:test",
    "DB_PATH": str(tmp / "t.sqlite3"),
    "ENCRYPTION_KEY": base64.urlsafe_b64encode(b"m2tg-test-fernet-key-000").decode(),
})

from app.config import get_settings  # noqa: E402

get_settings.cache_clear()
import app.crypto  # noqa: E402

app.crypto._fernet = None
import app.imap._syncdb as _syncdb  # noqa: E402

_syncdb._engine = None
_syncdb._SFactory = None

import sqlalchemy  # noqa: E402
from aiogram import Bot, Dispatcher  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402
from aiogram.types import CallbackQuery, Chat, Message, Update, User  # noqa: E402

from app.bot.bot import build_fallback_router, build_start_router, make_access_middleware  # noqa: E402
from app.bot.handlers import build_router  # noqa: E402
from app.bot.handlers_extras import build_extra_router  # noqa: E402
from app.bot.inline_reply import build_inline_reply_router  # noqa: E402
from app.bot.menu import build_menu_router  # noqa: E402
from app.crypto import encrypt_secret  # noqa: E402
from app.db.database import get_session_factory, init_db  # noqa: E402
from app.db.models import Mailbox, User as UserRow  # noqa: E402
from app.db.seed import seed_defaults  # noqa: E402
from sqlalchemy import select  # noqa: E402

TG = 7007
SENT: list[tuple[object, object]] = []  # (text, reply_markup)


class FakeSession:
    """Captures outgoing BotMethod calls instead of hitting the network."""

    async def __call__(self, bot, method, **kw):
        name = type(method).__name__
        if name == "SendMessage":
            SENT.append((method.text, method.reply_markup))
            return Message(message_id=len(SENT), date=1700000000,
                           chat=Chat(id=method.chat_id, type="private"), text=method.text)
        if name == "SendDocument":
            SENT.append(("<doc>", None))
            return Message(message_id=len(SENT), date=1700000000,
                           chat=Chat(id=method.chat_id, type="private"))
        if name == "AnswerCallbackQuery":
            return True
        return True

    async def close(self):
        return None


async def fake_cq_answer(self, *a, **kw):
    return None


CallbackQuery.answer = fake_cq_answer  # type: ignore


def make_msg(tg: int, text: str = "") -> Message:
    return Message(
        message_id=999999, date=1700000000,
        chat=Chat(id=tg, type="private"),
        from_user=User(id=tg, is_bot=False, first_name="Tester"),
        text=text or None,
    )


def make_q(tg: int, data: str) -> CallbackQuery:
    return CallbackQuery(id="q1",
                         from_user=User(id=tg, is_bot=False, first_name="Tester"),
                         chat_instance="ci", data=data, message=make_msg(tg, "[cb]"))


def make_dp():
    dp = Dispatcher(name="t", storage=MemoryStorage())
    dp.message.outer_middleware(make_access_middleware())
    dp.include_router(build_start_router())
    dp.include_router(build_router())
    dp.include_router(build_menu_router())
    dp.include_router(build_extra_router())
    dp.include_router(build_inline_reply_router())
    dp.include_router(build_fallback_router())
    return dp


def btns_of(kb):
    if kb is None:
        return []
    if hasattr(kb, "keyboard"):
        return [b.text for row in kb.keyboard for b in row]
    return [b.callback_data for row in kb.inline_keyboard for b in row]


async def seed():
    await init_db()
    await seed_defaults()
    async with get_session_factory()() as s:
        s.add(UserRow(tg_id=TG, status="active"))
        s.add(Mailbox(user_id=TG, name="box1", host="m1.x", port=993, use_ssl=True,
                      folder="INBOX", imap_user="u1@x", pass_encrypted=encrypt_secret("x"),
                      status="active", last_seen_uid=10))
        s.add(Mailbox(user_id=TG, name="box2", host="m2.x", port=993, use_ssl=True,
                      folder="INBOX", imap_user="u2@x", pass_encrypted=encrypt_secret("x"),
                      status="stopped", last_seen_uid=20))
        await s.commit()
    async with get_session_factory()() as s:
        mbs = (await s.execute(select(Mailbox))).scalars().all()
    return sorted(int(m.id) for m in mbs)


async def driver():
    ids = await seed()
    aid, sid = ids
    bot = Bot(token="123:test")
    bot.session = FakeSession()  # type: ignore[assignment]
    dp = make_dp()
    results = []
    u = 900

    async def feed(builder):
        nonlocal u
        u += 1
        upd = builder(u)
        before = len(SENT)
        await dp.feed_update(bot, upd)
        return SENT[before:]

    async def text(tg, t):
        return await feed(lambda u: Update(update_id=u, message=make_msg(tg, t)))

    async def click(tg, data):
        return await feed(lambda u: Update(update_id=u, callback_query=make_q(tg, data)))

    # 1) /start → persistent reply-keyboard
    out = await text(TG, "/start")
    kb = out[-1][1]
    ok = type(kb).__name__ == "ReplyKeyboardMarkup" and any("Мои ящики" in t for t in btns_of(kb))
    results.append(("start-menu", ok, btns_of(kb)))

    # 2) tap «📦 Мои ящики»
    out = await text(TG, "📦 Мои ящики")
    t, kb = out[-1]
    b = btns_of(kb)
    ok = all(f"mb:open:{i}" in b for i in ids) and "box1" in t
    results.append(("list-screen", ok, (b, t[:80])))

    # 3) other menu rows resolve too
    out = await text(TG, "Как пользоваться")
    ok = "Как пользоваться" in out[0][0]
    results.append(("alias-help", ok, out[0][0][:60]))

    out = await text(TG, "👤 Мой лимит")
    ok = "ящики:" in out[-1][0]
    results.append(("menu-me", ok, out[-1][0][:80]))

    # 4) open card
    out = await click(TG, f"mb:open:{aid}")
    b = btns_of(out[-1][1])
    ok = f"mb:stop:{aid}" in b and f"mb:delask:{aid}" in b and f"mb:smtp:{aid}" in b and "mb:back" in b
    results.append(("card-actions", ok, b))

    # 5) stop
    out = await click(TG, f"mb:stop:{aid}")
    async with get_session_factory()() as s:
        st = (await s.get(Mailbox, aid)).status
    b = btns_of(out[-1][1])
    ok = st == "stopped" and f"mb:start:{aid}" in b and "⏸" not in "".join(x for x in b)
    results.append(("stop", ok, (st, b)))

    # 6) start again
    out = await click(TG, f"mb:start:{aid}")
    async with get_session_factory()() as s:
        st = (await s.get(Mailbox, aid)).status
    results.append(("start->active", st == "active", st))

    # 7) back → list
    out = await click(TG, "mb:back")
    results.append(("back->list", "box1" in out[-1][0], out[-1][0][:60]))

    # 8) foreign user → denied, box survives
    await click(9999, f"mb:delgo:{aid}")
    async with get_session_factory()() as s:
        still = await s.get(Mailbox, aid)
    results.append(("foreign-denied", still is not None, (still and still.status)))

    # 9) delete confirm flow on box2
    out = await click(TG, f"mb:delask:{sid}")
    ok = "Удалить" in out[-1][0] and f"mb:delgo:{sid}" in btns_of(out[-1][1]) and f"mb:open:{sid}" in btns_of(out[-1][1])
    results.append(("delask", ok, out[-1][1] and btns_of(out[-1][1])))
    out = await click(TG, f"mb:delgo:{sid}")
    async with get_session_factory()() as s:
        gone = await s.get(Mailbox, sid)
        left = (await s.execute(select(Mailbox))).scalars().all()
    results.append(("delgo", gone is None and len(left) == 1, len(left)))

    # 10) menu text does NOT hijack a running wizard
    # (свежий пользователь — у TG лимит 1/ящик уже исчерпан, там визард честно не стартует)
    async with get_session_factory()() as s:
        s.add(UserRow(tg_id=8008, status="active"))
        await s.commit()
    dp2 = make_dp()

    async def feed2(builder):
        nonlocal u
        u += 1
        before = len(SENT)
        await dp2.feed_update(bot, builder(u))
        return SENT[before:]

    out = await feed2(lambda u: Update(update_id=u, message=make_msg(8008, "/mailbox add")))
    provider_menu_shown = any(x and x.startswith("prov:") for x in btns_of(out[-1][1]))
    out = await feed2(lambda u: Update(update_id=u, message=make_msg(8008, "📦 Мои ящики")))
    hijacked = any("box1" in (t or "") for t, _ in out)
    results.append(("wizard-no-hijack", bool(provider_menu_shown) and not hijacked,
                    (out[-1][0][:100] if out else "NO OUTPUT", provider_menu_shown)))

    await bot.session.close()
    fails = 0
    print()
    for name, ok, detail in results:
        mark = "PASS" if ok else "FAIL"
        line = f"{mark} {name}"
        if not ok:
            line += f"  :: {str(detail)[:280]}"
            fails += 1
        print(line)
    print(f"\n{len(results) - fails}/{len(results)} passed")
    return fails


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(driver()) else 0)
