"""Quota / rate-limit / approval gates (DB-backed, async-safe).

Pure logic shared by bot handlers and admin web. Operates on an
sqlalchemy.AsyncSession (session is provided by the caller, which owns
the transaction/commit — these helpers do NOT commit).
"""
from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from sqlalchemy import delete, func, select

from app.config import get_settings

log = logging.getLogger(__name__)


@dataclass
class GateResult:
    ok: bool
    reason: str = ""


async def _setting_int(session, key: str, default: int) -> int:
    from app.db.models import Setting

    row = await session.get(Setting, key)
    if row and row.value.strip().isdigit():
        return int(row.value)
    return default


async def effective_user_limit(session, tg_id: int) -> int:
    s = get_settings()
    from app.db.models import Plan, User

    user = await session.get(User, tg_id)
    if user and user.per_user_max_mailboxes is not None:
        return user.per_user_max_mailboxes
    if user and user.plan_id:
        plan = await session.get(Plan, user.plan_id)
        if plan:
            return plan.max_mailboxes
    return s.PER_USER_MAX_MAILBOXES


async def user_active_mailboxes(session, tg_id: int) -> int:
    from app.db.models import Mailbox

    q = (
        select(func.count(Mailbox.id))
        .where(Mailbox.user_id == tg_id)
        .where(Mailbox.status != "stopped")
    )
    return int((await session.execute(q)).scalar_one())


async def can_add_mailbox(session, tg_id: int) -> GateResult:
    from app.db.models import Mailbox, User

    s = get_settings()
    user = await session.get(User, tg_id)
    if user is None:
        return GateResult(False, "юзер не найден (начни с /start)")
    if user.status != "active":
        return GateResult(False, "аккаунт заблокирован администратором")

    used = await user_active_mailboxes(session, tg_id)
    limit = await effective_user_limit(session, tg_id)
    if used >= limit:
        return GateResult(
            False,
            f"лимит ящиков: {limit} (у тебя уже {used}). "
            "Повысь тариф или попроси админа поднять лимит.",
        )

    total = (
        await session.execute(
            select(func.count(Mailbox.id)).where(
                Mailbox.status.in_(["pending", "active"])
            )
        )
    ).scalar_one()
    global_max = await _setting_int(session, "global_max_mailboxes", s.GLOBAL_MAX_MAILBOXES)
    if total >= global_max:
        return GateResult(False, "сервер достиг глобального лимита ящиков, попробуй позже")
    return GateResult(True)


async def record_rate_event(session, tg_id: int, action: str = "mailbox_add") -> int:
    from app.db.models import RateEvent

    now = dt.datetime.now(dt.UTC)
    session.add(RateEvent(tg_id=tg_id, action=action, ts=now))
    cutoff = now - dt.timedelta(hours=24)
    await session.execute(
        delete(RateEvent).where(RateEvent.action == action, RateEvent.ts < cutoff)
    )
    last_hour = now - dt.timedelta(hours=1)
    q = select(func.count(RateEvent.id)).where(
        RateEvent.tg_id == tg_id, RateEvent.action == action, RateEvent.ts >= last_hour
    )
    return int((await session.execute(q)).scalar_one())


async def rate_limit_ok(session, tg_id: int) -> GateResult:
    s = get_settings()
    count = await record_rate_event(session, tg_id, "mailbox_add")
    if count > s.RATE_ADD_PER_HOUR:
        return GateResult(
            False,
            f"слишком много попыток. Подожди час — лимит {s.RATE_ADD_PER_HOUR}/час.",
        )
    return GateResult(True)


async def is_approval_required(session, tg_id: int) -> bool:
    from app.db.models import Setting

    s = get_settings()
    val = await session.get(Setting, "approval_required")
    if val is None:
        return s.APPROVAL_REQUIRED
    return val.value.strip().lower() in ("1", "true", "yes", "on")


async def mailbox_exists_for_user(session, tg_id: int, host: str, imap_user: str) -> bool:
    from app.db.models import Mailbox

    row = (
        await session.execute(
            select(Mailbox.id)
            .where(Mailbox.user_id == tg_id)
            .where(func.lower(Mailbox.host) == host.lower())
            .where(func.lower(Mailbox.imap_user) == imap_user.lower())
            .limit(1)
        )
    ).scalar_one_or_none()
    return row is not None
