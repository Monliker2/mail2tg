"""Web admin application (FastAPI + Jinja2 templates).

Routes (all under /admin):
  GET/POST /admin/login   browser login (brute-force limited per IP)
  GET  /admin/            dashboard: counters, active workers, pending
  GET  /admin/users       user table: per-user mailbox limit, ban/unban
  GET  /admin/mailboxes   mailbox table: approve / stop / start / delete
  GET  /admin/logs        recent delivery ledger
  GET  /admin/settings    global limits + toggles (approval, SMTP replies)

Auth: ADMIN_USER/ADMIN_PASSWORD → signed cookie (12h).
"""
from __future__ import annotations

import html
import logging
from pathlib import Path

from fastapi import Cookie, FastAPI, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select

from app.admin.auth import (
    COOKIE_NAME,
    make_session_cookie,
    note_success,
    read_session,
    record_login_attempt,
    verify_password_login,
    _ip_allowed,
)
from app.config import get_settings
from app.db.database import get_session_factory
from app.db.models import Delivered, Mailbox, User

log = logging.getLogger(__name__)

_TEMPLATES_DIR = Path(__file__).parent / "templates"


def _client_ip(request: Request) -> str:
    """Best-effort client IP: honour X-Forwarded-For (first) then TCP peer."""
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if xff:
        return xff
    if request.client:
        return request.client.host or ""
    return ""


async def _admin_approve_mb(mid: int) -> tuple[bool, str]:
    from app.bot.handlers import admin_decide

    return await admin_decide(mb_id=mid, approve=True)


def _fmt_mb(v: int | None) -> str:
    if v is None:
        return "—"
    return f"{v / (1024*1024):.0f} MB"


def _fmt_age(sec: int | None) -> str:
    if sec is None:
        return "—"
    sec = int(sec)
    if sec < 60:
        return f"{sec} с"
    if sec < 3600:
        return f"{sec // 60} мин"
    return f"{sec // 3600} ч {sec % 3600 // 60} мин"


def _fmt_numb(v: int | None) -> str:
    return str(v) if v is not None else "—"


def _fmt_ms(v: int | None) -> str:
    """Millisecond duration → readable string."""
    if v is None:
        return "—"
    if v < 1000:
        return f"{v} мс"
    sec = v / 1000.0
    return f"{sec:.1f} с"


def _fmt_ts(epoch: float | None) -> str:
    if epoch is None:
        return "—"
    try:
        from datetime import datetime, timedelta, timezone

        # Moscow time (UTC+3) — the admin's local time, no DST in Russia.
        dt = datetime.fromtimestamp(epoch, tz=timezone.utc) + timedelta(hours=3)
        return dt.strftime("%d.%m %H:%M МСК")
    except (OSError, ValueError, OverflowError):
        return "—"


def create_admin_app() -> FastAPI:  # type: ignore[name-defined]
    from fastapi import FastAPI

    app = FastAPI(title="mail2tg admin", docs_url=None, redoc_url=None)
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    templates.env.globals["esc"] = html.escape
    templates.env.globals["fmt_mb"] = _fmt_mb
    templates.env.globals["fmt_age"] = _fmt_age
    templates.env.globals["fmt_n"] = _fmt_numb
    templates.env.globals["fmt_ms"] = _fmt_ms
    templates.env.globals["fmt_ts"] = _fmt_ts

    # ---- auth ----

    @app.post("/admin/login", response_class=HTMLResponse)
    async def login_page(
        request: Request,
        username: str = Form(""),
        password: str = Form(""),
        m2tg_admin: str | None = Cookie(default=None),
    ) -> Response:
        if request.method == "POST":
            peer = _client_ip(request)
            allowed, retry_sec = _ip_allowed(peer)
            if not allowed:
                return templates.TemplateResponse(
                    request,
                    "login.html",
                    {
                        "error": True,
                        "detail": f"Слишком много попыток входа. Повтори через {retry_sec} сек.",
                    },
                )
            if verify_password_login(username, password):
                resp = RedirectResponse("/admin/", status_code=302)
                resp.set_cookie(
                    COOKIE_NAME,
                    make_session_cookie(username),
                    httponly=True,
                    samesite="lax",
                    max_age=12 * 3600,
                )
                note_success(peer)
                return resp
            record_login_attempt(peer)
            return templates.TemplateResponse(
                request, "login.html", {"error": True, "detail": "Неверный логин или пароль"}
            )
        return templates.TemplateResponse(request, "login.html", {"error": False})

    @app.get("/admin/login", response_class=HTMLResponse)
    async def login_get(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "login.html", {"error": False})

    @app.post("/admin/logout")
    async def logout() -> Response:
        resp = RedirectResponse("/admin/login", status_code=302)
        resp.delete_cookie(COOKIE_NAME)
        return resp

    # ---- helpers ----

    def _admin(request: Request) -> str | None:
        return read_session(request.cookies.get(COOKIE_NAME))

    def _page(request: Request, name: str, **ctx) -> HTMLResponse:
        ctx.setdefault("admin", _admin(request) or "")
        return templates.TemplateResponse(request, name, ctx)

    # ---- dashboard ----

    @app.get("/admin/", response_class=HTMLResponse)
    async def dashboard(request: Request) -> Response:
        if not _admin(request):
            return RedirectResponse("/admin/login", status_code=302)

        from app.bot import runtime

        factory = get_session_factory()
        async with factory() as session:
            users_total = (await session.execute(select(func.count(User.tg_id)))).scalar_one()
            boxes = (await session.execute(select(Mailbox.status, func.count(Mailbox.id)).group_by(Mailbox.status))).all()
            pending = (
                await session.execute(
                    select(Mailbox)
                    .where(Mailbox.status == "pending")
                    .order_by(Mailbox.created_at.desc())
                    .limit(10)
                )
            ).scalars().all()
            recent_err = (
                await session.execute(
                    select(Mailbox)
                    .where(Mailbox.status == "error")
                    .order_by(Mailbox.last_check.desc())
                    .limit(5)
                )
            ).scalars().all()
            recent_logs = (
                await session.execute(
                    select(Delivered).order_by(Delivered.id.desc()).limit(12)
                )
            ).scalars().all()

        status_counts = {k: v for k, v in boxes}
        active_workers = runtime.app.pool.active_ids if runtime.app is not None else []
        workers = runtime.app.pool.snapshot() if runtime.app is not None else []
        if workers:
            async with get_session_factory()() as session2:
                names = dict(
                    (
                        await session2.execute(
                            select(Mailbox.id, Mailbox.name).where(
                                Mailbox.id.in_(active_workers)
                            )
                        )
                    ).all()
                )
            for w in workers:
                w["name"] = names.get(w["mailbox_id"], "?")
        else:
            workers = []

        from app.metrics import process_snapshot

        proc = process_snapshot()

        return _page(
            request,
            "dashboard.html",
            users_total=users_total,
            status_counts=status_counts,
            active_workers=active_workers,
            workers=workers,
            proc=proc,
            pending=pending,
            recent_err=recent_err,
            recent_logs=recent_logs,
        )

    # ---- users ----

    @app.get("/admin/users", response_class=HTMLResponse)
    async def users_page(request: Request) -> Response:
        if not _admin(request):
            return RedirectResponse("/admin/login", status_code=302)
        factory = get_session_factory()
        async with factory() as session:
            users = (await session.execute(select(User).order_by(User.tg_id))).scalars().all()
            counts = dict(
                (
                    await session.execute(
                        select(Mailbox.user_id, func.count(Mailbox.id)).group_by(Mailbox.user_id)
                    )
                ).all()
            )
        for u in users:
            u._box_count = counts.get(u.tg_id, 0)  # template-only  # type: ignore[attr-defined]
        return _page(request, "users.html", users=users)

    @app.post("/admin/users/action")
    async def users_action(
        request: Request,
        tg_id: int = Form(...),
        action: str = Form(...),
        limit: int | None = Form(None),
        smtp: str | None = Form(None),  # on | off | global
    ) -> Response:
        if not _admin(request):
            return RedirectResponse("/admin/login", status_code=302)
        async with get_session_factory()() as session:
            u = await session.get(User, tg_id)
            if u is None:
                return RedirectResponse("/admin/users", status_code=302)
            mbs: list[int] = []
            if action in ("ban", "unban"):
                u.status = "banned" if action == "ban" else "active"
                if action == "ban":
                    mbs = (
                        await session.execute(
                            select(Mailbox.id).where(Mailbox.user_id == tg_id)
                        )
                    ).scalars().all()
            elif action == "limit":
                if limit is not None and int(limit) >= 0:
                    u.per_user_max_mailboxes = min(int(limit), 1000)
                else:
                    u.per_user_max_mailboxes = None  # back to global default
            elif action == "smtp":
                # Three-state switch: on / off (this user) / global (follow the
                # global setting).
                if smtp == "on":
                    u.smtp_allowed = True
                elif smtp == "off":
                    u.smtp_allowed = False
                else:
                    u.smtp_allowed = None  # NULL = follow global
            await session.commit()

        if mbs:
            from app.bot import runtime

            if runtime.app is not None:
                for rmid in mbs:
                    await runtime.app.pool.stop(rmid)
        return RedirectResponse("/admin/users", status_code=302)

    # ---- mailboxes ----

    @app.get("/admin/mailboxes", response_class=HTMLResponse)
    async def mailboxes_page(request: Request) -> Response:
        if not _admin(request):
            return RedirectResponse("/admin/login", status_code=302)
        factory = get_session_factory()
        async with factory() as session:
            rows = (
                await session.execute(
                    select(Mailbox).order_by(Mailbox.created_at.desc()).limit(200)
                )
            ).scalars().all()
            users = {
                u.tg_id: (u.status, u.per_user_max_mailboxes)
                for u in (await session.execute(select(User))).scalars()
            }
        for r in rows:
            r._user, r._limit = users.get(r.user_id, ("?", None))  # type: ignore[attr-defined]
        return _page(request, "mailboxes.html", mailboxes=rows)

    @app.post("/admin/mailboxes/action")
    async def mailboxes_action(
        request: Request,
        id: int = Form(...),
        action: str = Form(...),
    ) -> Response:
        if not _admin(request):
            return RedirectResponse("/admin/login", status_code=302)

        if action in ("approve", "reject", "stop", "start", "delete"):
            from app.bot import runtime

            if action == "approve":
                ok, reason = await _admin_approve_mb(id)
                if not ok:
                    log.info("approve %s failed: %s", id, reason)
            elif action == "reject":
                from app.bot.handlers import admin_decide

                await admin_decide(mb_id=id, approve=False)
            elif action == "stop":
                from app.imap._syncdb import set_status

                set_status(id, "stopped")
                if runtime.app is not None:
                    await runtime.app.pool.stop(id)
            elif action == "start":
                from app.imap._syncdb import set_status

                set_status(id, "active")
                if runtime.app is not None:
                    runtime.app.pool.start(id)
            elif action == "delete":
                # Stop the worker (runtime already imported above — the old
                # 500 was an UnboundLocalError here when it wasn't).
                if runtime.app is not None:
                    await runtime.app.pool.stop(id)
                async with get_session_factory()() as s:
                    mb = await s.get(Mailbox, id)
                    if mb:
                        await s.delete(mb)
                        await s.commit()
        return RedirectResponse("/admin/mailboxes", status_code=302)

    # ---- settings ----

    @app.get("/admin/settings", response_class=HTMLResponse)
    async def settings_get(request: Request) -> Response:
        if not _admin(request):
            return RedirectResponse("/admin/login", status_code=302)
        s = get_settings()
        from app.db.models import Setting as SR

        async with get_session_factory()() as session:
            gmax = (
                await session.execute(select(SR).where(SR.key == "global_max_mailboxes"))
            ).scalar_one_or_none()
            appr = (
                await session.execute(select(SR).where(SR.key == "approval_required"))
            ).scalar_one_or_none()
            smtp = (
                await session.execute(select(SR).where(SR.key == "smtp_replies_enabled"))
            ).scalar_one_or_none()
        return _page(
            request,
            "settings.html",
            global_max=(gmax.value if gmax else str(s.GLOBAL_MAX_MAILBOXES)),
            approval=(appr.value.lower() if appr else str(s.APPROVAL_REQUIRED).lower()),
            smtp_enabled=(smtp.value.lower() if smtp else str(s.SMTP_REPLIES_ENABLED).lower()),
            default_limit=s.PER_USER_MAX_MAILBOXES,
        )

    @app.post("/admin/settings")
    async def settings_post(
        request: Request,
        global_max: str = Form(...),
        approval: bool = Form(False),
        smtp_enabled: bool = Form(False),
    ) -> Response:
        if not _admin(request):
            return RedirectResponse("/admin/login", status_code=302)
        from app.db.models import Setting as SR

        async with get_session_factory()() as session:

            async def _upsert(key: str, value: object) -> None:
                row = (
                    await session.execute(select(SR).where(SR.key == key))
                ).scalar_one_or_none()
                if row is None:
                    session.add(SR(key=key, value=str(value)))
                else:
                    row.value = str(value)

            if global_max.strip().isdigit():
                await _upsert("global_max_mailboxes", max(1, int(global_max)))
            await _upsert("approval_required", "true" if approval else "false")
            await _upsert("smtp_replies_enabled", "true" if smtp_enabled else "false")
            await session.commit()
        return RedirectResponse("/admin/settings", status_code=302)

    # ---- logs ----

    @app.get("/admin/logs", response_class=HTMLResponse)
    async def logs_page(request: Request) -> Response:
        if not _admin(request):
            return RedirectResponse("/admin/login", status_code=302)
        async with get_session_factory()() as session:
            rows = (
                await session.execute(
                    select(Delivered).order_by(Delivered.id.desc()).limit(200)
                )
            ).scalars().all()
        return _page(request, "logs.html", logs=rows)

    # ---- static css ----

    @app.get("/admin/static/style.css")
    async def css() -> Response:
        from starlette.responses import PlainTextResponse

        p = Path(__file__).parent / "static" / "style.css"
        return PlainTextResponse(p.read_text(), media_type="text/css")

    return app
