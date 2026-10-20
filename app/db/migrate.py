"""Additive migrations for existing SQLite databases.

`create_all` only creates missing tables — it never adds columns. These small
ALTER TABLE steps cover the v1 → v2 delta (wallet, plan monetization, SMTP,
payments). Every step is idempotent (guarded by PRAGMA table_info) and safe
to run on every boot.
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

_MIGRATIONS: list[tuple[str, str, str]] = [
    # (table, column, type)
    ("users", "credits_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("plans", "price_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("plans", "grant_cents", "INTEGER NOT NULL DEFAULT 0"),
    ("plans", "smtp_replies", "BOOLEAN NOT NULL DEFAULT 0"),
    ("plans", "approval_bypass", "BOOLEAN NOT NULL DEFAULT 0"),
    ("mailboxes", "smtp_host", "VARCHAR(255)"),
    ("mailboxes", "smtp_port", "INTEGER"),
    ("mailboxes", "smtp_starttls", "BOOLEAN"),
    ("mailboxes", "smtp_user", "VARCHAR(255)"),
    ("mailboxes", "smtp_pass_encrypted", "TEXT"),
    ("mailboxes", "smtp_from", "VARCHAR(255)"),
]


async def migrate_additive(conn: AsyncConnection) -> None:
    for table, column, coltype in _MIGRATIONS:
        rows = (
            await conn.execute(text(f"PRAGMA table_info({table})"))
        ).fetchall()
        if not rows:
            continue  # table itself will be created by create_all
        present = {r[1] for r in rows}
        if column in present:
            continue
        await conn.execute(
            text(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")
        )
