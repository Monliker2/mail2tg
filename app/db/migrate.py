"""Idempotent cleanup migrations for pre-v3 SQLite databases.

`create_all` only *creates* missing tables — it never drops tables or
removes columns. Old (v2-era) databases still carry the retired billing
layer:

  * tables ``plans`` / ``payments`` / ``subscriptions``;
  * columns ``users.plan_id INTEGER NOT NULL REFERENCES plans(id)`` and
    ``users.credits_cents INTEGER NOT NULL`` (both NOT NULL and without
    defaults — a *fresh* user insert would violate the NOT NULL constraint).

Why a separate stdlib ``sqlite3`` connection (run in a worker thread)?

  1. ``DROP TABLE plans`` is rejected while ``users.plan_id`` still carries a
     FK to it and foreign-key enforcement is ON (it is, on every pooled
     connection).
  2. ``PRAGMA foreign_keys`` is a no-op inside an open transaction, and the
     ORM path runs inside ``engine.begin()``.
  3. ``ALTER TABLE users DROP COLUMN plan_id`` is refused outright — SQLite
     cannot drop a column whose FK definition references it.

So the legacy ``users`` table is rebuilt the classic SQLite way:

  1. ``PRAGMA foreign_keys=OFF`` (fresh connection, autocommit — where the
     pragma actually takes effect);
  2. drop the billing tables;
  3. create ``users_new`` in the v3 shape, copy the surviving columns
     (``tg_id, is_admin, status, per_user_max_mailboxes, created_at``),
     drop the old table, rename the new one back. ``plan_id`` /
     ``credits_cents`` are simply not carried over — the v3 ``User`` model
     never reads or writes them;
  4. restore ``foreign_keys=ON``.

Every step is guarded; on an already-v3 database this is a fast no-op.
The function is synchronous — call it via ``asyncio.to_thread``.
"""
from __future__ import annotations

import contextlib
import logging
import re
import sqlite3

log = logging.getLogger(__name__)

# Tables owned by the removed billing layer.
_DROP_TABLES: list[str] = ["payments", "subscriptions", "plans"]

# users columns that must NOT survive the rebuild (legacy billing leftovers).
_USERS_DROP: set[str] = {"plan_id", "credits_cents"}


def _db_path(url: str) -> str:
    """Filesystem path out of a SQLAlchemy sqlite[+aiosqlite] URL."""
    m = re.search(r"sqlite(?:\+aiosqlite)?:///?(.+)$", url)
    return m.group(1) if m else url


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _drop_table_if(conn: sqlite3.Connection, name: str) -> None:
    if not _has_table(conn, name):
        return
    try:
        conn.execute(f"DROP TABLE {name}")
        log.info("mail2tg migrate: dropped table %s", name)
    except sqlite3.Error as e:  # noqa: BLE001
        log.warning("mail2tg migrate: could not drop %s: %s", name, e)


def _rebuild_users_if_legacy(conn: sqlite3.Connection) -> None:
    """Rebuild users (v3 shape) if it still has legacy billing columns."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    missing = _USERS_DROP & cols
    if not missing:
        return
    keep = [
        "tg_id",
        "is_admin",
        "status",
        "per_user_max_mailboxes",
        "created_at",
    ]
    keep = [c for c in keep if c in cols]
    if not {"tg_id", "status"} <= set(keep):
        log.error("mail2tg migrate: users table is unexpected shape: %s", cols)
        return

    log.info("mail2tg migrate: rebuilding users, dropping columns %s", sorted(missing))
    n_rows = conn.execute("SELECT count(*) FROM users").fetchone()[0]
    conn.execute(
        "CREATE TABLE users_new (\n"
        "    tg_id INTEGER NOT NULL PRIMARY KEY,\n"
        "    is_admin BOOLEAN NOT NULL,\n"
        "    status VARCHAR(16) NOT NULL,\n"
        "    per_user_max_mailboxes INTEGER,\n"
        "    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP\n"
        ")"
    )
    if keep:
        conn.execute(
            f"INSERT INTO users_new ({', '.join(keep)}) "
            f"SELECT {', '.join(keep)} FROM users"
        )
    conn.execute("DROP TABLE users")
    conn.execute("ALTER TABLE users_new RENAME TO users")
    got = conn.execute("SELECT count(*) FROM users").fetchone()[0]
    if got != n_rows:
        log.warning("mail2tg migrate: users rebuild copied %d/%d rows", got, n_rows)
    else:
        log.info("mail2tg migrate: users rebuilt, %d rows kept", got)


def _ensure_user_columns(conn: sqlite3.Connection) -> None:
    """Add missing users columns (idempotent ADD COLUMN, SQLite >= 3.12)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    for col, ddl in (
        ("smtp_allowed", "ALTER TABLE users ADD COLUMN smtp_allowed BOOLEAN"),
    ):
        if col not in cols:
            conn.execute(ddl)
            log.info("mail2tg migrate: added users.%s", col)


def _run(path: str) -> None:
    """Destructive cleanup on a stdlib connection, FK enforcement toggled.

    ``isolation_level=None`` (autocommit) is load-bearing here: with Python's
    default implicit-transaction behavior the DDL below runs inside an
    open transaction that ``close()`` rolls back, so every ``ALTER/DROP``
    silently disappears. Autocommit makes each statement durable immediately.
    """
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        # foreign_keys only toggles outside an active transaction — this
        # autocommit connection qualifies.
        conn.execute("PRAGMA foreign_keys=OFF")
        for t in _DROP_TABLES:
            _drop_table_if(conn, t)
        if _has_table(conn, "users"):
            _rebuild_users_if_legacy(conn)
            _ensure_user_columns(conn)
        if _has_table(conn, "delivery_records"):
            cols = {r[1] for r in conn.execute("PRAGMA table_info(delivery_records)")}
            if "folder" not in cols:
                conn.execute("ALTER TABLE delivery_records ADD COLUMN folder VARCHAR(512)")
        if _has_table(conn, "mailbox_folders"):
            cols = {r[1] for r in conn.execute("PRAGMA table_info(mailbox_folders)")}
            if "last_error" not in cols:
                conn.execute("ALTER TABLE mailbox_folders ADD COLUMN last_error TEXT")
        if _has_table(conn, "routes"):
            cols = {r[1] for r in conn.execute("PRAGMA table_info(routes)")}
            if "message_thread_id" not in cols:
                conn.execute("ALTER TABLE routes ADD COLUMN message_thread_id INTEGER")
        log.info(
            "mail2tg migrate: users schema now: %s",
            ",".join(r[1] for r in conn.execute("PRAGMA table_info(users)")),
        )
    finally:
        with contextlib.suppress(sqlite3.Error):
            conn.execute("PRAGMA foreign_keys=ON")
        conn.close()


def migrate_additive(url: str) -> None:
    """Synchronous entry point (call via ``asyncio.to_thread``).

    No-op for non-SQLite targets (Postgres path) and for missing files
    (fresh install — create_all builds the v3 schema from scratch).
    """
    if url.startswith("postgresql"):
        return
    if not (url.startswith("sqlite") or url.startswith("sqlite+aiosqlite")):
        return
    path = _db_path(url)
    try:
        _run(path)
    except sqlite3.OperationalError as e:
        log.debug("mail2tg migrate skipped for %s: %s", path, e)


async def migrate_additive_async(url: str) -> None:
    """Async wrapper so DDL doesn't block the event loop."""
    import asyncio

    await asyncio.to_thread(migrate_additive, url)
