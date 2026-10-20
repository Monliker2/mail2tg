"""Web admin application (FastAPI + Jinja2 templates).

Routes (all under /admin):
  GET  /admin/            dashboard: counters, active workers, recent errors
  GET/POST /admin/login   browser login
  GET  /admin/users       user table (status, limits) + actions via POST
  GET  /admin/mailboxes   mailbox table + approve/reject/stop/delete
  GET  /admin/settings    change global caps / approval toggle
  GET  /admin/logs        recent delivered ledger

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
    read_session,
    verify_password_login,
)
from app.config import get_settings
from app.db.database import get_session_factory
from app.db.models import Delivered, Mailbox, Payment, Plan, User

log = logging.getLogger(__name__)

_TEMPLATES_DIR = Path(__file__).parent / "templates"


class AdminDep:
    pass


def _require_admin(request: Request, admin: str | None) -> None:
    if not admin:
        raise RedirectResponse("/admin/login", status_code=302)


def create_admin_app() -> FastAPI:  # type: ignore[name-defined]
    from fastapi import FastAPI

    app = FastAPI(title="mail2tg admin", docs_url=None, redoc_url=None)
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    templates.env.globals["esc"] = html.escape

    # ---- auth ----

    @app.post("/admin/login", response_class=HTMLResponse)
    async def login_page(
        request: Request,
        username: str = Form(""),
        password: str = Form(""),
        m2tg_admin: str | None = Cookie(default=None),
    ) -> Response:
        if request.method == "POST" and verify_password_login(username, password):
            resp = RedirectResponse("/admin/", status_code=302)
            resp.set_cookie(
                COOKIE_NAME,
                make_session_cookie(username),
                httponly=True,
                samesite="lax",
                max_age=12 * 3600,
            )
            return resp
        page = templates.TemplateResponse(
            request,
            "login.html",
            {"error": bool(request.method == "POST")},
        )
        return page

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

        return _page(
            request,
            "dashboard.html",
            users_total=users_total,
            status_counts=status_counts,
            active_workers=active_workers,
            recent_err=recent_err,
            recent_logs=recent_logs,
        )

    # ---- billing: plans pricing + wallet credits + payments history ----

    @app.get("/admin/billing", response_class=HTMLResponse)
    async def billing_page(request: Request) -> Response:
        if not _admin(request):
            return RedirectResponse("/admin/login", status_code=302)
        from app.billing.platega import enabled as pg_enabled

        factory = get_session_factory()
        async with factory() as session:
            plans = (
                await session.execute(select(Plan).order_by(Plan.price_cents))
            ).scalars().all()
            payments = (
                await session.execute(
                    select(Payment).order_by(Payment.id.desc()).limit(150)
                )
            ).scalars().all()
        s = get_settings()
        return _page(
            request,
            "billing.html",
            plans=plans,
            payments=payments,
            pg_enabled=pg_enabled(),
            public_url=s.PUBLIC_BASE_URL or "(не задана — webhook не сможет работать!)",
        )

    @app.post("/admin/billing/plans")
    async def billing_plans_post(
        request: Request,
        plan_id: int = Form(...),
        price: str = Form(""),
        grant: str = Form(""),
        smtp: str = Form(""),
        bypass: str = Form(""),
    ) -> Response:
        if not _admin(request):
            return RedirectResponse("/admin/login", status_code=302)

        async with get_session_factory()() as session:
            p = await session.get(Plan, plan_id)
            if p is not None:
                p.price_cents = max(0, _money_to_cents(price))
                p.grant_cents = max(0, _money_to_cents(grant))
                p.smtp_replies = smtp.lower() in ("1", "true", "on", "yes")
                p.approval_bypass = bypass.lower() in ("1", "true", "on", "yes")
                await session.commit()
        return RedirectResponse("/admin/billing", status_code=302)

    @app.post("/admin/billing/credit")
    async def billing_credit_post(
        request: Request,
        tg_id: int = Form(...),
        amount: str = Form(""),
        direction: str = Form("grant"),
    ) -> Response:
        if not _admin(request):
            return RedirectResponse("/admin/login", status_code=302)
        from app.billing.wallet import grant_credits, revoke_credits

        cents = _money_to_cents(amount)
        if direction == "revoke":
            await revoke_credits(tg_id, cents, reason="admin")
        else:
            await grant_credits(tg_id, cents, reason="admin")
        return RedirectResponse("/admin/billing", status_code=302)

    # ---- users ----

    @app.get("/admin/users", response_class=HTMLResponse)
    async def users_page(request: Request) -> Response:
        if not _admin(request):
            return RedirectResponse("/admin/login", status_code=302)
        factory = get_session_factory()
        async with factory() as session:
            users = (await session.execute(select(User).order_by(User.tg_id))).scalars().all()
            counts = dict(
                (await session.execute(
                    select(Mailbox.user_id, func.count(Mailbox.id)).group_by(Mailbox.user_id)
                )).all()
            )
        for u in users:
            u._box_count = counts.get(u.tg_id, 0)  # template-only
        return _page(request, "users.html", users=users)

    @app.post("/admin/users/action")
    async def users_action(
        request: Request,
        tg_id: int = Form(...),
        action: str = Form(...),
        limit: int | None = Form(None),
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
                    # stop all of that user's workers right away
                    mbs = (
                        await session.execute(
                            select(Mailbox.id).where(Mailbox.user_id == tg_id)
                        )
                    ).scalars().all()
            elif action == "limit" and limit is not None:
                u.per_user_max_mailboxes = max(0, min(int(limit), 1000))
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
            users = {u.tg_id: (u.status, u.per_user_max_mailboxes) for u in (
                (await session.execute(select(User))).scalars()
            )}
        for r in rows:
            r._user_status, r._user_limit = users.get(r.user_id, ("?", None))  # type: ignore[attr-defined]
        return _page(request, "mailboxes.html", mailboxes=rows)

    @app.post("/admin/mailboxes/action")
    async def mailboxes_action(
        request: Request,
        id: int = Form(...),
        action: str = Form(...),
    ) -> Response:
        if not _admin(request):
            return RedirectResponse("/admin/login", status_code=302)

        if action in ("approve", "reject", "stop", "start"):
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
        from app.db.database import get_session_factory as _f
        from app.db.models import Setting as SR

        async with _f()() as session:
            gmax = (await session.execute(select(SR).where(SR.key == "global_max_mailboxes"))).scalar_one_or_none()
            appr = (await session.execute(select(SR).where(SR.key == "approval_required"))).scalar_one_or_none()
        return _page(
            request,
            "settings.html",
            global_max=(gmax.value if gmax else str(s.GLOBAL_MAX_MAILBOXES)),
            approval=(appr.value.lower() if appr else str(s.APPROVAL_REQUIRED).lower()),
        )

    @app.post("/admin/settings")
    async def settings_post(
        request: Request,
        global_max: str = Form(...),
        approval: str = Form(...),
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
                await _upsert("global_max_mailboxes", int(global_max))
            await _upsert(
                "approval_required",
                "true" if approval.lower() in ("1", "true", "on", "yes") else "false",
            )
            await session.commit()
        return RedirectResponse("/admin/settings", status_code=302)

    # ---- logs ----

    @app.get("/admin/logs", response_class=HTMLResponse)
    async def logs_page(request: Request) -> Response:
        if not _admin(request):
            return RedirectResponse("/admin/login", status_code=302)
        from app.db.models import Mailbox as MB

        async with get_session_factory()() as session:
            rows = (
                await session.execute(
                    select(Delivered)
                    .where(Delivered.mailbox_id == MB.id)  # keep join cheap
                    .order_by(Delivered.id.desc())
                    .limit(200)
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


async def _admin_approve_mb(mid: int) -> tuple[bool, str]:
    from app.bot.handlers import admin_decide

    return await admin_decide(mb_id=mid, approve=True)


def _money_to_cents(raw: str) -> int:
    """Parse a ₽ amount from admin input; stored as cents (1 ₽ = 100)."""
    raw = (raw or "").strip().replace(",", ".")
    if not raw:
        return 0
    try:
        v = float(raw)
    except ValueError:
        return 0
    return int(max(0.0, v) * 100)
