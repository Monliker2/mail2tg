"""IMAP connection management (blocking, thread-safe).

All functions here are blocking — call them via run_in_executor from async
code. imapclient is synchronous on purpose.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from imaplib import IMAP4

from imapclient import IMAPClient

from app.config import get_settings

log = logging.getLogger(__name__)


class ImapAuthError(Exception):
    """Raised when IMAP authentication fails (bad credentials)."""


class ImapConnError(Exception):
    """Raised on transport-level failures (DNS, TLS, refused)."""


class ImapFolderError(Exception):
    """The server rejected selection of one folder (missing or inaccessible)."""


def _select_folder(client: IMAPClient, folder: str) -> None:
    try:
        client.select_folder(folder, readonly=True)
    except (IMAP4.abort, OSError) as exc:
        raise ImapConnError(str(exc)) from exc
    except IMAP4.error as exc:
        raise ImapFolderError(f"{folder}: {exc}") from exc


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
        _select_folder(client, account.folder)
    finally:
        _safe_logout(client)


def highest_uid_for(
    host: str, port: int, use_ssl: bool, user: str, password: str,
    folder: str = "INBOX", timeout: int | None = None,
) -> int:
    """Highest UID in *folder* (0 on empty/missing). Used to watermark
    onboarding so only NEW mail is delivered, not the whole backlog.
    Raises Imap*Error on auth/transport failure."""
    account = ImapAccount(
        id=0, folder=folder, host=host, port=port,
        use_ssl=use_ssl, user=user, password=password,
    )
    return highest_uid(account)


@dataclass
class FetchItem:
    """One fetched message.

    ``raw`` is the full message bytes — *except* when ``oversize`` is True,
    in which case it holds ONLY the small header block (enough to build a
    "too big, skipped" notice) and ``size`` is the real RFC822.SIZE.  This is
    the OOM guard: a body larger than the cap is never loaded into memory.
    """

    uid: int
    raw: bytes
    oversize: bool
    size: int
    folder: str | None = None


def _envelope_headers(account: ImapAccount, uid: str) -> bytes:
    """Fetch a tiny header slice (Subject/From/Date/Message-ID) for a notice.

    Never raises; returns b"" on any failure.
    """
    client = account.connect()
    try:
        _select_folder(client, account.folder)
        res = client.fetch(str(uid), ["BODY.PEEK[HEADER.FIELDS (Subject From Date Message-ID)]"])
        item = res.get(int(uid)) or res.get(str(uid)) or {}
        for key in (
            b"BODY[HEADER.FIELDS (Subject From Date Message-ID)]",
            "BODY[HEADER.FIELDS (Subject From Date Message-ID)]",
            b"BODY.PEEK[HEADER.FIELDS (Subject From Date Message-ID)]",
            "BODY.PEEK[HEADER.FIELDS (Subject From Date Message-ID)]",
        ):
            if key in item and isinstance(item[key], bytes) and item[key]:
                return item[key]
        return b""
    except Exception:  # noqa: BLE001 — a failed header read is not fatal
        log.warning("envelope header fetch failed for uid %s", uid)
        return b""
    finally:
        _safe_logout(client)


def fetch_new_messages(
    account: ImapAccount, since_uid: int
) -> list[FetchItem]:
    """Fetch new messages (UID > since_uid, ascending) — size-guarded.

    OOM guard: before loading each body we read its RFC822.SIZE. Bodies larger
    than ``min(MAX_MAIL_BYTE_CAP, ATTACHMENT_MAX_BYTES)`` come back as
    ``oversize`` items carrying only a small header (never the full bytes) —
    anything above the attachment limit would be rejected downstream anyway.
    Batch size is capped by
    ``MAX_BATCH_BYTES`` and ``MAX_BATCH_MESSAGES`` so a backlog can't pile N
    large bodies into RAM in one cycle; the remainder waits for the next cycle.
    """
    s = get_settings()
    # Effective load cap: anything above the Telegram attachment limit will be
    # rejected by the oversize guard anyway, so there is no reason to load it
    # into memory.  Use the smaller of the hard OOM cap and the attachment
    # limit — bodies bigger than the attachment limit come back as `oversize`.
    load_cap = min(s.MAX_MAIL_BYTE_CAP, s.ATTACHMENT_MAX_BYTES)
    batch_bytes = s.MAX_BATCH_BYTES
    batch_msgs = s.MAX_BATCH_MESSAGES

    client = account.connect()
    try:
        _select_folder(client, account.folder)
        client.use_uid = True
        uid_criteria = f"{since_uid + 1}:*" if since_uid > 0 else "1:*"
        # N:* may include the last message even when N exceeds its UID.
        uids = sorted({int(u) for u in client.search(["UID", uid_criteria])
                       if int(u) > since_uid})

        out: list[FetchItem] = []
        running = 0
        for uid in uids:
            # Hard cap on messages read this cycle (backlog safety).
            if len(out) >= batch_msgs:
                break

            # RFC822.SIZE is cheap — never touch the full body yet.
            size = _uid_size(client, str(uid))
            if size and size > load_cap:
                # Over the effective cap → never load; keep only a small header
                # for the "skipped, too big" notice. The delivery path records
                # it as skipped_oversize (settled) so the watermark advances.
                out.append(
                    FetchItem(uid=uid, raw=_envelope_headers(account, str(uid)),
                              oversize=True, size=size)
                )
                continue

            # Batch byte budget: a body that won't fit is deferred to the next
            # cycle (we stop here so the watermark holds until it settles).
            # oversize items above don't count against the budget (they're tiny).
            if size and size > (batch_bytes - running):
                if out:                    # would bust the budget & we have others
                    break                   # …stop; retry next cycle
                # Otherwise it's the first item and fits within the load cap;
                # allow it to occupy the (whole) budget by itself.
                if size > batch_bytes:
                    out.append(
                        FetchItem(uid=uid, raw=_envelope_headers(account, str(uid)),
                                  oversize=True, size=size)
                    )
                    break

            res = client.fetch(str(uid), ["BODY.PEEK[]"])
            item = res.get(uid) or res.get(str(uid)) or {}
            raw = (
                item.get(b"BODY[]")
                or item.get("BODY[]")
                or item.get(b"BODY.PEEK[]")
                or item.get("BODY.PEEK[]")
                or b""
            )
            if isinstance(raw, (list, tuple)):
                raw = raw[0] if raw else b""
            if raw:
                if len(raw) > load_cap:  # defensive: should not happen (size pre-checked)
                    out.append(FetchItem(uid=uid, raw=b"", oversize=True, size=len(raw)))
                else:
                    out.append(FetchItem(uid=uid, raw=raw, oversize=False, size=len(raw)))
                    running += len(raw)
        return out
    finally:
        _safe_logout(client)


def fetch_raw_by_uid(account: ImapAccount, uid: int) -> bytes:
    """Fetch the FULL raw RFC822 message for one UID (body-peek, no flag
    changes). Blocking — call via an executor from async code.

    Returns b"" when the message is not in the folder (deleted on the
    server, or it was in another folder). Raises Imap*Error on
    auth/transport failures.
    """
    if uid <= 0:
        return b""
    client = account.connect()
    try:
        _select_folder(client, account.folder)
        client.use_uid = True
        res = client.fetch(str(uid), ["BODY.PEEK[]"])
        item = res.get(uid) or res.get(str(uid)) or {}
        raw = (
            item.get(b"BODY[]")
            or item.get("BODY[]")
            or item.get(b"BODY.PEEK[]")
            or item.get("BODY.PEEK[]")
            or b""
        )
        if isinstance(raw, (list, tuple)):
            raw = raw[0] if raw else b""
        return raw or b""
    finally:
        _safe_logout(client)


def _uid_size(client, uid: str) -> int:
    """RFC822.SIZE for one uid (0 if the server doesn't provide it)."""
    try:
        res = client.fetch(uid, ["RFC822.SIZE"])
        item = res.get(int(uid)) or res.get(uid) or {}
        val = item.get(b"RFC822.SIZE") or item.get("RFC822.SIZE")
        return int(val) if val is not None else 0
    except Exception:  # noqa: BLE001 — size unavailable
        return 0


def highest_uid(account: ImapAccount) -> int:
    """Return the highest UID in the folder (0 on empty). Blocking."""
    client = account.connect()
    try:
        _select_folder(client, account.folder)
        uids = [int(u) for u in client.search(["UID", "1:*"])]
        return max(uids) if uids else 0
    finally:
        _safe_logout(client)


def _safe_logout(client: IMAPClient) -> None:
    try:
        client.logout()
    except Exception:  # noqa: BLE001 — best-effort on a dead connection
        log.debug("IMAP logout failed (connection likely already closed)")


def list_folders(account: ImapAccount) -> list[str]:
    """Return selectable IMAP folders, preserving their server names."""
    client = account.connect()
    try:
        return sorted({name for flags, delimiter, name in client.list_folders()
                       if not any((flag.decode() if isinstance(flag, bytes) else flag).lower()
                                  == "\\noselect" for flag in flags)})
    finally:
        _safe_logout(client)
