"""Unit tests for the mail formatter + chunker (pure Python, no network)."""
from __future__ import annotations

from app.mail.format import (
    display_attachment_lines,
    format_email,
    message_id_or_hash,
    split_into_chunks,
)

PLAIN = b"""From: A <a@x.ru>
To: b@y.ru
Subject: Hello
Date: Mon, 12 Jan 2026 12:00:00 +0300
Content-Type: text/plain; charset=utf-8

Line one.
Line two."""


def test_plain_body() -> None:
    f = format_email(PLAIN)
    assert f.from_addr.startswith("A")
    assert f.subject == "Hello"
    assert "Line one" in f.body
    assert f.attachments == []


def test_html_to_md() -> None:
    raw = (
        b"From: x@x.ru\r\nSubject: H\r\n"
        b"Content-Type: text/html\r\n\r\n"
        b"<html><body><h1>Title</h1><p>Hello <b>world</b></p></body></html>"
    )
    f = format_email(raw)
    assert "Title" in f.body
    assert "world" in f.body
    assert f.html_body.startswith("<html>")
    assert "Hello" in f.body


def test_multipart_prefers_text() -> None:
    raw = b"""From: m@x.ru
Subject: multi
MIME-Version: 1.0
Content-Type: multipart/alternative; boundary="bnd"

--bnd
Content-Type: text/plain

plain wins
--bnd
Content-Type: text/html

<html><body><p>html</p></body></html>
--bnd--
"""
    f = format_email(raw)
    assert "plain wins" in f.body
    assert f.html_body and "<html>" in f.html_body


def test_attachment_captured() -> None:
    import base64

    data64 = base64.b64encode(b"hello attachment").decode()
    raw = (
        b"From: a@x.ru\r\nSubject: attach\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/mixed; boundary="b"\r\n\r\n--b\r\n'
        b"Content-Type: text/plain\r\n\r\nbody\r\n\r\n--b\r\n"
        b'Content-Type: text/plain; name="file.txt"\r\n'
        b"Content-Disposition: attachment; filename=\"file.txt\"\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        + data64.encode() +
        b"\r\n--b--\r\n"
    )
    f = format_email(raw)
    assert len(f.attachments) == 1
    assert f.attachments[0].filename == "file.txt"
    assert f.attachments[0].payload == b"hello attachment"


def test_split_chunks_long_body() -> None:
    long = ("word " * 3000).strip()
    chunks = split_into_chunks(long, 4000)
    assert all(len(c) <= 4000 for c in chunks)
    assert "".join(c.replace(" ", "") for c in chunks)  # not empty


def test_message_id_or_hash_deterministic() -> None:
    f = format_email(PLAIN)
    a = message_id_or_hash(f)
    b = message_id_or_hash(f)
    assert a == b


def test_display_lines() -> None:
    f = format_email(PLAIN)
    assert display_attachment_lines(f) == ""
