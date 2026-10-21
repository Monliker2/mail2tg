"""IMAP connection management (blocking, thread-safe).

All functions here are blocking — call them via run_in_executor from async
code. imapclient is synchronous on purpose.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from imapclient import IMAPClient

from app.config import get_settings

log = logging.getLogger(__name__)


class ImapAuthError(Exception):
    """Raised when IMAP authentication fails (bad credentials)."""


class ImapConnError(Exception):
    """Raised on transport-level failures (DNS, TLS, refused)."""


@dataclass
class ImapAccount:
    """Runtime view of a mailbox (decrypted credentials)."""

    id: int
    folder: str
    host: str
    port: int
    use_ssl: bool
    user: str
    password: str

    def connect(self, timeout: int | None = None) -> IMAPClient:
        s = get_settings()
        timeout = timeout or s.IMAP_CONNECT_TIMEOUT
        try:
            client = IMAPClient(
                self.host, port=self.port, ssl=self.use_ssl, timeout=timeout
            )
        except Exception as e:
            raise ImapConnError(str(e)) from e
        try:
            client.login(self.user, self.password)
        except Exception as e:
            msg = str(e).upper()
            if "AUTH" in msg or "LOGIN" in msg or "CREDENTIAL" in msg:
                raise ImapAuthError(str(e)) from e
            raise ImapConnError(str(e)) from e
        return client

    @classmethod
    def from_row(cls, row: object) -> ImapAccount:
        from app.crypto import decrypt_secret_safe

        pw = decrypt_secret_safe(row.pass_encrypted)  # type: ignore[attr-defined]
        if pw is None:
            raise ImapAuthError("пароль ящика нельзя расшифровать (сменили ключ)")
        return cls(
            id=row.id,  # type: ignore[attr-defined]
            folder=row.folder,  # type: ignore[attr-defined]
            host=row.host,  # type: ignore[attr-defined]
            port=row.port,  # type: ignore[attr-defined]
            use_ssl=bool(row.use_ssl),  # type: ignore[attr-defined]
            user=row.imap_user,  # type: ignore[attr-defined]
            password=pw,
        )


def test_connection(
    host: str, port: int, use_ssl: bool, user: str, password: str,
    timeout: int | None = None,
) -> None:
    """Connect + login + select folder. Raises Imap*Error on failure."""
    s = get_settings()
    timeout = timeout or s.IMAP_CONNECT_TIMEOUT
    account = ImapAccount(
        id=0, folder="INBOX", host=host, port=port,
        use_ssl=use_ssl, user=user, password=password,
    )
    client = account.connect(timeout)
    try:
        client.select_folder(account.folder, readonly=True)
    finally:
        _safe_logout(client)


def fetch_new_messages(account: ImapAccount, since_uid: int) -> list[tuple[int, bytes]]:
    """Fetch full raw messages with UID > since_uid, ascending. Blocking."""
    client = account.connect()
    try:
        client.select_folder(account.folder, readonly=True)
        uid_criteria = f"{since_uid + 1}:*" if since_uid > 0 else "1:*"
        uids = [int(u) for u in client.search("UID", uid_criteria)]
        out: list[tuple[int, bytes]] = []
        for uid in sorted(set(uids)):
            typ, data = client.fetch(str(uid), ["BODY.PEEK[]"])
            if typ != "OK":
                continue
            key = f"{uid} (UID)" if f"{uid} (UID)" in data else f"{uid}"
            parts = data.get(key) or data.get(str(uid)) or []
            raw = parts[0] if parts else b""
            if raw:
                out.append((uid, raw))
        return out
    finally:
        _safe_logout(client)


def highest_uid(account: ImapAccount) -> int:
    """Return the highest UID in the folder (0 on empty). Blocking."""
    client = account.connect()
    try:
        client.select_folder(account.folder, readonly=True)
        uids = [int(u) for u in client.search("UID", "1:*")]
        return max(uids) if uids else 0
    finally:
        _safe_logout(client)


def _safe_logout(client: IMAPClient) -> None:
    try:
        client.logout()
    except Exception:  # noqa: BLE001 — best-effort on a dead connection
        log.debug("IMAP logout failed (connection likely already closed)")
