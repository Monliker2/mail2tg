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


def test_rfc2047_encoded_headers_decoded() -> None:
    raw = (
        b"Subject: =?utf-8?q?NetAlertX_Report?=\r\n"
        b"From: =?utf-8?q?NetAlertX?= <netalertx@mail.internal>\r\n"
        b"Date: Mon, 09 Feb 2026 11:23:52 +0000\r\n"
        b"Content-Type: text/plain\r\n\r\nbody"
    )
    f = format_email(raw)
    assert f.subject == "NetAlertX Report", f.subject
    assert f.from_addr == "NetAlertX <netalertx@mail.internal>", f.from_addr
    assert "=?" not in f.subject and "=?" not in f.from_addr


def test_koi8r_and_kyiv_subject() -> None:
    import base64

    subject_cyr = "Тест письма".encode("koi8-r")
    header = "=?koi8-r?B?" + base64.b64encode(subject_cyr).decode() + "?="
    raw = ("Subject: " + header + "\r\nFrom: a@x\r\n\r\nbody").encode("ascii")
    f = format_email(raw)
    assert f.subject == "Тест письма", f.subject


def test_body_charset_koi8r_no_declared() -> None:
    """Body in KOI8-R without a charset header must decode cleanly."""
    body = "Пистер Владислав Николаевич\nТестовый контур".encode("koi8-r")
    raw = b"From: a@x\r\nSubject: t\r\nContent-Type: text/plain\r\n\r\n" + body
    f = format_email(raw)
    assert "Пистер Владислав Николаевич" in f.body, f.body
    assert "Тестовый контур" in f.body, f.body


def test_body_charset_cp1251_no_declared() -> None:
    body = "Светлое место\nТестовый контур".encode("cp1251")
    raw = b"From: a@x\r\nSubject: t\r\nContent-Type: text/plain\r\n\r\n" + body
    f = format_email(raw)
    assert "Светлое место" in f.body, f.body
    assert "Тестовый контур" in f.body, f.body


def test_body_charset_utf8_no_declared() -> None:
    """Valid UTF-8 with no declared charset must decode as utf-8, not koi8/cp1251."""
    body = "Привет, мир\nТестовый контур".encode("utf-8")
    raw = b"From: a@x\r\nSubject: t\r\nContent-Type: text/plain\r\n\r\n" + body
    f = format_email(raw)
    assert "Привет, мир" in f.body, f.body
    assert "Тестовый контур" in f.body, f.body


def test_body_charset_declared_is_respected() -> None:
    """A declared charset that decodes the bytes is used verbatim."""
    body = "Заявленный charset".encode("cp1251")
    raw = (
        b"From: a@x\r\nSubject: t\r\n"
        b"Content-Type: text/plain; charset=windows-1251\r\n\r\n"
        + body
    )
    f = format_email(raw)
    assert "Заявленный charset" in f.body, f.body


def test_forwarding_chain_multi_hop() -> None:
    """A forwarded/bounced mail (author -> mid -> final) is reconstructed in order.

    Received headers stack newest-on-top in real mail: the LAST header line is
    the EARLIEST hop.  Chain must read author (oldest sender) -> ... -> final
    (newest recipient).
    """
    raw = (
        b"From: Author <author@gmail.com>\r\n"
        b"To: final@dest.ru\r\n"
        b"X-Yandex-Fwd: 2\r\n"
        b"Subject: fwd\r\n"
        b"Date: Thu, 22 Oct 2026 17:49:27 +0300\r\n"
        # newest hop first (as in real Received header order)
        b"Received: from relay-x for <final@dest.ru>; Thu, 22 Oct 2026 17:49:56 +0300\r\n"
        b"Received: from relay-y for <mid@yandex.ru>; Thu, 22 Oct 2026 17:49:51 +0300\r\n"
        b"Received: from gmail-x for <author@gmail.com>; Thu, 22 Oct 2026 17:49:27 +0300\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"body\r\n"
    )
    f = format_email(raw)
    assert (
        f.forwarding
        == "author@gmail.com → mid@yandex.ru → final@dest.ru"
    ), f.forwarding


def test_forwarding_direct_mail_shows_nothing() -> None:
    """author -> single recipient is direct mail, NOT a forward."""
    f = format_email(PLAIN)
    assert f.forwarding == ""


def test_forwarding_case_and_repeats_deduped() -> None:
    raw = (
        b"From: a@x\r\n"
        b"Received: from 1 for <final@Dest.RU>; t\r\n"
        b"Received: from 2 for <FINAL@dest.ru>; t\r\n"
        b"Received: from 3 for <mid@hop>; t\r\n"
        b"body"
    )
    f = format_email(raw)
    assert f.forwarding.count("final@dest.ru") == 1, f.forwarding
    assert f.forwarding == "a@x → mid@hop → final@dest.ru", f.forwarding
