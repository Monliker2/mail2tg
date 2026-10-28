"""Regression: the mailbox card must resolve ownership from the PRESSED user
(``query.from_user.id``), NOT from the author of the message that carries the
inline keyboard.

For inline keyboards the message author is the BOT itself, so the old code
(``tg = message.from_user.id``) always compared the bot's id with mailbox
``user_id`` and answered "Ящик не найден (или это не твой)" for every real
user — even for their own mailbox.

Test drives the real ``menu.cb_mb_open`` callback with a fake
``CallbackQuery`` (``query.from_user`` = the human presser,
``query.message.from_user`` = the bot) and checks what the card says.
"""
from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

from sqlalchemy import delete

from app.bot import menu
from app.db.database import get_session_factory
from app.db.models import Mailbox, User

USER = 601721138  # the human who presses the button
BOT = 999999999  # the bot that "wrote" the inline-keyboard message


def _query(data: str, *, presser: int) -> SimpleNamespace:
    """Fake CallbackQuery: the AUTHOR of the inline message is the bot."""
    message = SimpleNamespace(from_user=SimpleNamespace(id=BOT))
    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=presser, is_bot=False),
        message=message,
    )


async def _setup_mb(mid: int, owner: int) -> None:
    async with get_session_factory()() as s:
        await s.execute(delete(Mailbox))
        if (await s.get(User, owner)) is None:
            s.add(User(tg_id=owner, status="active"))
        s.add(
            Mailbox(
                id=mid,
                user_id=owner,
                name="svetloe",
                host="imap.yandex.ru",
                port=993,
                use_ssl=True,
                folder="INBOX",
                imap_user="svetloe@yandex.ru",
                pass_encrypted="x",
                status="active",
                last_seen_uid=10,
            )
        )
        await s.commit()


async def _drive(mid: int, presser: int) -> list[str]:
    """Call the real cb_mb_open; return answers the bot 'sent'."""
    sent: list[tuple[str, dict]] = []

    async def fake_answer(text, **kw):
        sent.append((text, kw))

    message = SimpleNamespace(from_user=SimpleNamespace(id=BOT), answer=fake_answer)

    async def _answer_stub(x: str | None = None) -> None:
        return None

    q = SimpleNamespace(
        data=f"mb:open:{mid}",
        from_user=SimpleNamespace(id=presser, is_bot=False),
        message=message,
        answer=_answer_stub,
    )
    await menu.cb_mb_open(q)  # type: ignore[arg-type]
    return [t for t, _ in sent]


async def _main() -> int:
    import base64

    os.environ.setdefault(
        "ENCRYPTION_KEY", base64.urlsafe_b64encode(b"m2tg-test-fernet-key-0000000000").decode()
    )
    from app.db.database import init_db

    await init_db()

    failures: list[str] = []

    # 1) mailbox of the user; presser == owner → card must OPEN (no «не твой»)
    await _setup_mb(1, USER)
    sent = await _drive(1, presser=USER)
    body = "\n".join(sent)
    if "Ящик #1" not in body:
        failures.append(f"own mailbox: card not opened. got: {body[:300]!r}")
    elif "не твой" in body:
        failures.append(f"own mailbox: spurious rejection. got: {body[:300]!r}")
    else:
        print("PASS own mailbox opens (owner = presser, author is the bot)")

    # 2) mailbox of SOMEONE else → must stay rejected
    await _setup_mb(2, 424242)
    sent = await _drive(2, presser=USER)
    body = "\n".join(sent)
    if "не твой" not in body and "не найден" not in body.lower():
        failures.append(f"foreign mailbox: NOT rejected. got: {body[:300]!r}")
    else:
        print("PASS foreign mailbox still rejected (owner check intact)")

    # 3) static guard: cb_mb_open must source ownership from the presser
    import inspect

    src = inspect.getsource(menu.cb_mb_open)
    if "query.from_user" not in src and "_presser" not in src:
        failures.append("cb_mb_open no longer reads the presser id")
    else:
        print("PASS cb_mb_open reads query.from_user (presser)")

    if failures:
        print("\nFAILURES:")
        for f in failures:
            print(" -", f)
        return 1
    print("\nALL OWNERSHIP REgression CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
