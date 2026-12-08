"""Tests for Telegram registration, access rules, and mailbox approval."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.bot.bot import ensure_user, make_access_middleware
from app.bot.handlers import admin_decide
from app.crypto import encrypt_secret, decrypt_secret
from app.db.models import Mailbox, Route, User
from app import gates


pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_first_start_registers_user_once(test_db):
    user1 = await ensure_user(70001)
    user2 = await ensure_user(70001)
    assert user1.tg_id == user2.tg_id == 70001
    assert user1.status == "active"
    async with test_db() as db:
        rows = (await db.execute(select(User).where(User.tg_id == 70001))).scalars().all()
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_registration_middleware_allows_active_user(test_db):
    middleware = make_access_middleware()
    handler = AsyncMock(return_value="handled")
    event = SimpleNamespace(from_user=SimpleNamespace(id=70002))
    assert await middleware(handler, event, {}) == "handled"
    handler.assert_awaited_once()
    async with test_db() as db:
        assert await db.get(User, 70002) is not None


@pytest.mark.asyncio
async def test_banned_user_is_not_passed_to_handlers(test_db):
    await ensure_user(70003)
    async with test_db() as db:
        user = await db.get(User, 70003)
        user.status = "banned"
        await db.commit()
    handler = AsyncMock()
    event = SimpleNamespace(from_user=SimpleNamespace(id=70003))
    assert await make_access_middleware()(handler, event, {}) is None
    handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_mailbox_quota_and_approval(test_db, monkeypatch):
    monkeypatch.setenv("APPROVAL_REQUIRED", "true")
    from app.config import get_settings
    get_settings.cache_clear()
    await ensure_user(70004)
    async with test_db() as db:
        assert (await gates.can_add_mailbox(db, 70004)).ok
        assert await gates.is_approval_required(db, 70004)
        mb = Mailbox(user_id=70004, name="test", host="mail.test", port=143,
                     use_ssl=False, folder="INBOX", imap_user="test@mail.test",
                     pass_encrypted=encrypt_secret("secret"), status="pending")
        db.add(mb)
        await db.commit()
        mid = mb.id
        assert decrypt_secret(mb.pass_encrypted) == "secret"
        assert not (await gates.can_add_mailbox(db, 70004)).ok
        assert await gates.mailbox_exists_for_user(db, 70004, "MAIL.TEST", "TEST@mail.test")
    ok, reason = await admin_decide(mb_id=mid, approve=True)
    assert ok, reason
    async with test_db() as db:
        assert (await db.get(Mailbox, mid)).status == "active"
    ok, reason = await admin_decide(mb_id=mid, approve=True)
    assert not ok  # cannot approve the same mailbox twice


@pytest.mark.asyncio
async def test_reject_pending_mailbox(test_db):
    await ensure_user(70005)
    async with test_db() as db:
        mb = Mailbox(user_id=70005, name="test", host="mail.test", port=143,
                     use_ssl=False, folder="INBOX", imap_user="test@mail.test",
                     pass_encrypted=encrypt_secret("secret"), status="pending")
        db.add(mb)
        await db.commit()
        mid = mb.id
    ok, reason = await admin_decide(mb_id=mid, approve=False)
    assert ok, reason
    async with test_db() as db:
        assert (await db.get(Mailbox, mid)).status == "stopped"


@pytest.mark.asyncio
async def test_configured_telegram_admin_gets_admin_role(test_db, monkeypatch):
    from app.config import get_settings
    monkeypatch.setenv("ADMIN_TG_IDS", "70006")
    get_settings.cache_clear()
    admin = await ensure_user(70006)
    assert admin.is_admin is True
    normal_user = await ensure_user(70007)
    assert normal_user.is_admin is False
