"""Cookie-session auth for the web admin.

Single username/password from env; signed+timeboxed cookie via itsdangerous.
No user table needed — admins are the operator themselves.

Adds per-remote-IP brute-force lockout so a bad password can't be guessed
online at unbounded rate.  In-memory (resets on restart) — appropriate since
the admin UI sits behind an operator-controlled network.
"""
from __future__ import annotations

import secrets
import threading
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


# ---------------- login brute-force lockout (per remote IP) ----------------

_attempts: dict[str, list[float]] = {}          # ip -> [ts, ...]
_locks: dict[str, float] = {}                    # ip -> lock-until ts
_lock = threading.Lock()


def _ip_allowed(ip: str | None) -> tuple[bool, int]:
    """Returns (allowed, retry_after_sec)."""
    s = get_settings()
    now = time.monotonic()
    ip = ip or "unknown"
    with _lock:
        for k in list(_locks.keys()):
            if now >= _locks[k]:
                _locks.pop(k, None)
        if ip in _locks:
            return False, max(0, int(_locks[ip] - now))
        win = [t for t in _attempts.get(ip, []) if now - t < s.LOGIN_LOCK_SECONDS]
        if len(win) >= max(1, s.LOGIN_MAX_ATTEMPTS):
            _locks[ip] = now + s.LOGIN_LOCK_SECONDS
            _attempts[ip] = []
            return False, s.LOGIN_LOCK_SECONDS
        return True, 0


def record_login_attempt(ip: str | None) -> None:
    """Called ONLY on a failed login (do NOT also call on success — success
    is signalled via ``note_success`` which clears the window)."""
    now = time.monotonic()
    ip = ip or "unknown"
    with _lock:
        _attempts.setdefault(ip, []).append(now)


def note_success(ip: str | None) -> None:
    ip = ip or "unknown"
    with _lock:
        _attempts.pop(ip, None)
        _locks.pop(ip, None)

