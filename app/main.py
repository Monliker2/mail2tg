"""Entry point: one process hosting

  - uvicorn (FastAPI web-admin: /admin/* + /healthz)
  - aiogram bot long-polling (in-process task)
  - worker pool delivering IMAP → Telegram

Run:  python -m app.main
"""
from __future__ import annotations

import asyncio
import contextlib
import io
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
from app.config import get_settings
from app.db.database import get_session_factory, init_db
from app.db.models import Mailbox
from app.db.seed import seed_defaults
from app.imap.worker import WorkerPool
from app.logsetup import setup_logging

log = logging.getLogger(__name__)


# ---- Telegram senders (Markdown with plain fallback) -----------------------

async def _send_text_safe(bot: Bot, chat_id: int, text: str) -> None:
    try:
        await bot.send_message(
            chat_id, text, parse_mode="Markdown", disable_web_page_preview=True
        )
    except Exception:  # noqa: BLE001 — markdown parse fail → plain
        clean = text.replace("**", "").replace("__", "").replace("`", "")
        with contextlib.suppress(Exception):
            await bot.send_message(chat_id, clean, disable_web_page_preview=True)
        log.warning("markdown send failed; fell back to plain (chat=%s)", chat_id)


async def _send_file(bot: Bot, chat_id: int, filename: str, payload: bytes) -> None:
    await bot.send_document(
        chat_id, document=BufferedInputFile(io.BytesIO(payload), filename=filename)
    )


def _build_delivery(bot: Bot):
    from app.delivery import deliver_message

    async def callback(mailbox_id: int, uid: int, raw: bytes) -> bool:
        """Returns True when the message is settled (watermark may advance)."""
        async def text_sender(chat_id: int, text: str) -> None:
            await _send_text_safe(bot, chat_id, text)

        async def file_sender(chat_id: int, filename: str, payload: bytes) -> None:
            await _send_file(bot, chat_id, filename, payload)

        report = await deliver_message(
            mailbox_id, uid, raw,
            text_sender=text_sender, file_sender=file_sender,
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
    _register_payment_routes(app)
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

                # Order matters: specific commands before the fallback.
                dp.include_router(build_start_router())
                dp.include_router(build_cmd_router())
                dp.include_router(build_extra_router())
                dp.include_router(build_fallback_router())

                pool = WorkerPool(_build_delivery(bot))
                runtime.app = App(bot, pool)

                # Restore workers for mailboxes already active in the DB.
                async with get_session_factory()() as session:
                    active = (
                        await session.execute(
                            select(Mailbox.id).where(Mailbox.status == "active")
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


# ---- payment endpoints (Platega webhook + success redirect) ----

def _register_payment_routes(app) -> None:
    @app.post("/pay/webhook")
    async def pay_webhook(request: Request) -> Response:
        """Platega webhook: verify X-Secret, apply the status transition.

        Idempotent by design — repeated deliveries of the same transaction
        converge on the same Payment row (see app.billing.payment).
        """
        import json as _json

        s = get_settings()
        from app.billing import platega as pg

        if not pg.enabled():
            return Response("payments disabled", status_code=403)
        secret = (request.headers.get("x-secret") or "").strip()
        if secret != s.PLATEGA_SECRET:
            return Response("bad secret", status_code=403)
        try:
            body = _json.loads((await request.body()).decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            return Response("bad json", status_code=400)
        txn_id = str(body.get("id") or body.get("transactionId") or "")
        status = str(body.get("status") or "")
        if not txn_id or not status:
            return Response("bad payload", status_code=400)
        from app.billing.payment import apply_webhook

        result = await apply_webhook(txn_id, status, body)
        log.info("webhook ok txn=%s status=%s → %s", txn_id, status, result)
        return Response("ok", status_code=200)

    @app.get("/pay/success")
    async def pay_success() -> Response:
        from fastapi.responses import HTMLResponse

        return HTMLResponse(
            "<meta charset='utf-8'>"
            "<h2>Спасибо за оплату!</h2>"
            "<p>Зачисление произойдёт в течение минуты.<br>"
            "Проверь бота: <code>/me</code> — баланс и квота.</p>"
            "<p><small>Вкладку можно закрыть — бот продолжит работать.</small></p>"
        )

    @app.get("/healthz")
    async def healthz():
        app = runtime.app
        return {"ok": True, "workers": (app.pool.active_ids if app else [])}


def main() -> None:
    s = get_settings()
    setup_logging(s.LOG_LEVEL)
    app = create_app()
    uvicorn.run(app, host=s.HOST, port=s.PORT, log_level=s.LOG_LEVEL.lower())


if __name__ == "__main__":
    main()
