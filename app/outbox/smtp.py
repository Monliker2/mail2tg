"""SMTP sending — plain, blocking (smtplib). Call via run_in_executor.

- Raises typed Smtp* errors; the reply handler maps them to user-facing text.
- One connection per send. Port 465 → implicit SSL; other ports: plain and,
  if the mailbox asked for it, attempt STARTTLS (fall back if unsupported).
"""
from __future__ import annotations

import logging
import socket
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

log = logging.getLogger(__name__)


class SmtpConfigError(Exception):
    """Mailbox has no SMTP host/credentials configured."""


class SmtpAuthError(Exception):
    """Server rejected the credentials."""


class SmtpSendError(Exception):
    """Transport / protocol failure (DNS, TLS, refused, DATA rejected)."""


@dataclass(frozen=True)
class SmtpAccount:
    host: str
    port: int           # 465 → SSL; 587 → STARTTLS recommended
    use_ssl: bool       # implicit SSL (port 465 style)
    starttls: bool      # try STARTTLS when not use_ssl
    user: str
    password: str
    from_addr: str


def send_reply(
    account: SmtpAccount,
    to_addr: str,
    body_text: str,
    *,
    reference_id: str = "",
    in_reply_to: str | None = None,
    subject: str = "",
    timeout: int = 20,
) -> str:
    """Send a UTF-8 plain-text reply. Returns the Message-ID just sent.

    Blocking (DNS + SMTP I/O) — run in an executor from async code.
    """
    if not account.host or not account.user or not account.password:
        raise SmtpConfigError("ящик не сконфигурирован для исходящей почты (SMTP не задан)")
    if not to_addr:
        raise SmtpConfigError("не указан адрес получателя")

    msg = EmailMessage()
    msg["From"] = account.from_addr or account.user
    msg["To"] = to_addr
    if subject:
        msg["Subject"] = subject if subject.lower().startswith("re:") else "Re: " + subject
    else:
        msg["Subject"] = "Re: (ответ из Telegram)"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    refs = reference_id + (f" {in_reply_to}" if reference_id and in_reply_to and reference_id != in_reply_to else "")
    if refs:
        msg["References"] = refs
    msg["Message-ID"] = make_msgid(domain=account.host.split(":")[0])
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(body_text, subtype="plain", charset="utf-8")

    try:
        if account.use_ssl:
            conn = smtplib.SMTP_SSL(account.host, account.port, timeout=timeout)
        else:
            conn = smtplib.SMTP(account.host, account.port, timeout=timeout)
    except (socket.gaierror, socket.timeout, socket.error, OSError) as e:
        raise SmtpSendError(f"соединение: {e}") from e

    try:
        conn.ehlo()
        if not account.use_ssl and account.starttls:
            try:
                conn.starttls()
                conn.ehlo()
            except smtplib.SMTPException as e:
                log.debug("STARTTLS unavailable on %s, continuing plain: %s", account.host, e)
        try:
            conn.login(account.user, account.password)
        except smtplib.SMTPAuthenticationError as e:
            raise SmtpAuthError(str(e)) from e
        try:
            conn.send_message(msg)
        except smtplib.SMTPException as e:
            raise SmtpSendError(str(e)) from e
    finally:
        try:
            conn.quit()
        except Exception:  # noqa: BLE001 — best-effort on a dead connection
            pass
    return msg["Message-ID"] or ""
