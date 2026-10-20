"""IMAP package: connection manager + worker pool."""
from app.imap.manager import (
    ImapAccount,
    ImapAuthError,
    ImapConnError,
    fetch_new_messages,
    highest_uid,
    test_connection,
)
from app.imap.worker import MailboxWorker, WorkerPool

__all__ = [
    "ImapAccount",
    "ImapAuthError",
    "ImapConnError",
    "MailboxWorker",
    "WorkerPool",
    "fetch_new_messages",
    "highest_uid",
    "test_connection",
]
