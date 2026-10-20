"""Admin auth + crypto roundtrip (no web server needed)."""
from __future__ import annotations

from app.admin.auth import make_session_cookie, read_session, verify_password_login


def verify_password_ok():
    # env fixture sets admin/secret; but this module reads via get_settings
    # which is lru_cached & env-driven at import time. We call directly.
    import os
    os.environ.setdefault("ADMIN_USER", "admin")
    os.environ.setdefault("ADMIN_PASSWORD", "secret")
    from app.config import get_settings
    get_settings.cache_clear()
    assert verify_password_login("admin", "secret") is True
    assert verify_password_login("admin", "wrong") is False
    assert verify_password_login("nope", "secret") is False


def test_cookie_roundtrip():
    import os

    from app.config import get_settings
    os.environ.setdefault("ADMIN_COOKIE_SECRET", "s" * 64)
    get_settings.cache_clear()
    c = make_session_cookie("admin")
    assert read_session(c) == "admin"
    assert read_session("garbage") is None
    assert read_session(None) is None


def test_crypto_roundtrip(env):
    from app.crypto import decrypt_secret, decrypt_secret_safe, encrypt_secret
    token = encrypt_secret("hunter2")
    assert decrypt_secret(token) == "hunter2"
    assert decrypt_secret_safe("not-a-valid-token") is None
    assert decrypt_secret_safe(token) == "hunter2"
