"""Isolate each test from the production SQLite database and global engines."""
import os
import pytest

# Set before importing the application; never read the developer's .env DB path.
os.environ.setdefault("DB_PATH", "/tmp/mail2tg-pytest-initial.sqlite3")
os.environ.setdefault("ENCRYPTION_KEY", "automated-tests-only-passphrase")


@pytest.fixture
async def test_db(monkeypatch, tmp_path):
    from app.config import get_settings
    from app.db import database
    from app.imap import _syncdb
    import app.crypto as crypto

    if database._engine is not None:
        await database._engine.dispose()
    if _syncdb._engine is not None:
        _syncdb._engine.dispose()
    database._engine = None
    database._session_factory = None
    _syncdb._engine = None
    _syncdb._SFactory = None
    crypto._fernet = None
    monkeypatch.setenv("DB_PATH", str(tmp_path / "app.sqlite3"))
    monkeypatch.setenv("ENCRYPTION_KEY", "unit-test-key-for-isolated-database")
    get_settings.cache_clear()
    await database.init_db()
    try:
        yield database.get_session_factory()
    finally:
        await database._engine.dispose()
        if _syncdb._engine is not None:
            _syncdb._engine.dispose()
        database._engine = None
        database._session_factory = None
        _syncdb._engine = None
        _syncdb._SFactory = None
        crypto._fernet = None
        get_settings.cache_clear()
