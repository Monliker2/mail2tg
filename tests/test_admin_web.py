"""Full-stack tests of the admin web app (ASGI transport, no real server)
+ per-user SMTP override gate in the reply service."""
from __future__ import annotations

import httpx
import pytest  # noqa: F401  (ensures conftest fixtures)

from app.admin.application import create_admin_app
from app.admin.auth import COOKIE_NAME, make_session_cookie
from app.crypto import encrypt_secret
from app.db.database import get_session_factory
from app.db.models import Mailbox, Setting, User
from sqlalchemy import select

from conftest import run_async  # type: ignore[import-not-found]

UID = 7800  # admin-web test user
MID = 7700  # admin-web test mailbox


def _client(app):
    c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    c.cookies[COOKIE_NAME] = make_session_cookie("admin")
    return c


async def _seed() -> None:
    async with get_session_factory()() as s:
        if await s.get(User, UID) is None:
            s.add(User(tg_id=UID, status="active"))
        if await s.get(Mailbox, MID) is None:
            s.add(
                Mailbox(
                    id=MID,
                    user_id=UID,
                    name="adminweb",
                    host="h.invalid",
                    port=993,
                    use_ssl=True,
                    folder="INBOX",
                    imap_user="u",
                    pass_encrypted=encrypt_secret("imap-pass"),
                    smtp_host="smtp.invalid",
                    smtp_port=587,
                    smtp_user="u@x",
                    smtp_pass_encrypted=encrypt_secret("smtp-pass"),
                    status="active",
                )
            )
        await s.commit()


async def _set_global_smtp(value: str) -> None:
    async with get_session_factory()() as s:
        row = (await s.execute(select(Setting).where(Setting.key == "smtp_replies_enabled"))).scalar_one_or_none()
        if row is None:
            s.add(Setting(key="smtp_replies_enabled", value=value))
        else:
            row.value = value
        await s.commit()


async def _set_user_smtp(v: bool | None) -> None:
    async with get_session_factory()() as s:
        u = await s.get(User, UID)
        u.smtp_allowed = v
        await s.commit()


# ---------------------------------------------------------------------------
# /admin/mailboxes?action=delete — the UnboundLocalError crash regression
# ---------------------------------------------------------------------------


def test_mailboxes_delete_via_admin():
    async def run() -> None:
        await _seed()
        async with _client(create_admin_app()) as c:
            r = await c.post("/admin/mailboxes/action", data={"id": MID, "action": "delete"}, follow_redirects=False)
            assert r.status_code in (200, 302), (r.status_code, r.text)
        async with get_session_factory()() as s:
            assert await s.get(Mailbox, MID) is None

    run_async(run())


def test_mailboxes_page_renders_id():
    async def run() -> None:
        await _seed()
        async with _client(create_admin_app()) as c:
            html = (await c.get("/admin/mailboxes")).text
        assert f"#{MID}" in html, "mailbox id must render, not #{mb.id}"
        assert "#{mb.id}" not in html

    run_async(run())


# ---------------------------------------------------------------------------
# /admin/users?action=smtp — per-user SMTP switch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("smtp_form", "expected"),
    [("on", True), ("off", False), ("global", None)],
)
def test_users_smtp_toggle_roundtrip(smtp_form: str, expected: bool | None):
    async def run() -> None:
        await _seed()
        async with _client(create_admin_app()) as c:
            r = await c.post(
                "/admin/users/action",
                data={"tg_id": UID, "action": "smtp", "smtp": smtp_form},
            )
            assert r.status_code in (200, 302), (r.status_code, r.text)
        async with get_session_factory()() as s:
            u = await s.get(User, UID)
            assert u.smtp_allowed is expected, u.smtp_allowed

    run_async(run())


def test_users_page_shows_smtp_state():
    async def run() -> None:
        await _seed()
        await _set_user_smtp(False)
        async with _client(create_admin_app()) as c:
            html = (await c.get("/admin/users")).text
        assert str(UID) in html
        assert "SMTP" in html and "✖ выкл" in html
        await _set_user_smtp(None)

    run_async(run())


# ---------------------------------------------------------------------------
# can_reply(): per-user override semantics
# ---------------------------------------------------------------------------


def test_can_reply_user_off_blocks_despite_global_on():
    async def run() -> None:
        await _seed()
        await _set_global_smtp("true")
        await _set_user_smtp(False)
        from app.outbox.reply import can_reply

        ok, reason = await can_reply(UID, MID)
        assert ok is False
        assert "SMTP" in reason

    run_async(run())


def test_can_reply_none_follows_global():
    async def run() -> None:
        await _seed()
        await _set_user_smtp(None)
        from app.outbox.reply import can_reply

        await _set_global_smtp("false")
        ok, _ = await can_reply(UID, MID)
        assert ok is False

        await _set_global_smtp("true")
        ok, _ = await can_reply(UID, MID)
        assert ok is True, "global on + no per-user override → allowed"

    run_async(run())


def test_can_reply_user_on_overrides_global_off():
    async def run() -> None:
        await _seed()
        await _set_global_smtp("false")
        await _set_user_smtp(True)
        from app.outbox.reply import can_reply

        ok, _ = await can_reply(UID, MID)
        assert ok is True, "per-user on must override global off"

    run_async(run())


def test_can_reply_still_requires_ownership():
    async def run() -> None:
        await _seed()
        await _set_global_smtp("true")
        await _set_user_smtp(None)
        from app.outbox.reply import can_reply

        ok, reason = await can_reply(999990, MID)
        assert ok is False
        assert "не твой" in reason

    run_async(run())
