from app.admin.auth import make_session_cookie, read_session, verify_password_login


def test_login_and_signed_cookie(monkeypatch):
    from app.config import get_settings
    monkeypatch.setenv("ADMIN_USER", "test-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "password-for-testing-only")
    monkeypatch.setenv("ADMIN_COOKIE_SECRET", "very-long-secret-for-test-session-cookies")
    get_settings.cache_clear()
    try:
        assert verify_password_login("test-admin", "password-for-testing-only")
        assert not verify_password_login("test-admin", "wrong-password")
        cookie = make_session_cookie("test-admin")
        assert read_session(cookie) == "test-admin"
        assert read_session(cookie + "invalid") is None
    finally:
        get_settings.cache_clear()
