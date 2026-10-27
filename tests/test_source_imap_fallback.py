"""read_eml_fallback: RAM LRU first, then IMAP re-fetch by UID.

Headless: ``app.imap.manager.fetch_raw_by_uid`` is patched.  Covers the
full decision surface:
    1. RAM hit        -> cache bytes, IMAP never called.
    2. RAM miss ok    -> IMAP raw returned, cached for reuse, IMAP 1x.
    3. RAM miss empty -> IMAP b"" -> None, no exception.
    4. RAM miss auth  -> ImapAuthError -> None.
    5. RAM miss conn  -> ImapConnError -> None.
    6. uid <= 0       -> None, IMAP never called.
"""
from __future__ import annotations

import importlib
from pathlib import Path

import pytest
import sqlalchemy

pytest.importorskip("app.db.database")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    import os
    monkeypatch.setenv("BOT_TOKEN", "123:test")
    monkeypatch.setenv("ADMIN_USER", "root")
    monkeypatch.setenv("ADMIN_PASSWORD", "x")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    return tmp_path


@pytest.mark.asyncio
async def test_fallback_matrix(env):
    # Fresh database module against this tmp DB so the in-process engine
    # points at the isolated file (shared-state DB in the suite).
    import app.db.database as dbmod
    from app.db import models
    from app.db import seed as seed_mod
    from app.delivery import rawcache
    from app.delivery import records as rec_mod
    from app.imap import manager as imap_mgr
    from app.crypto import encrypt_secret

    # reset module-level singletons to force a re-init on tmp DB
    dbmod._engine = None
    dbmod._session_factory = None

    await dbmod.init_db()
    await seed_mod.seed_defaults()
    F = dbmod.get_session_factory()

    async with F() as s:
        s.add(models.User(tg_id=777))
        await s.flush()
        mb = models.Mailbox(
            user_id=777, name="work", folder="INBOX",
            host="10.0.0.5", port=993, use_ssl=True,
            imap_user="work@x.ru", pass_encrypted=encrypt_secret("pw"),
        )
        s.add(mb)
        await s.commit()

    # fresh record per case (each has a different uid boundary semantics)
    async with F() as s:
        rec = models.DeliveryRecord(
            mailbox_id=(await s.execute(sqlalchemy.select(models.Mailbox.id))).scalars().first(),
            tg_id=777, message_id="<m1@x>", uid=42, subject="Счёт",
            from_addr="a@b.c", to_addr="w@x.ru", body="hi", chat_id=777,
        )
        s.add(rec)
        await s.commit()
        rid = rec.id

    calls: list[int] = []
    mode: dict = {"rv": b"imap-bytes"}

    def fake_fetch(account, uid):
        calls.append(uid)
        if mode.get("exc"):
            raise mode["exc"]
        return mode["rv"]
    imap_mgr.fetch_raw_by_uid = fake_fetch

    def _check(name, ok, extra=""):
        assert ok, f"{name}: {extra}"

    # 1) RAM hit
    rawcache.clear(); calls.clear(); mode.clear(); mode["rv"] = b"never"
    rawcache.put(rid, b"ram-bytes")
    out = await rec_mod.read_eml_fallback(rec)
    _check("RAM hit", out == b"ram-bytes")
    _check("RAM hit: no IMAP", calls == [])

    # 2) RAM miss -> IMAP ok
    rawcache.clear(); calls.clear(); mode.clear(); mode["rv"] = b"imap-bytes"
    out = await rec_mod.read_eml_fallback(rec)
    _check("IMAP ok", out == b"imap-bytes")
    _check("IMAP once", calls == [42], f"calls={calls}")
    out2 = await rec_mod.read_eml_fallback(rec)
    _check("cached reuse", out2 == b"imap-bytes")
    _check("cached: no 2nd IMAP", calls == [42], f"calls={calls}")

    # 3) RAM miss + empty IMAP
    rawcache.clear(); calls.clear(); mode.clear(); mode["rv"] = b""
    out = await rec_mod.read_eml_fallback(rec)
    _check("IMAP empty -> None", out is None)

    # 4) RAM miss + auth
    rawcache.clear(); mode.clear(); mode["exc"] = imap_mgr.ImapAuthError("bad")
    _check("auth -> None", (await rec_mod.read_eml_fallback(rec)) is None)

    # 5) RAM miss + conn
    rawcache.clear(); mode.clear(); mode["exc"] = imap_mgr.ImapConnError("down")
    _check("conn -> None", (await rec_mod.read_eml_fallback(rec)) is None)

    # 6) uid==0 (fresh record, not the one above)
    rawcache.clear(); calls.clear(); mode.clear()
    async with F() as s:
        rec0 = models.DeliveryRecord(
            mailbox_id=(await s.execute(sqlalchemy.select(models.Mailbox.id))).scalars().first(),
            tg_id=777, message_id="<m0@x>", uid=0, subject="zero",
            from_addr="a@b.c", to_addr="w@x.ru", body="",
        )
        s.add(rec0)
        await s.commit()
    _check("uid=0 -> None", (await rec_mod.read_eml_fallback(rec0)) is None)
    _check("uid=0: no IMAP", calls == [])
