"""SSRF guard (app.security.mailhost)."""
import socket
from unittest import mock

import pytest

from app.security import mailhost as mh
from app.security.mailhost import MailHostNotAllowed

_RESOLVE = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.5", 993))]


def _settings(allowlist: str):
    m = mock.Mock()
    m.MAIL_HOST_ALLOWLIST = allowlist
    return m


def test_no_allowlist_allows_public_host(monkeypatch):
    monkeypatch.setattr(mh, "get_settings", lambda: _settings(""))
    monkeypatch.setattr(mh.socket, "getaddrinfo", lambda *a, **k: _RESOLVE)
    mh.check_mail_host("mail.example.com", 993)  # no raise


def test_no_allowlist_allows_internal_host(monkeypatch):
    # Single-operator default: local/self-hosted servers (RFC1918) must work.
    monkeypatch.setattr(mh, "get_settings", lambda: _settings(""))
    monkeypatch.setattr(mh.socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.10", 993))])
    mh.check_mail_host("mail.local.lan", 993)


def test_allowlist_name_match(monkeypatch):
    monkeypatch.setattr(mh, "get_settings", lambda: _settings("mail.example.com"))
    monkeypatch.setattr(mh.socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 993))])
    mh.check_mail_host("mail.example.com", 993)


def test_allowlist_cidr_match(monkeypatch):
    monkeypatch.setattr(mh, "get_settings", lambda: _settings("192.168.1.0/24"))
    monkeypatch.setattr(mh.socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.50", 993))])
    mh.check_mail_host("mail.internal", 993)


def test_allowlist_rejects_other_host(monkeypatch):
    monkeypatch.setattr(mh, "get_settings", lambda: _settings("mail.example.com"))
    monkeypatch.setattr(mh.socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.99", 993))])
    with pytest.raises(MailHostNotAllowed):
        mh.check_mail_host("mail.evil.example", 993)


def test_allowlist_multirecord_rebinding(monkeypatch):
    # One record inside the entry, one outside → all must match → reject.
    monkeypatch.setattr(mh, "get_settings", lambda: _settings("192.168.1.0/24"))
    monkeypatch.setattr(mh.socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.50", 993)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.9.9.9", 993))])
    with pytest.raises(MailHostNotAllowed):
        mh.check_mail_host("mail.multi.example", 993)


def test_dns_failure_raises(monkeypatch):
    monkeypatch.setattr(mh, "get_settings", lambda: _settings("example.com"))
    def bad(*a, **k):
        raise socket.gaierror("nope")
    monkeypatch.setattr(mh.socket, "getaddrinfo", bad)
    with pytest.raises(MailHostNotAllowed):
        mh.check_mail_host("unresolvable.test", 993)


def test_empty_host_rejected(monkeypatch):
    monkeypatch.setattr(mh, "get_settings", lambda: _settings("example.com"))
    monkeypatch.setattr(mh.socket, "getaddrinfo", lambda *a, **k: _RESOLVE)
    with pytest.raises(MailHostNotAllowed):
        mh.check_mail_host("  ", 993)

