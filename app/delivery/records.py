"""Delivery record store: raw bytes in RAM (LRU) + metadata in SQLite.

Enables later inline-reply (swipe-left) and /source <id>. Fail-soft: any error here must
never break the mail fan-out (it's best-effort).

No raw mail is written to disk. Instead:
  * ``record_delivery`` stores the raw bytes in the bounded RAM LRU
    (``app.delivery.rawcache``).  ``/source`` reads from that LRU.
  * The DB row keeps the reply metadata (subject, In-Reply-To, From, To)
    forever (within the retention window), so inline-reply keeps working even
    after the raw bytes are evicted from RAM.
  * Once a record's bytes are LRU-evicted (or after a restart), the raw
    copy is re-fetched on demand from IMAP by UID using the mailbox's own
    credentials (``read_eml_fallback``) — while the message still lives in
    its IMAP folder.  Nothing is written to disk; there is no plaintext
    mail at rest in the volume.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging

from app.config import get_settings
from app.db.database import get_session_factory
from app.db.models import DeliveryRecord
from app.delivery import rawcache

log = logging.getLogger(__name__)


async def _gc_user(session, tg_id: int, limit: int) -> None:
    """Drop the oldest records beyond the per-user cap (metadata only)."""
    from sqlalchemy import select

    rows = (
        (
            await session.execute(
                select(DeliveryRecord.id)
                .where(DeliveryRecord.tg_id == tg_id)
                .order_by(DeliveryRecord.id.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    keep = set(rows)
    to_del = (
        (
            await session.execute(
                select(DeliveryRecord.id).where(DeliveryRecord.tg_id == tg_id)
            )
        )
        .scalars()
        .all()
    )
    for rid in to_del:
        if rid not in keep:
            rec = await session.get(DeliveryRecord, rid)
            if rec:
                rawcache.remove(rec.id)
                await session.delete(rec)


async def record_delivery(
    *,
    mailbox_id: int,
    tg_id: int,
    message_id: str,
    uid: int,
    subject: str,
    from_addr: str,
    to_addr: str,
    body: str,
    raw: bytes,
    chat_id: int,
    folder: str | None = None,
) -> int | None:
    """Store one delivered message. Returns the record id, or None on skip/fail."""
    s = get_settings()
    try:
        factory = get_session_factory()
        async with factory() as session:
            # already stored?
            from sqlalchemy import select

            exists = (
                await session.execute(
                    select(DeliveryRecord.id)
                    .where(DeliveryRecord.mailbox_id == mailbox_id)
                    .where(DeliveryRecord.message_id == (message_id or "no-id"))
                    .limit(1)
                )
            ).scalar_one_or_none()
            if exists:
                rawcache.put(exists, raw)
                return exists

            rec = DeliveryRecord(
                mailbox_id=mailbox_id,
                tg_id=tg_id,
                message_id=message_id or "no-id",
                uid=uid,
                folder=folder,
                subject=subject[:512],
                from_addr=from_addr[:512],
                to_addr=to_addr[:512],
                body=body[:4000],
                chat_id=chat_id,
                raw_size=len(raw),
                raw_hash=hashlib.sha256(raw).hexdigest(),
            )
            session.add(rec)
            await session.flush()

            # RAM cache (best-effort; inline-reply never depends on it)
            rawcache.put(rec.id, raw)

            # retention per user
            limit = max(1, s.DELIVERY_RECORDS_PER_USER)
            await _gc_user(session, tg_id, limit)
            rid = rec.id
            await session.commit()
            return rid
    except Exception:
        log.exception("delivery record store failed mb=%s mid=%s", mailbox_id, message_id)
        return None


async def get_record(ref: int | str, tg_id: int) -> DeliveryRecord | None:
    """Look up by numeric id. `ref` accepts plain ints or 'sha1:…'/Message-IDs
    (matched against message_id for the user's latest matching record)."""
    from sqlalchemy import select

    if isinstance(ref, int):
        ref = str(ref)
    factory = get_session_factory()
    async with factory() as session:
        if ref.isdigit():
            rec = await session.get(DeliveryRecord, int(ref))
            if rec and rec.tg_id == tg_id:
                return rec
            return None
        rec = (
            (
                await session.execute(
                    select(DeliveryRecord)
                    .where(DeliveryRecord.tg_id == tg_id)
                    .where(DeliveryRecord.message_id == str(ref))
                    .order_by(DeliveryRecord.id.desc())
                    .limit(1)
                )
            )
            .scalars()
            .first()
        )
        return rec


def read_eml(rec: DeliveryRecord) -> bytes | None:
    """Return the raw bytes if still in the RAM LRU, else None.

    ``inline-reply`` is unaffected (it reads the DB row, not the raw
    bytes).  When the RAM LRU misses (restart, eviction) the async
    ``read_eml_fallback`` below re-fetches the raw from IMAP by UID using
    the mailbox's own credentials, so the button keeps working for as
    long as the message is still in its IMAP folder.
    """
    return rawcache.get(rec.id)


async def read_eml_fallback(rec: DeliveryRecord) -> bytes | None:
    """RAM LRU first; on a miss, re-fetch the raw by UID from IMAP.

    Blocking IMAP + DB work runs off the event loop (``to_thread``).
    Returns None when neither source has the message (it was removed from
    the server or the folder is not where we stored it).
    """
    data = rawcache.get(rec.id)
    if data:
        return data

    if rec.uid <= 0:
        return None

    from app.db import database
    from app.db.models import Mailbox
    from app.imap import manager as imap_mgr

    factory = database.get_session_factory()

    row = None
    async with factory() as session:
        # get_record handed us a row from this same async engine, but its
        # lazy attributes may be expired now; read the Mailbox in a fresh
        # async session (never touch lazy state outside the loop).
        row = await session.get(Mailbox, rec.mailbox_id)
        if row is None:
            return None
        acc = imap_mgr.ImapAccount.from_row(row)
        if rec.folder is not None:
            acc.folder = rec.folder

    try:
        data = await asyncio.to_thread(imap_mgr.fetch_raw_by_uid, acc, int(rec.uid))
    except imap_mgr.ImapAuthError as e:
        log.warning("raw fetch fallback: IMAP auth failed mb=%s uid=%s: %s", rec.mailbox_id, rec.uid, str(e)[:120])
        return None
    except (imap_mgr.ImapConnError, imap_mgr.ImapFolderError) as e:
        log.warning("raw fetch fallback: IMAP connection failed mb=%s uid=%s: %s", rec.mailbox_id, rec.uid, str(e)[:120])
        return None
    if not data:
        return None
    rawcache.put(rec.id, data)  # keep the copy warm for a second press
    return data
