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
import re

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
from app.logsetup import setup_logging

log = logging.getLogger(__name__)


# ---- Telegram senders (HTML parse-mode, zero backslash-escape anywhere) ---
#
# History of the bug users kept hitting:
#   Bodies we render legitimately contain markdown-ish tokens — `**bold**`
#   (MarkdownV2 syntax) mixed with `[label](url)` links coming from mail
#   HTML.  We used to send with legacy `parse_mode="Markdown"`, which cannot
#   parse either token (legacy bold is `__bold__`) → Telegram 400 "can't
#   parse entities".  The then-fallback re-sent with a backslash-escape
#   pass, which mangled URLs (`]` followed by `\]`) and double-escaped
#   everything the first pass already escaped — the visible artifacts were
#   `grafana\\_folder`, `[Firing\](https://…)`, `[label\\](url)`.
#
# Correct approach: at send time convert those tokens to *real* HTML tags
# (`<b>`, `<a href>`), escape every remaining `<`/`>`/`&` so the payload
# NEVER contains a raw tag, and send with `parse_mode="HTML"`.  HTML mode
# has exactly three special chars and no escape-backslash machinery at all.

import re as _re


def _tg_escape_html(text: str) -> str:
    r"""Make a rendered body safe for Telegram's HTML parse-mode.

    Steps (all after this point the payload contains ONLY valid HTML tags
    and entities — no raw `<`, `>`, `&` except in our tag/attribute values):

      1. every `<`, `>`, `&` (that isn't already a valid `&…;` entity)
         is entity-escaped to `&lt;` / `&gt;` / `&amp;` — this destroys
         every existing `<tag>` from the body into a literal `&lt;tag&gt;`,
         so it can't be mis-parsed as a new tag.
      2. MarkdownV2-ish tokens we *know* our converter emits are rewritten
         into real HTML: `` ```fenced code``` `` → `<pre><code>…</code></pre>`,
         inline `` `code` `` → `<code>…</code>`, `**bold**` → `<b>…</b>`,
         `*italic*` → `<i>…</i>`, `[label](url)` → `<a href="…">…</a>`.
         Any backslash the converter used to escape punctuation for markdown
         mode is now dropped (`\_` → `_`, `\[` → `[`), since HTML doesn't
         need those escapes.
      3. the result is sent with `parse_mode="HTML"`.

    No backslash is ever present in the final payload — so there is no
    escape-ambiguity, no double-escape, no "can't parse entities" 400, and
    URLs (including `?a=b&c=d`) are safe because `&` → `&amp;` inside the
    entity-escaped string is handled before our tags are inserted.
    """
    if not text:
        return text

    # ---- 1: entity-escape the raw body ---------------------------------
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "<":
            out.append("&lt;")
        elif ch == ">":
            out.append("&gt;")
        elif ch == "&":
            # preserve existing valid HTML entities (they're already escaped)
            j = text.find(";", i + 1)
            if (j != -1 and 3 <= j - i < 12
                    and _re.fullmatch(r"[A-Za-z#][A-Za-z0-9]*", text[i + 1 : j])):
                out.append(text[i : j + 1])
                i = j + 1
                continue
            out.append("&amp;")
        else:
            out.append(ch)
        i += 1
    s = "".join(out)

    # ---- 2: fenced code blocks → <pre><code> ---------------------------
    #   ```\nCODE\n```  →  <pre><code>CODE</code></pre>
    s = _re.sub(
        r"\n```(.*?)\n```\n",
        lambda m: f"\n<pre><code>{m.group(1).lstrip(chr(10)).rstrip() + chr(10)}</code></pre>\n",
        s, flags=_re.S,
    )

    # ---- 2b: inline code `` `code` `` → <code>…</code> -----------------
    s = _re.sub(r"`([^`\n]{1,400})`", lambda m: f"<code>{m.group(1)}</code>", s)

    # ---- 2c: [label](url) → <a href="url">label</a> ---------------------
    # The URL's & is already &amp; from step 1, so the attribute value is
    # safe.  Label and URL are non-greedy so we don't cross line boundaries.
    def _link(m: _re.Match[str]) -> str:
        label, url = m.group(1), m.group(2)
        label = _strip_md_escapes(label)
        return f'<a href="{url}">{label}</a>'

    s = _re.sub(
        r"\[([^\[\]\n]+?)\]\((https?://[^\s)]+)\)",
        _link, s,
    )

    # ---- 2d: **bold** → <b> / *italic* → <i> (single-line only) --------
    s = _re.sub(r"\*\*([^*\n]{1,400})\*\*",
                lambda m: f"<b>{_strip_md_escapes(m.group(1))}</b>", s)
    s = _re.sub(r"(?<!\*)\*([^*\n]{1,400})\*(?!\*)",
                lambda m: f"<i>{_strip_md_escapes(m.group(1))}</i>", s)

    # ---- 2e: drop any leftover markdown-style backslash escapes --------
    s = _strip_md_escapes(s)
    return s


def _strip_md_escapes(s: str) -> str:
    """Drop markdown-mode backslash escapes that HTML mode does not need.

    The mail→text converter used to emit `\\_`, `\\[`, `\\]`, `\\*`,
    `\\`\\`` to keep legacy-Markdown parse-safe.  Under HTML mode that
    backslash is literal garbage (and that's what the user was seeing in
    the body), so strip it when it precedes a punctuation mark.
    """
    return _re.sub(r"\\([\\*_`\[\]()#|~])", r"\1", s)


def _strip_tags_for_plain(s: str) -> str:
    """Last-resort: strip HTML-ish markup so plain-text fallback is readable."""
    s = re.sub(r"\[([^\]]*)\]\(([^)]*)\)", r"\1 (\2)", s)  # [a](url) → a (url)
    s = re.sub(r"^\**", "", s, flags=re.M)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


async def _send_text_safe(bot: Bot, chat_id: int, text: str, reply_markup: object = None, *, message_thread_id: int | None = None) -> None:
    """Send with HTML parse-mode.

    Pipeline:
      1. escape all `<`, `>`, `&` (except already-valid entities),
      2. convert markdown-ish `[label](url)` and `**bold**` to real tags,
      3. send with `parse_mode="HTML"`.
    Step 1 guarantees that no raw `<` ever survives into the payload except
    the tags we explicitly insert in step 2 — so Telegram cannot mis-parse
    anything.  If Telegram still rejects the message (e.g. an entity it
    doesn't accept), we retry once as plain text with the markup stripped.
    """
    if not text:
        return
    kwargs: dict[str, object] = {"disable_web_page_preview": True}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if message_thread_id is not None:
        kwargs["message_thread_id"] = message_thread_id
    html = _tg_escape_html(text)
    try:
        await bot.send_message(
            chat_id, html, parse_mode="HTML", **kwargs
        )
        return
    except Exception as exc:  # noqa: BLE001 — parse failure → plain retry
        log.warning("HTML send failed (chat=%s): %s", chat_id, exc)
    try:
        await bot.send_message(
            chat_id, _strip_tags_for_plain(text), **kwargs
        )
        log.warning("sent plain-text fallback (chat=%s)", chat_id)
    except Exception as exc:  # noqa: BLE001 — give up cleanly, log it
        log.exception("could not send text at all (chat=%s): %s", chat_id, exc)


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
