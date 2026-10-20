"""Wallet (internal credit) logic — DB-backed, pure, async-safe.

Model: user earns `N` wallet credits (cents). 1 ₽ = 100 credits = 1 extra
mailbox slot. Credits are earned, not spent — they simply raise the
per-user mailbox limit:

    effective_limit = max(base_plan_limit, base + credits_cents // 100)

This keeps spending logic out of the hot path entirely: quota checks and
worker startup only ever read numbers. Admins can grant/revoke credits
manually through the panel.
"""
from __future__ import annotations

import datetime as dt

from app.db.database import session_scope
from app.db.models import Plan, User

CREDITS_PER_MAILBOX_SLOT = 100  # 1 ₽ = 1 extra mailbox


def credits_slots(credits_cents: int) -> int:
    if credits_cents <= 0:
        return 0
    return credits_cents // CREDITS_PER_MAILBOX_SLOT


async def user_effective_limit(tg_id: int, *, session=None) -> int:
    """Effective per-user mailbox limit for a user (plan floor + wallet).

    Uses the caller's session when provided (no extra transactions);
    otherwise opens one via session_scope and commits nothing.
    """
    async def _resolve(s) -> int:
        from app.config import get_settings

        user = await s.get(User, tg_id)
        if user is None:
            return get_settings().PER_USER_MAX_MAILBOXES
        if user.per_user_max_mailboxes is not None:
            base = user.per_user_max_mailboxes
        else:
            base = get_settings().PER_USER_MAX_MAILBOXES
            plan = await s.get(Plan, user.plan_id) if user.plan_id else None
            if plan is not None:
                base = plan.max_mailboxes
        if user.status == "banned":
            return base
        return max(base, base + credits_slots(user.credits_cents or 0))

    if session is not None:
        return await _resolve(session)
    async with session_scope() as s:
        return await _resolve(s)


async def grant_credits(tg_id: int, cents: int, *, reason: str = "payment") -> int:
    """Add wallet credits (idempotent per caller). Returns new balance."""
    if cents <= 0:
        async with session_scope() as s:
            u = await s.get(User, tg_id)
            return int(u.credits_cents) if u else 0
    async with session_scope() as s:
        u = await s.get(User, tg_id)
        if u is None:
            u = User(tg_id=tg_id)
            s.add(u)
            await s.flush()
        u.credits_cents = int(u.credits_cents or 0) + int(cents)
        await s.flush()
        return int(u.credits_cents)


async def revoke_credits(tg_id: int, cents: int, *, reason: str = "admin") -> int:
    """Subtract wallet credits (never below 0). Returns new balance."""
    async with session_scope() as s:
        u = await s.get(User, tg_id)
        if u is None:
            return 0
        u.credits_cents = max(0, int(u.credits_cents or 0) - int(cents))
        await s.flush()
        return int(u.credits_cents)


async def plan_allows_replies(tg_id: int) -> bool:
    """True when the user's active plan has smtp_replies enabled."""
    from app.config import get_settings

    if not get_settings().SMTP_REPLIES_ENABLED:
        return False
    async with session_scope() as s:
        u = await s.get(User, tg_id)
        if u is None or u.status != "active":
            return False
        p = await s.get(Plan, u.plan_id) if u.plan_id else None
        if p is None:
            return False
        return bool(p.smtp_replies)


async def plan_approvals_bypass(tg_id: int) -> bool:
    async with session_scope() as s:
        u = await s.get(User, tg_id)
        if u is None or u.status != "active":
            return False
        p = await s.get(Plan, u.plan_id) if u.plan_id else None
        return bool(p is not None and p.approval_bypass)


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)
