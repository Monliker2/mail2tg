"""Dedup ledger access (sync; shared with the worker via _syncdb too)."""
from __future__ import annotations

from app.imap._syncdb import _factory


def ledger_exists(mailbox_id: int, message_id: str) -> bool:
    from sqlalchemy import select

    from app.db.models import Delivered

    F = _factory()
    with F() as s:
        row = (
            s.execute(
                select(Delivered.id)
                .where(Delivered.mailbox_id == mailbox_id)
                .where(Delivered.message_id == (message_id or "no-id"))
                .limit(1)
            )
            .scalar_one_or_none()
        )
        return row is not None


def record_ledger(
    mailbox_id: int,
    message_id: str,
    uid: int,
    subject: str,
    size_bytes: int,
    status: str,
    chat_id: int = 0,
) -> bool:
    """INSERT-or-ignore. Returns True if the row was created."""
    from sqlalchemy import select

    from app.db.models import Delivered

    F = _factory()
    with F() as s:
        existing = (
            s.execute(
                select(Delivered.id)
                .where(Delivered.mailbox_id == mailbox_id)
                .where(Delivered.message_id == (message_id or "no-id"))
                .limit(1)
            )
            .scalar_one_or_none()
        )
        if existing is not None:
            return False
        s.add(
            Delivered(
                mailbox_id=mailbox_id,
                message_id=message_id or "no-id",
                uid=uid,
                chat_id=chat_id,
                status=status,
                subject=subject[:512],
                size_bytes=size_bytes,
            )
        )
        s.commit()
    return True
