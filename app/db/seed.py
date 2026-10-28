"""Seed runtime defaults on first boot.

Kept separate so `init_db` stays a pure DDL + defaults step and is easy to
call from both the FastAPI lifespan and test fixtures.
"""
from __future__ import annotations

from sqlalchemy import select

from app.config import get_settings
from app.db.database import session_scope
from app.db.models import Setting


async def seed_defaults() -> None:
    """Insert the global limit + approval switches if not present yet."""
    s = get_settings()
    async with session_scope() as session:
        for key, value in (
            ("global_max_mailboxes", str(s.GLOBAL_MAX_MAILBOXES)),
            ("approval_required", "true" if s.APPROVAL_REQUIRED else "false"),
        ):
            row = await session.get(Setting, key)
            if row is None:
                session.add(Setting(key=key, value=value))
