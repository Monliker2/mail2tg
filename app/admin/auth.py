"""Cookie-session auth for the web admin.

Single username/password from env; signed+timeboxed cookie via itsdangerous.
No user table needed — admins are the operator themselves.
"""
from __future__ import annotations

import secrets
import time

from itsdangerous import BadSignature, URLSafeTimedSerializer

from app.config import get_settings

COOKIE_NAME = "m2tg_admin"
COOKIE_MAX_AGE = 12 * 3600  # 12h


def _serializer() -> URLSafeTimedSerializer:
    s = get_settings()
    return URLSafeTimedSerializer(s.ADMIN_COOKIE_SECRET, salt="m2tg.admin.session")


def verify_password_login(username: str, password: str) -> bool:
    s = get_settings()
    if not (username and password):
        return False
    ok_user = secrets.compare_digest(username, s.ADMIN_USER)
    ok_pw = secrets.compare_digest(password, s.ADMIN_PASSWORD)
    if not (ok_user and ok_pw):
        # constant-time-ish: still compare second to reduce timing skew
        secrets.compare_digest(username, password)
        return False
    return True


def make_session_cookie(username: str) -> str:
    payload = {"u": username, "t": int(time.time())}
    return _serializer().dumps(payload)


def read_session(cookie: str | None) -> str | None:
    """Returns username if the cookie is valid & fresh, else None."""
    if not cookie:
        return None
    try:
        data = _serializer().loads(cookie, max_age=COOKIE_MAX_AGE)
        u = data.get("u")
        return str(u) if u else None
    except BadSignature:
        return None
