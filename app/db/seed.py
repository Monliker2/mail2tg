"""Seed a default plan on first run.

Kept separate so `init_db` stays a pure DDL + defaults step and is easy to
call from both the FastAPI lifespan and test fixtures.
"""
from __future__ import annotations

from sqlalchemy import select

from app.db.database import session_scope
from app.db.models import Plan


async def seed_defaults() -> None:
    async with session_scope() as session:
        res = await session.execute(select(Plan).where(Plan.name == "free").limit(1))
        if res.scalar_one_or_none() is None:
            session.add(Plan(name="free", max_mailboxes=1, approval_required=True))
