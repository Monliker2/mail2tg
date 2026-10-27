"""Regression: attachment buffers must be `bytes`, never `BytesIO`.

Bug history: every attachment delivery failed with
    TypeError: a bytes-like object is required, not '_io.BytesIO'
because `BufferedInputFile(io.BytesIO(payload), ...)` wrapped bytes in a
stream.  aiogram 3.x `BufferedInputFile` wants `bytes` (its `.data` is then
`bytes`); a `BytesIO` buffer breaks at upload time for real mail.

These tests call the actual production call sites (app.main._send_file and
app.bot.handlers_extras._send_eml) through a fake bot that asserts the
sent buffer is `bytes`.
"""
from __future__ import annotations

import asyncio

from aiogram.types import BufferedInputFile


def _fake_bot(sink: dict):
    """Returns an object with a `send_document` method that records the buffer type."""

    class FakeBot:
        async def send_document(self, chat_id, *, document, **kw):
            sink["data"] = document.data
            sink["filename"] = document.filename
            sink["chat_id"] = chat_id
            return True

    return FakeBot()


def test_send_file_sends_bytes_not_bytesio() -> None:
    from app.main import _send_file

    sink: dict = {}
    bot = _fake_bot(sink)
    payload = b"A" * 237 * 1024  # ~ the 237 KB file that failed before
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_send_file(bot, 601721138, "logo.png", payload))
    finally:
        loop.close()
    assert isinstance(sink.get("data"), bytes), (
        f"_send_file must hand aiogram raw bytes, got {type(sink.get('data')).__name__}"
    )
    assert sink.get("data") == payload
    assert sink.get("filename") == "logo.png"


def test_send_eml_sends_bytes_not_bytesio() -> None:
    from app.bot.handlers_extras import _send_eml
    from app.bot import runtime

    # _send_eml looks up `runtime.app.bot` — patch the runtime so our fake
    # bot is what gets called without booting a real Bot (no network).
    real_app = runtime.app
    sink: dict = {}

    class FakeMsg:
        class chat:
            id = 777

    fake_message = FakeMsg()
    fake_rec = type("Rec", (), {"id": 999, "subject": "Test Subject / fwd"})()

    # Swap runtime.app with our fake bot.
    class App:
        pass
    app_stub = App()
    app_stub.bot = _fake_bot(sink)
    runtime.app = app_stub
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(_send_eml(fake_message, fake_rec, b"eml-bytes"))
        finally:
            loop.close()
    finally:
        runtime.app = real_app

    assert isinstance(sink.get("data"), bytes), (
        f"_send_eml must hand aiogram raw bytes, got {type(sink.get('data')).__name__}"
    )
    assert sink.get("data") == b"eml-bytes"
