"""Regression: deleting a mailbox must cascade child rows in ALL tables
that carry an FK to mailboxes (routes, delivered, delivery_records).

Before the fix: `DELETE FROM mailboxes` failed with
`sqlite3.IntegrityError: FOREIGN KEY constraint failed` because
DeliveryRecord.mailbox_id had an FK but no relationship/cascade — the ORM
deleted the mailbox row first, then hit the dangling records.

This test seeds a FULL mailbox (user + mailbox + 1 route + 1 ledger row +
2 delivery records — the state after real mail flow) and asserts the admin
delete endpoint removes EVERYTHING.
"""
from __future__ import annotations

import httpx

from app.admin.application import create_admin_app
from app.admin.auth import COOKIE_NAME, make_session_cookie
from app.crypto import encrypt_secret
from app.db.database import get_session_factory
from app.db.models import DeliveryRecord, Delivered, Mailbox, Route, User
from sqlalchemy import func, select

from conftest import run_async  # type: ignore[import-not-found]

UID = 7810
MID = 7710


async def _seed_full_mailbox() -> None:
    async with get_session_factory()() as s:
        if await s.get(User, UID) is None:
            s.add(User(tg_id=UID, status="active"))
        mb = Mailbox(
            id=MID,
            user_id=UID,
            name="cascades",
            host="h.invalid",
            port=993,
            use_ssl=True,
            folder="INBOX",
            imap_user="u",
            pass_encrypted=encrypt_secret("p"),
            status="active",
        )
        s.add(mb)
        await s.flush()
        s.add(Route(mailbox_id=MID, chat_id=111, label="тест"))
        s.add(Delivered(mailbox_id=MID, message_id="<a@b>", uid=42, chat_id=111, status="ok"))
        s.add(DeliveryRecord(
            mailbox_id=MID, tg_id=UID, message_id="<a@b>", uid=42,
            subject="S1", from_addr="x@y", to_addr="me@x", body="b", chat_id=111,
        ))
        s.add(DeliveryRecord(
            mailbox_id=MID, tg_id=UID, message_id="<c@d>", uid=43,
            subject="S2", from_addr="x@y", to_addr="me@x", body="b", chat_id=111,
        ))
        await s.commit()


async def _counts() -> dict[str, int]:
    async with get_session_factory()() as s:
        return {
            "mailbox": (await s.execute(select(func.count(Mailbox.id)).where(Mailbox.id == MID))).scalar_one(),
            "routes": (await s.execute(select(func.count(Route.id)).where(Route.mailbox_id == MID))).scalar_one(),
            "delivered": (await s.execute(select(func.count(Delivered.id)).where(Delivered.mailbox_id == MID))).scalar_one(),
            "delivery_records": (await s.execute(select(func.count(DeliveryRecord.id)).where(DeliveryRecord.mailbox_id == MID))).scalar_one(),
        }


def test_admin_delete_cascades_all_child_tables():
    async def run() -> None:
        await _seed_full_mailbox()
        before = await _counts()
        assert before["mailbox"] == 1 and before["delivery_records"] == 2

        app = create_admin_app()
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        c.cookies[COOKIE_NAME] = make_session_cookie("admin")
        async with c:
            r = await c.post(
                "/admin/mailboxes/action",
                data={"id": MID, "action": "delete"},
                follow_redirects=False,
            )
        assert r.status_code in (200, 302), (r.status_code, r.text)

        after = await _counts()
        assert after == {"mailbox": 0, "routes": 0, "delivered": 0, "delivery_records": 0}, after

    run_async(run())


def test_delete_twice_is_harmless():
    async def run() -> None:
        await _seed_full_mailbox()
        app = create_admin_app()
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        c.cookies[COOKIE_NAME] = make_session_cookie("admin")
        async with c:
            for _ in range(2):
                r = await c.post(
                    "/admin/mailboxes/action",
                    data={"id": MID, "action": "delete"},
                    follow_redirects=False,
                )
                assert r.status_code in (200, 302), r.text
        assert (await _counts())["mailbox"] == 0

    run_async(run())
