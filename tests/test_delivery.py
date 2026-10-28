"""Delivery pipeline tests (shared-async-loop; real DB, fake senders)."""
from __future__ import annotations

from app.crypto import encrypt_secret
from app.db.database import session_scope
from app.db.models import Mailbox, Route, User
from app.delivery import deliver_message
from tests.conftest import run_async

PLAIN_MAIL = (
    b"From: Alice <alice@example.com>\r\n"
    b"Subject: Hi there\r\n"
    b"Date: Mon, 12 Jan 2026 12:00:00 +0300\r\n"
    b"Message-ID: <abc-123-example-com-1001>\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n"
    b"\r\n"
    b"Hello world.\r\n"
)


async def _make(tg: int, chat: int) -> int:
    async with session_scope() as s:
        if (await s.get(User, tg)) is None:
            s.add(User(tg_id=tg, per_user_max_mailboxes=9))
            await s.flush()
        mb = Mailbox(
            user_id=tg, name="t", host="imap.example.com", port=993,
            use_ssl=True, folder="INBOX", imap_user="me@example.com",
            pass_encrypted=encrypt_secret("secret"), status="active",
        )
        s.add(mb)
        await s.flush()
        s.add(Route(mailbox_id=mb.id, chat_id=chat, label="test"))
        await s.flush()
        return mb.id


def _senders(cap: dict):
    async def text_sender(chat_id, text, reply_markup=None):
        cap.setdefault("text", []).append((chat_id, text, reply_markup))
        if cap.get("fail_text"):
            raise RuntimeError("text failed")

    async def file_sender(chat_id, filename, payload):
        cap.setdefault("files", []).append((chat_id, filename, payload))
        if cap.get("fail_files"):
            raise RuntimeError("file failed")

    return text_sender, file_sender


def test_deliver_plain_to_route(env) -> None:
    async def run():
        mid = await _make(2001, 999)
        cap: dict = {}
        ts, fs = _senders(cap)
        rep = await deliver_message(mid, 1, PLAIN_MAIL, text_sender=ts, file_sender=fs)
        return mid, rep, cap

    _mid, rep, cap = run_async(run())
    assert rep.delivered == 1, rep
    assert any("Hi there" in t for _, t, _ in cap.get("text", []))
    assert cap.get("text")


def test_deliver_oversize_skips(env) -> None:
    async def run():
        mid = await _make(2002, 999)
        big = (
            b"From: x@x\r\nSubject: big\r\n"
            b"Message-ID: <big-2002>\r\n\r\n" + b"A" * (60 * 1024 * 1024)
        )
        cap: dict = {}
        ts, fs = _senders(cap)
        rep = await deliver_message(mid, 2, big, text_sender=ts, file_sender=fs)
        return rep, cap

    rep, cap = run_async(run())
    assert rep.skipped_oversize is True
    assert rep.delivered == 0
    joined = " ".join(t for _, t, _ in cap.get("text", []))
    assert ("пропущено" in joined) or ("слишком большое" in joined)


def test_deliver_plain_single_message(env) -> None:
    """Header + short body must fit in ONE text message (not two)."""
    async def run():
        mid = await _make(2004, 999)
        cap: dict = {}
        ts, fs = _senders(cap)
        rep = await deliver_message(mid, 1, PLAIN_MAIL, text_sender=ts, file_sender=fs)
        return rep, cap

    rep, cap = run_async(run())
    assert rep.delivered == 1, rep
    texts = [t for _, t, _ in cap.get("text", [])]
    assert len(texts) == 1, f"expected exactly 1 text message, got {len(texts)}: {texts!r}"
    assert "Hi there" in texts[0] and "Hello world." in texts[0]
    assert "от: " in texts[0]
    # inline-reply tag: hidden record marker in the text
    import re as _re

    m = _re.search(r"mail2tg:(\d+)", texts[0])
    assert m is not None, f"no inline-reply tag in {texts[0]!r}"
    # first message carries the «Исходник» action button (reply is by swipe-left)
    _, _, kb = cap["text"][0]
    assert kb is not None, "first message must carry action buttons"
    labels = {b.text for row in kb.inline_keyboard for b in row}
    assert "📄 Исходник" in labels, f"labels: {labels}"
    assert not any("Отв" in lab for lab in labels), f"no reply button expected: {labels}"
    # buttons attach to EXACTLY one message (the header+body one)
    kb_msgs = [mk is not None for _, _, mk in cap["text"]]
    assert kb_msgs == [True], f"button layout: {kb_msgs}"


def test_dedup_same_message_id(env) -> None:
    async def run():
        mid = await _make(2003, 999)
        mail = (
            b"From: d@x\r\nSubject: dup\r\n"
            b"Message-ID: <dup-2003>\r\n"
            b"Content-Type: text/plain\r\n\r\nhi\r\n"
        )
        cap1: dict = {}
        cap2: dict = {}
        t1, f1 = _senders(cap1)
        t2, f2 = _senders(cap2)
        r1 = await deliver_message(mid, 1, mail, text_sender=t1, file_sender=f1)
        r2 = await deliver_message(mid, 1, mail, text_sender=t2, file_sender=f2)
        return r1, r2

    r1, r2 = run_async(run())
    assert r1.duplicate is False
    assert r2.duplicate is True
    assert r2.delivered == 0
