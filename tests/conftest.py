"""Shared fixtures: isolated DB, deterministic env, session-scoped async loop.

The whole session runs DB/async code on ONE event loop inside a daemon
thread (SQLite sync engine + SQLAlchemy async engine happily coexist with it).
Test helpers run coroutines on that loop via `run_async`.
"""
from __future__ import annotations

import asyncio
import base64
import os
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class LoopThread:
    def __init__(self) -> None:
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()
        self._ready.wait(timeout=10)

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        self._loop.run_forever()

    def run(self, coro, timeout: float = 30):
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=timeout)


LT: LoopThread | None = None


def run_async(coro, timeout: float = 30):
    global LT
    if LT is None:
        LT = LoopThread()
    return LT.run(coro, timeout)


@pytest.fixture(scope="session", autouse=True)
def env(tmp_path_factory) -> Path:
    data = tmp_path_factory.mktemp("m2tg")
    os.environ["DB_PATH"] = str(data / "test.sqlite3")
    os.environ["BOT_TOKEN"] = "123:TEST"
    os.environ["ADMIN_USER"] = "admin"
    os.environ["ADMIN_PASSWORD"] = "secret"
    os.environ["ADMIN_COOKIE_SECRET"] = "unit-test-cookie-secret"
    key = base64.urlsafe_b64encode(b"m2tg-test-fernet-key-0000000000")  # 32 bytes
    os.environ["ENCRYPTION_KEY"] = key.decode()
    os.environ["APPROVAL_REQUIRED"] = "false"
    os.environ["PER_USER_MAX_MAILBOXES"] = "2"
    os.environ["GLOBAL_MAX_MAILBOXES"] = "5"
    os.environ["POLL_INTERVAL_SECONDS"] = "3600"

    from app.config import get_settings

    get_settings.cache_clear()
    import app.crypto as _c

    _c._fernet = None  # type: ignore[attr-defined]

    import app.imap._syncdb as _sd

    _sd._engine = None  # type: ignore[attr-defined]
    _sd._SFactory = None  # type: ignore[attr-defined]

    from app.db.database import init_db
    from app.db.seed import seed_defaults

    run_async(init_db())
    run_async(seed_defaults())
    yield data
