"""SQLAlchemy async engine + session helpers for SQLite.

SQLite is sufficient for a public bot at moderate scale. SQLAlchemy keeps
the door open to Postgres later via the DB_PATH switch to a postgres URL.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import StaticPool

from app.config import get_settings


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def _resolve_url() -> str:
    s = get_settings()
    # Allow a full SQLAlchemy URL override for Postgres later.
    if s.DB_PATH.startswith("postgresql") or s.DB_PATH.startswith("sqlite"):
        return s.DB_PATH
    p = Path(s.DB_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite+aiosqlite:///{p}"


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        url = _resolve_url()
        is_sqlite = url.startswith("sqlite")
        connect_args = {"check_same_thread": False} if is_sqlite else {}
        kwargs = {"echo": False, **({"poolclass": StaticPool} if is_sqlite else {})}
        _engine = create_async_engine(url, connect_args=connect_args, **kwargs)
        if is_sqlite:
            # Enable WAL + FK for SQLite
            @event.listens_for(_engine.sync_engine, "connect")
            def _fk_on(dbapi_conn, _record):  # pragma: no cover - trivial
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                cur.execute("PRAGMA journal_mode=WAL")
                cur.close()
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            get_engine(), expire_on_commit=False, class_=AsyncSession
        )
    return _session_factory


async def init_db() -> None:
    """Create all tables (idempotent, create_all) + clean up the retired
    billing layer on pre-v3 databases (plans/payments/subscriptions +
    users.credits_cents).

    The destructive part runs OUTSIDE the create_all transaction on a separate
    stdlib connection — see ``app.db.migrate`` for why (SQLite foreign-key
    + PRAGMA-in-transaction pitfalls). Fresh installs no-op there.
    """
    import app.db.models  # noqa: F401
    from app.db.migrate import migrate_additive

    engine = get_engine()  # ensures the SQLite file exists by now
    url = _resolve_url()
    await asyncio.to_thread(migrate_additive, url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Transactional session scope: commit on success, rollback on error."""
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
