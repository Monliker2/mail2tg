"""Real SMTP -> IMAP -> application delivery, without Telegram network calls."""
import asyncio
import os
import smtplib
import time
from email.message import EmailMessage
from uuid import uuid4

import pytest

from app.bot.bot import ensure_user
from app.crypto import encrypt_secret
from app.db.models import Delivered, Mailbox, Route
from app.delivery.deliver import deliver_message
from app.imap.manager import ImapAccount, fetch_new_messages, highest_uid, test_connection as imap_login
from sqlalchemy import select
from types import SimpleNamespace
from unittest.mock import AsyncMock
from app.bot.handlers import wiz_password, admin_decide

pytestmark = pytest.mark.integration

HOST = os.environ.get("MAIL_TEST_HOST", "")
SMTP_PORT = int(os.environ.get("MAIL_TEST_SMTP_PORT", "3025"))
IMAP_PORT = int(os.environ.get("MAIL_TEST_IMAP_PORT", "3143"))
USER = os.environ.get("MAIL_TEST_USER", "recipient@localhost")
PASSWORD = os.environ.get("MAIL_TEST_PASSWORD", "password")


def wait_for_mail(account, previous_uid, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        items = fetch_new_messages(account, previous_uid)
        if items:
            return items
        time.sleep(0.5)
    raise AssertionError("SMTP message never arrived in IMAP INBOX")


@pytest.mark.asyncio
async def test_registration_smtp_imap_delivery_and_dedup(test_db):
    if not HOST:
        pytest.skip("Run using: docker compose -f docker-compose.test.yml up --build --exit-code-from tests")
    # Wait for the SMTP/IMAP fixture to start without relying on tools inside its image.
    for _ in range(60):
        try:
            await asyncio.to_thread(imap_login, HOST, IMAP_PORT, False, USER, PASSWORD)
            break
        except Exception:
            await asyncio.sleep(0.5)
    else:
        pytest.fail("GreenMail IMAP service did not become ready")

    # Actual onboarding wizard: registration -> validate IMAP -> pending -> approval.
    await ensure_user(98765001)
    state = SimpleNamespace(
        get_data=AsyncMock(return_value={
            "host": HOST, "port": IMAP_PORT, "use_ssl": False,
            "imap_user": USER,
        }),
        clear=AsyncMock(),
    )
    message = SimpleNamespace(
        text=PASSWORD,
        from_user=SimpleNamespace(id=98765001),
        chat=SimpleNamespace(type="private", id=98765001),
        answer=AsyncMock(),
    )
    await wiz_password(message, state)
    async with test_db() as db:
        rows = (await db.execute(select(Mailbox).where(Mailbox.user_id == 98765001))).scalars().all()
        assert len(rows) == 1, [call.args for call in message.answer.await_args_list]
        mb = rows[0]
        mailbox_id = mb.id
        current_uid = mb.last_seen_uid
        assert mb.status == "pending"
        route = (await db.execute(select(Route).where(Route.mailbox_id == mailbox_id))).scalar_one()
        assert route.chat_id == 98765001
    approved, reason = await admin_decide(mb_id=mailbox_id, approve=True)
    assert approved, reason
    account = ImapAccount(mailbox_id, "INBOX", HOST, IMAP_PORT, False, USER, PASSWORD)

    subject = "mail2tg-" + uuid4().hex
    msg = EmailMessage()
    msg["From"] = USER
    msg["To"] = USER
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{uuid4().hex}@localhost>"
    msg.set_content("Test integration delivery body")
    with smtplib.SMTP(HOST, SMTP_PORT, timeout=10) as smtp:
        smtp.send_message(msg)

    items = await asyncio.to_thread(wait_for_mail, account, current_uid)
    selected = [item for item in items if subject.encode() in item.raw]
    assert selected, f"Didn't find {subject} in new IMAP mail"
    item = selected[0]
    sent_text = []
    sent_files = []

    async def text_sender(chat_id, text, *args, **kwargs):
        sent_text.append((chat_id, text))

    async def file_sender(chat_id, filename, data, **kwargs):
        sent_files.append((chat_id, filename, data))

    report = await deliver_message(mailbox_id, item.uid, item.raw,
                                   text_sender=text_sender, file_sender=file_sender)
    assert report.delivered == 1, report.errors
    assert any(subject in text for _, text in sent_text)
    assert any("Test integration delivery body" in text for _, text in sent_text)
    report2 = await deliver_message(mailbox_id, item.uid, item.raw,
                                    text_sender=text_sender, file_sender=file_sender)
    assert report2.duplicate
    async with test_db() as db:
        ledger = (await db.execute(select(Delivered).where(Delivered.mailbox_id == mailbox_id))).scalars().all()
        assert len(ledger) == 1
        assert ledger[0].status == "delivered"


@pytest.mark.asyncio
async def test_smtp_reply_arrives_in_test_imap():
    """The application's real SMTP reply transport must deliver to GreenMail."""
    if not HOST:
        pytest.skip("Run using the dedicated test Docker Compose stack")
    from app.outbox.smtp import SmtpAccount, send_reply

    account = ImapAccount(0, "INBOX", HOST, IMAP_PORT, False, USER, PASSWORD)
    for _ in range(60):
        try:
            uid = await asyncio.to_thread(highest_uid, account)
            break
        except Exception:
            await asyncio.sleep(0.5)
    else:
        pytest.fail("GreenMail IMAP service did not become ready")

    subject = "SMTP reply test " + uuid4().hex
    smtp_account = SmtpAccount(host=HOST, port=SMTP_PORT, use_ssl=False,
                               starttls=False, user=USER, password=PASSWORD,
                               from_addr=USER)
    mid = await asyncio.to_thread(send_reply, smtp_account, USER,
                                  "Reply text from Telegram", subject=subject,
                                  in_reply_to="<original@localhost>")
    assert mid.startswith("<")
    received = await asyncio.to_thread(wait_for_mail, account, uid)
    matched = [x for x in received if subject.encode() in x.raw]
    assert matched, "SMTP reply not received via IMAP"
    assert b"In-Reply-To: <original@localhost>" in matched[0].raw
    assert b"Reply text from Telegram" in matched[0].raw
