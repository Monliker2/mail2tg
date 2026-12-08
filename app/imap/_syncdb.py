"""Synchronous SQLite helpers shared by worker threads AND the async
delivery path. SQLite allows concurrent sync connections; the async app
keeps its own pool. One module, one engine, no cross-thread surprises.
"""
from __future__ import annotations

import datetime as dt
import logging

from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import sessionmaker

log = logging.getLogger(__name__)

_engine = None
_SFactory = None


def _factory():
    global _engine, _SFactory
    from app.db.database import _resolve_url

    url = _resolve_url()
    if not url.startswith(("postgresql", "postgres", "sqlite")):
        raise RuntimeError("worker currently requires SQLite or Postgres")
    if _engine is None:
        # aiosqlite URL -> plain sqlite for the sync worker engine (same file)
        sync_url = url.replace("+aiosqlite", "")
        connect_args = {"check_same_thread": False} if sync_url.startswith("sqlite") else {}
        _engine = create_engine(sync_url, connect_args=connect_args)
        _SFactory = sessionmaker(bind=_engine, expire_on_commit=False)
    return _SFactory


def record_ledger(
    mailbox_id: int,
    message_id: str,
    uid: int,
    subject: str,
    size_bytes: int,
    status: str,
    chat_id: int = 0,
) -> bool:
    """INSERT-or-ignore the dedup ledger row. Returns True if inserted."""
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


def _load(mailbox_id: int):
    from app.db.models import Mailbox

    F = _factory()
    with F() as s:
        row = s.execute(select(Mailbox).where(Mailbox.id == mailbox_id)).scalar_one_or_none()
        if row is None:
            return None
        return {
            "folders": [(f.id, f.name, f.enabled, f.last_seen_uid) for f in row.folders],
            "id": row.id,
            "status": row.status,
            "last_seen_uid": row.last_seen_uid,
            "folder": row.folder,
            "host": row.host,
            "port": row.port,
            "use_ssl": row.use_ssl,
            "imap_user": row.imap_user,
            "pass_encrypted": row.pass_encrypted,
        }


def _set_folder_error(mailbox_id: int, folder_id: int, error: str | None) -> None:
    """Persist folder health and log transitions, rather than every poll."""
    from app.db.models import MailboxFolder

    with _factory()() as session:
        folder = session.get(MailboxFolder, folder_id)
        if folder is None or folder.mailbox_id != mailbox_id:
            return
        error = error[:1000] if error else None
        if folder.last_error == error:
            return
        folder.last_error = error
        session.commit()
        if error:
            log.warning("mailbox %s folder %r unavailable: %s", mailbox_id, folder.name, error)
        else:
            log.info("mailbox %s folder %r recovered", mailbox_id, folder.name)


def poll_once(mailbox_id: int) -> tuple[str, int | dict[int, int], list] | None:
    """Load account + fetch new messages (size-guarded FetchItems).

    Returns (status, high_uid, items) where items are
    ``app.imap.manager.FetchItem`` objects. ``high_uid`` is a per-folder
    cursor mapping for configured folders, or a single UID for legacy
    mailboxes. None if the mailbox row is gone.
    """
    data = _load(mailbox_id)
    if data is None:
        return None
    status = data["status"]
    since = int(data["last_seen_uid"] or 0)
    if status not in ("active", "error"):
        return status, since, []

    from app.crypto import decrypt_secret
    from app.imap.manager import ImapAccount, ImapFolderError, fetch_new_messages

    try:
        pw = decrypt_secret(data["pass_encrypted"])
    except Exception as e:
        from app.imap.manager import ImapAuthError

        raise ImapAuthError(f"не удалось расшифровать пароль: {e}") from e

    account = ImapAccount(
        id=data["id"],
        folder=data["folder"],
        host=data["host"],
        port=data["port"],
        use_ssl=data["use_ssl"],
        user=data["imap_user"],
        password=pw,
    )

    if data.get("folders"):
        from dataclasses import replace

        watermarks = {}
        messages = []
        for fid, name, enabled, last_uid in data["folders"]:
            if not enabled:
                continue
            try:
                items = fetch_new_messages(replace(account, folder=name), last_uid)
            except ImapFolderError as exc:
                _set_folder_error(mailbox_id, fid, str(exc))
                continue
            _set_folder_error(mailbox_id, fid, None)
            for item in items:
                item.folder = name
            messages.extend(items)
            watermarks[fid] = max((m.uid for m in items), default=last_uid)
        return "active", watermarks, messages

    messages = fetch_new_messages(account, since)
    if messages:
        hi = max(m.uid for m in messages)
        return "active", hi, messages
    return "active", since, []


def mark_delivered(mailbox_id: int, uid: int | dict[int, int]) -> None:
    from app.db.models import Mailbox

    F = _factory()
    with F() as s:
        now = dt.datetime.now(dt.UTC)
        values = dict(last_check=now, status="active", last_error=None)
        if isinstance(uid, dict):
            from app.db.models import MailboxFolder
            for fid, last_uid in uid.items():
                s.execute(update(MailboxFolder).where(
                    MailboxFolder.id == fid, MailboxFolder.mailbox_id == mailbox_id,
                    MailboxFolder.enabled.is_(True),
                ).values(last_seen_uid=last_uid))
        else:
            values["last_seen_uid"] = uid
        s.execute(
            update(Mailbox)
            .where(Mailbox.id == mailbox_id)
            .values(**values)
        )
        s.commit()


def mark_error(mailbox_id: int, err: str) -> None:
    from app.db.models import Mailbox

    try:
        F = _factory()
        with F() as s:
            now = dt.datetime.now(dt.UTC)
            s.execute(
                update(Mailbox)
                .where(Mailbox.id == mailbox_id)
                .values(last_error=str(err)[:5000], last_check=now, status="error")
            )
            s.commit()
    except Exception:
        log.exception("mark_error failed for mailbox %s", mailbox_id)


def set_status(mailbox_id: int, status: str) -> bool:
    from app.db.models import Mailbox

    F = _factory()
    with F() as s:
        row = s.execute(select(Mailbox).where(Mailbox.id == mailbox_id)).scalar_one_or_none()
        if row is None:
            return False
        row.status = status
        s.commit()
    return True
