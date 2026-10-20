"""Delivery record store: raw .eml on disk + metadata in SQLite.

Enables later /reply <id> and /source <id>. Fail-soft: any error here must
never break the mail fan-out (it's best-effort archival).

Layout:   <DB_DIR>/eml/<mailbox_id>/<record_id>.eml
Retention: per-user cap (settings.EMIL... no — DELIVERY_RECORDS_PER_USER,
default 200) + global max bytes per mailbox (DELIVERY_RECORDS_MB, default 1000).
"""
from __future__ import annotations

import hashlib
import logging
import pathlib

from app.config import get_settings
from app.db.database import get_session_factory
from app.db.models import DeliveryRecord

log = logging.getLogger(__name__)


def _eml_dir(mailbox_id: int) -> pathlib.Path:
    s = get_settings()
    db_path = pathlib.Path(s.DB_PATH)
    d = db_path.parent / "eml" / str(mailbox_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save_eml(mailbox_id: int, record_id: int, raw: bytes) -> str:
    p = _eml_dir(mailbox_id) / f"{record_id}.eml"
    p.write_bytes(raw)
    return str(p)


def _gc_user(session, tg_id: int, limit: int) -> None:
    """Drop the oldest records beyond the per-user cap (metadata only)."""
    from sqlalchemy import select

    rows = (
        session.execute(
            select(DeliveryRecord.id)
            .where(DeliveryRecord.tg_id == tg_id)
            .order_by(DeliveryRecord.id.asc())
            .limit(limit)
        )
    ).scalars().all()
    keep = set(rows)
    # delete anything outside the window
    from sqlalchemy import delete

    to_del = (
        session.execute(
            select(DeliveryRecord.id).where(DeliveryRecord.tg_id == tg_id)
        )
    ).scalars().all()
    for rid in to_del:
        if rid not in keep:
            rec = session.get(DeliveryRecord, rid)
            if rec and rec.eml_path:
                _try_remove(rec.eml_path)
            if rec:
                session.delete(rec)


def _try_remove(path: str) -> None:
    try:
        pathlib.Path(path).unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass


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
                return exists

            rec = DeliveryRecord(
                mailbox_id=mailbox_id,
                tg_id=tg_id,
                message_id=message_id or "no-id",
                uid=uid,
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
            rec.eml_path = _save_eml(mailbox_id, rec.id, raw)
            await session.flush()

            # retention per user
            limit = max(1, s.DELIVERY_RECORDS_PER_USER)
            _gc_user(session, tg_id, limit)
            rid = rec.id
            await session.commit()
            return rid
    except Exception:  # noqa: BLE001 — archival is best-effort
        log.exception("delivery record store failed mb=%s mid=%s", mailbox_id, message_id)
        return None


async def get_record(ref: int | str, tg_id: int) -> DeliveryRecord | None:
    """Look up by numeric id. `ref` accepts plain ints or 'sha1:…'/Message-IDs
    (matched against message_id for the user's latest matching record)."""
    from sqlalchemy import select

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
    if not rec.eml_path:
        return None
    try:
        p = pathlib.Path(rec.eml_path)
        if p.is_file():
            return p.read_bytes()
    except Exception as e:  # noqa: BLE001
        log.warning("eml read failed for record %s: %s", rec.id, e)
    return None
