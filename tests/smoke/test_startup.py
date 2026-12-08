"""Fast, offline smoke checks against the real ASGI application lifespan."""

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import create_app

pytestmark = pytest.mark.smoke


@pytest.fixture
def client(monkeypatch, tmp_path):
    # Never use the production SQLite, Telegram token, or credentials.
    monkeypatch.setenv("BOT_TOKEN", "")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "smoke.sqlite3"))
    monkeypatch.setenv("ENCRYPTION_KEY", "smoke-only-encryption-key")
    monkeypatch.setenv("ADMIN_USER", "smoke-admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "smoke-password-not-real")
    monkeypatch.setenv("ADMIN_COOKIE_SECRET", "smoke-cookie-key-not-real")
    monkeypatch.setenv("HEALTHZ_ALLOWED_IPS", "testclient,127.0.0.1,::1")
    get_settings.cache_clear()
    try:
        # Context manager executes startup/shutdown, including SQLite migration.
        with TestClient(create_app(), base_url="http://localhost") as api:
            yield api
    finally:
        get_settings.cache_clear()


def test_app_starts_and_health_endpoint_works(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert response.json()["workers"] == []


def test_login_page_available(client):
    response = client.get("/admin/login")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


def test_admin_pages_require_authentication(client):
    response = client.get("/admin/", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/admin/login"


def test_admin_login_and_logout_smoke(client):
    response = client.post(
        "/admin/login",
        data={"username": "smoke-admin", "password": "smoke-password-not-real"},
        follow_redirects=False,
    )
    assert response.status_code == 302
    assert response.headers["location"] == "/admin/"
    assert client.get("/admin/").status_code == 200
    response = client.post("/admin/logout", follow_redirects=False)
    assert response.status_code == 302
    assert client.get("/admin/", follow_redirects=False).status_code == 302


def test_bad_admin_password_does_not_grant_access(client):
    response = client.post(
        "/admin/login",
        data={"username": "smoke-admin", "password": "not-the-password"},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert client.get("/admin/", follow_redirects=False).status_code == 302


def test_health_endpoint_denies_unlisted_remote_ip(client):
    response = client.get("/healthz", headers={"X-Forwarded-For": "203.0.113.42"})
    assert response.status_code == 403
