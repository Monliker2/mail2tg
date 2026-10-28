"""Worker metrics (MailboxWorker / WorkerPool.snapshot) + process resource
metrics for the admin dashboard."""
from __future__ import annotations

import asyncio
import time

from conftest import run_async  # type: ignore[import-not-found]
from app.imap.worker import MailboxWorker, WorkerPool


def _sleep_shorter() -> None:
    """Make the worker's _sleep a no-op so tests don't wait POLL_INTERVAL."""
    async def _fake_sleep(self, seconds: float) -> None:
        # Wait briefly so the event loop can run _stopping
        await asyncio.sleep(0.01)

    MailboxWorker._sleep = _fake_sleep


def test_worker_snapshot_fields():
    async def run() -> None:
        _sleep_shorter()
        pool = WorkerPool(lambda *a: _noop())
        w = pool.start(42)
        # give it a moment to enter the loop
        await asyncio.sleep(0.1)
        snap = pool.snapshot()
        assert len(snap) == 1
        s = snap[0]
        assert s["mailbox_id"] == 42
        assert s["state"] in ("starting", "polling", "delivering", "sleeping", "error", "stopped")
        assert s["cycles"] is not None
        assert s["delivered"] is not None
        assert s["errors"] is not None
        assert s["age_sec"] >= 0
        await pool.stop_all()
        assert pool.snapshot() == []

    run_async(run())


def test_pool_empty_snapshot_and_stop():
    async def run() -> None:
        _sleep_shorter()
        pool = WorkerPool(lambda *a: _noop())
        assert pool.snapshot() == []
        w = pool.start(7)
        await asyncio.sleep(0.05)
        s = pool.snapshot()
        assert len(s) == 1
        assert s[0]["mailbox_id"] == 7
        assert s[0]["state"] in ("starting", "polling", "sleeping", "error", "stopped")
        await pool.stop(7)
        await asyncio.sleep(0.05)
        assert pool.active_ids == []
        assert pool.snapshot() == []

    run_async(run())


def _noop():
    pass


# ---------------------------------------------------------------------------
# process metrics (Linux /proc)
# ---------------------------------------------------------------------------


def test_process_snapshot_linux():
    """On Linux this should return real values (not None)."""
    import os
    import platform

    from app.metrics import process_snapshot
    s = process_snapshot()
    if platform.system() == "Linux":
        assert s["pid"] == os.getpid()
        assert s["rss_bytes"] is not None
        assert s["rss_bytes"] > 0
        assert s["cpu_sec"] is not None
        assert s["threads"] is not None and s["threads"] >= 1
        assert s["ncpu"] is not None and s["ncpu"] >= 1
        # cpu_pct can be None if process too young
    else:
        # non-Linux: should not crash, may return None for /proc-based fields
        pass


def test_metrics_formatters():
    from app.admin.application import _fmt_mb, _fmt_age, _fmt_numb, _fmt_ts

    assert _fmt_mb(None) == "—"
    assert _fmt_mb(1024 * 1024) == "1 MB"       # 1 MiB
    assert _fmt_mb(int(50 * 1024 * 1024)) == "50 MB"

    assert _fmt_age(None) == "—"
    assert _fmt_age(5) == "5 с"
    assert _fmt_age(60) == "1 мин"
    assert _fmt_age(3600) == "1 ч 0 мин"
    assert _fmt_age(3700) == "1 ч 1 мин"

    assert _fmt_numb(None) == "—"
    assert _fmt_numb(0) == "0"
    assert _fmt_numb(42) == "42"

    # ts in Moscow time (UTC+3)
    import time as time_mod
    assert _fmt_ts(time_mod.time())  # just don't crash
    assert _fmt_ts(None) == "—"


def test_admin_dashboard_includes_workers_section():
    """The dashboard page now includes the workers table AND resources block."""
    import httpx

    from app.admin.application import create_admin_app
    from app.admin.auth import COOKIE_NAME, make_session_cookie

    async def run() -> None:
        from app.db.database import get_session_factory
        from app.db.models import User, Mailbox
        from app.crypto import encrypt_secret

        async with get_session_factory()() as s:
            if await s.get(User, 99900) is None:
                s.add(User(tg_id=99900, status="active"))
            if await s.get(Mailbox, 99901) is None:
                s.add(Mailbox(
                    id=99901, user_id=99900, name="wsnap", host="h", port=993,
                    use_ssl=True, folder="INBOX", imap_user="u",
                    pass_encrypted=encrypt_secret("p"), status="active",
                ))
            await s.commit()

        app = create_admin_app()
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        c.cookies[COOKIE_NAME] = make_session_cookie("admin")
        async with c:
            html = (await c.get("/admin/")).text
        # workers block (may be empty)
        assert "Воркеры" in html
        # resources block must exist (pid from process)
        assert "pid" in html.lower() or "PID" in html or "Ресурсы" in html
        # RAM and CPU fields
        assert "RAM" in html
        assert "CPU" in html

    run_async(run())
