"""Entry point: one process hosting

  - uvicorn (FastAPI web-admin: /admin/* + /healthz)
  - aiogram bot long-polling (in-process task)
  - worker pool delivering IMAP → Telegram

Run:  python -m app.main
"""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging

import uvicorn
from aiogram import Bot, Dispatcher
from aiogram.types import BufferedInputFile
from fastapi import Request, Response
from sqlalchemy import select

from app.appctx import App
from app.bot import runtime
from app.bot.bot import (
    build_fallback_router,
    build_start_router,
    make_access_middleware,
)
from app.bot.handlers import build_router as build_cmd_router
from app.bot.handlers_extras import build_extra_router
from app.bot.inline_reply import build_inline_reply_router
from app.bot.menu import build_menu_router
from app.config import get_settings
from app.db.database import get_session_factory, init_db
from app.db.models import Mailbox
from app.db.seed import seed_defaults
from app.imap.worker import WorkerPool
from app.mail.telegram import TelegramText, markdown_runs
from app.logsetup import setup_logging

log = logging.getLogger(__name__)


def _tg_escape_html(text: str) -> str:
    if isinstance(text, TelegramText):
        return text.markup
    return "".join(run.render(run.text) for run in markdown_runs(text))


async def _send_text_safe(bot: Bot, chat_id: int, text: str, reply_markup: object = None, *, message_thread_id: int | None = None) -> None:
    """Retry rejected HTML as plain text. Propagate final failure to delivery."""
    if not text:
        return
    kwargs: dict[str, object] = {"disable_web_page_preview": True}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if message_thread_id is not None:
        kwargs["message_thread_id"] = message_thread_id
    html = _tg_escape_html(text)
    try:
        sent = await bot.send_message(chat_id, html, parse_mode="HTML", **kwargs)
    except Exception as exc:
        log.warning("HTML send failed (chat=%s): %s", chat_id, exc)
    else:
        if "<blockquote expandable>" in html and sent is not None:
            count = sum(e.type == "expandable_blockquote" for e in sent.entities or [])
            log.info("Telegram accepted message_id=%s expandable_quotes=%s", sent.message_id, count)
        return
    plain = str(text) if isinstance(text, TelegramText) else "".join(
        run.text for run in markdown_runs(text)
    )
    await bot.send_message(chat_id, plain, parse_mode=None, **kwargs)
    log.warning("sent plain-text fallback (chat=%s)", chat_id)


async def _send_file(bot: Bot, chat_id: int, filename: str, payload: bytes, *, message_thread_id: int | None = None) -> None:
    await bot.send_document(
        chat_id, document=BufferedInputFile(payload, filename=filename), message_thread_id=message_thread_id
    )


def _build_delivery(bot: Bot):
    from app.delivery import deliver_message

    async def callback(mailbox_id: int, uid: int, raw: bytes, oversize: bool, msg_size: int, *, folder: str | None = None) -> bool:
        """Returns True when the message is settled (watermark may advance)."""
        async def text_sender(chat_id: int, text: str, reply_markup: object = None, *, message_thread_id: int | None = None) -> None:
            await _send_text_safe(bot, chat_id, text, reply_markup, message_thread_id=message_thread_id)

        async def file_sender(chat_id: int, filename: str, payload: bytes, *, message_thread_id: int | None = None) -> None:
            await _send_file(bot, chat_id, filename, payload, message_thread_id=message_thread_id)

        report = await deliver_message(
            mailbox_id, uid, raw,
            text_sender=text_sender, file_sender=file_sender,
            oversize=oversize, msg_size=msg_size, folder=folder,
        )
        settled = (
            report.duplicate                     # already known
            or report.skipped_oversize           # recorded permanently
            or report.gave_up                    # failed 3× — parked
            or (report.delivered > 0
                and "нет подключённых чатов" not in " ".join(report.errors))
        )
        return settled

    return callback


def create_app():
    from contextlib import asynccontextmanager

    from app.admin.application import create_admin_app

    app = create_admin_app()
    _register_healthz(app)
    state: dict = {"task": None, "bot": None}

    @asynccontextmanager
    async def lifespan(_: object):
        s = get_settings()
        setup_logging(s.LOG_LEVEL)
        await init_db()
        await seed_defaults()

        if not s.BOT_TOKEN:
            log.warning("BOT_TOKEN пуст — бот не запущен, работает только web-админка")
        else:
            try:
                bot = Bot(token=s.BOT_TOKEN)
                dp = Dispatcher(name="mail2tg")
                dp.message.outer_middleware(make_access_middleware())

                # Order matters: specific handlers before the fallback.
                dp.include_router(build_start_router())
                dp.include_router(build_cmd_router())
                dp.include_router(build_menu_router())
                dp.include_router(build_extra_router())
                dp.include_router(build_inline_reply_router())
                dp.include_router(build_fallback_router())

                pool = WorkerPool(_build_delivery(bot))
                runtime.app = App(bot, pool)

                # Restore workers for mailboxes already active in the DB.
                async with get_session_factory()() as session:
                    active = (
                        await session.execute(
                            select(Mailbox.id).where(Mailbox.status.in_(("active", "error")))
                        )
                    ).scalars().all()
                for mid in active:
                    pool.start(mid)

                state["task"] = asyncio.create_task(
                    dp.start_polling(bot), name="tg-poll"
                )
                state["bot"] = bot
                log.info("up: %d mailbox worker(s), bot polling", len(pool.active_ids))
            except Exception:
                log.exception("bot failed to start; web-admin still serves")

        yield

        # ---- shutdown ----
        task = state.get("task")
        if task is not None:
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=10)
            except (TimeoutError, asyncio.CancelledError):
                log.warning("worker task did not stop cleanly within 10s")
        if runtime.app is not None:
            await runtime.app.shutdown()
        bot = state.get("bot")
        if bot is not None:
            await bot.session.close()

    app.router.lifespan_context = lifespan
    return app


def _register_healthz(app) -> None:
    @app.get("/healthz")
    async def healthz(request: Request):
        """Operator probe endpoint, restricted to HEALTHZ_ALLOWED_IPS.

        ``*`` in the allowlist opens it publicly. Numeric CIDR entries are
        matched with Python's ``ipaddress``. The admin UI is separate and
        still reachable from anywhere (protected by its own password) — only
        this diagnostic is IP-gated by default.
        """
        s = get_settings()
        peer = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        if not peer and request.client:
            peer = request.client.host or ""
        allowed = {a.strip().lower() for a in s.healthz_allowed_set}

        if not allowed:
            return Response("forbidden", status_code=403)
        if "*" in allowed:
            pass
        elif peer and (
            peer.lower() in allowed
            or _peer_in_cidr(peer, allowed)
        ):
            pass
        else:
            return Response("forbidden", status_code=403)

        appc = runtime.app
        return {"ok": True, "workers": (appc.pool.active_ids if appc else [])}


def _peer_in_cidr(peer: str, allowed: set[str]) -> bool:
    """True when *peer* (an IP) falls inside any CIDR entry in *allowed*."""
    try:
        p = ipaddress.ip_address(peer)
    except ValueError:
        return False
    for entry in allowed:
        try:
            net = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            continue
        if p.version == net.version and p in net:
            return True
    return False


def main() -> None:
    s = get_settings()
    setup_logging(s.LOG_LEVEL)
    app = create_app()
    uvicorn.run(app, host=s.HOST, port=s.PORT, log_level=s.LOG_LEVEL.lower())


if __name__ == "__main__":
    main()
