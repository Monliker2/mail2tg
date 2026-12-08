"""Telegram command handlers (bot user-facing).

AIogram 3 style: plain handlers registered on the Dispatcher in
`register_handlers(dp)`. Shared services are reachable via
`app.bot.runtime.app` (set once at startup).
"""
from __future__ import annotations

import html
import logging

from aiogram import Dispatcher
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy import func, select

from app import gates
from app.bot import runtime
from app.bot.state import AddMailbox
from app.config import get_settings
from app.crypto import encrypt_secret
from app.db.database import get_session_factory
from app.db.models import Mailbox, Route, User
from app.imap._syncdb import set_status
from app.imap.manager import (
    ImapAuthError,
    ImapConnError,
    highest_uid_for,
    test_connection,
)

log = logging.getLogger(__name__)


def _admin(message: Message) -> bool:
    s = get_settings()
    return str(message.from_user.id) in s.admin_tg_id_set


# ---------------------------------------------------------------------------
# /mailbox — add | list | del | stop | start
# ---------------------------------------------------------------------------

async def cmd_mailbox(message: Message, state: FSMContext) -> None:
    parts = [p for p in (message.text or "").split() if p != "/mailbox"]
    sub = parts[0].lower() if parts else "add"
    if sub in ("add", "добавить", ""):
        await wizard_start(message, state)
    elif sub == "list":
        await list_mailboxes(message)
    elif sub == "del":
        await mailbox_del(message, parts[1:] if len(parts) > 1 else [])
    elif sub == "stop":
        await mailbox_stop_start(message, parts[1:] if len(parts) > 1 else [], start=False)
    elif sub == "start":
        await mailbox_stop_start(message, parts[1:] if len(parts) > 1 else [], start=True)
    elif sub == "smtp":
        from app.bot.handlers_extras import cmd_mailbox_smtp

        await cmd_mailbox_smtp(message, state, parts[1:] if len(parts) > 1 else [])
    elif sub == "imap":
        from app.bot.handlers_extras import cmd_mailbox_imap

        await cmd_mailbox_imap(message, state, parts[1:] if len(parts) > 1 else [])
    else:
        await message.answer(
            "подкоманды: `add · list · del <id> · stop <id> · start <id> · imap <id> · smtp <id>`",
            parse_mode="Markdown",
        )


async def wizard_start(message: Message, state: FSMContext, owner_tg: int | None = None) -> None:
    """``owner_tg``: для inline-кнопок владелец = ``query.from_user.id`` (нажавший),
    а НЕ ``message.from_user.id`` (у inline-сообщений это сам бот)."""
    tg = owner_tg if owner_tg is not None else message.from_user.id
    factory = get_session_factory()
    async with factory() as session:
        q1 = await gates.can_add_mailbox(session, tg)
        if not q1.ok:
            await message.answer(f"❌ {q1.reason}")
            return
        q2 = await gates.rate_limit_ok(session, tg)
        if not q2.ok:
            await message.answer(f"❌ {q2.reason}")
            return
    from app.bot.ui import provider_menu_kb

    await message.answer(
        "📧 Подключаем IMAP-ящик.\n"
        "Выбери провайдера — я подскажу, где взять пароль приложения:\n"
        "⚠️ Пароль останется в истории чата — переписывайтесь с ботом в личке.\n"
        "/cancel — отмена на любом шаге.",
        reply_markup=provider_menu_kb(),
    )
    await state.set_state(AddMailbox.provider)


async def _safe_msg_answer(message: object, text: str, **kw: object) -> None:
    """query.message may be InaccessibleMessage on very old updates."""
    try:
        await message.answer(text, **kw)  # type: ignore[union-attr]
    except Exception as e:  # noqa: BLE001
        log.info("reply to old update failed: %s", e)


async def cb_prov(query: CallbackQuery, state: FSMContext) -> None:
    """Provider-preset menu callbacks: prov:<key> / prov:go:<key> / prov:cancel."""
    from app.bot.providers import by_key
    from app.bot.ui import preset_instructions_kb

    data = query.data or ""
    if data == "prov:cancel":
        await state.clear()
        await query.answer("Отмена")
        await _safe_msg_answer(query.message, "❌ Отменено. /mailbox add — когда будешь готов.")
        return

    parts = data.split(":")
    if parts[0] != "prov" or len(parts) < 2:
        await query.answer()
        return
    # forms:  prov:<key>  (first tap: instructions)   |   prov:go:<key>  (confirm)
    if parts[1] == "go":
        key = parts[2]
        confirmed = True
    else:
        key = parts[1]
        confirmed = False
    prov = by_key(key)

    if confirmed:
        # user confirmed the instructions — continue the wizard
        tg = query.from_user.id
        factory = get_session_factory()
        async with factory() as session:
            q = await gates.can_add_mailbox(session, tg)
        if not q.ok:
            await state.clear()
            await query.answer("Нет доступа")
            await _safe_msg_answer(query.message, f"❌ {q.reason}")
            return
        if prov.imap_host:
            await state.update_data(host=prov.imap_host, port=prov.imap_port, use_ssl=True)
            await query.answer("Продолжаем")
            await _safe_msg_answer(
                query.message,
                f"✅ Сервер: {prov.imap_host}:{prov.imap_port} (SSL).\n"
                "Шаг 1. Логин (обычно полный e-mail):",
            )
            await state.set_state(AddMailbox.login)
        else:
            await state.update_data(host=None, port=993, use_ssl=True)
            await query.answer("Вручную")
            await _safe_msg_answer(query.message, "Шаг 1. IMAP-хост (напр. mail.example.com):")
            await state.set_state(AddMailbox.host)
        return

    # first tap on a provider: show setup instructions + confirm button
    tg = query.from_user.id
    async with get_session_factory()() as session:
        q = await gates.can_add_mailbox(session, tg)
    if not q.ok:
        await state.clear()
        await query.answer("Нет доступа")
        return
    await query.answer("Показываю инструкцию")
    await _safe_msg_answer(
        query.message,
        prov.instructions,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=preset_instructions_kb(key),
    )


async def wiz_host(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if not text or " " in text:
        await message.answer("Одной строкой хост, напр. `imap.ex.ru`")
        return
    await state.update_data(host=text)
    await message.answer("Шаг 2. Порт (993 SSL / 143 plain; по умолчанию 993):")
    await state.set_state(AddMailbox.port)


async def wiz_port(message: Message, state: FSMContext) -> None:
    text = (message.text or "").strip()
    if text in ("", "993"):
        port = 993
    else:
        if not text.isdigit() or not (1 <= int(text) <= 65535):
            await message.answer("Числовой порт (1-65535) или 993")
            return
        port = int(text)
    await state.update_data(port=port)
    await message.answer("Шаг 3. SSL? (да/нет, по умолчанию да)")
    await state.set_state(AddMailbox.ssl)


async def wiz_ssl(message: Message, state: FSMContext) -> None:
    t = (message.text or "").strip().lower()
    use_ssl = t not in ("нет", "no", "0", "false", "plain")
    await state.update_data(use_ssl=use_ssl)
    await message.answer("Шаг 4. Логин (обычно e-mail):")
    await state.set_state(AddMailbox.login)


async def wiz_login(message: Message, state: FSMContext) -> None:
    t = (message.text or "").strip()
    if not t:
        await message.answer("Введите логин")
        return
    await state.update_data(imap_user=t)
    await message.answer(
        "Шаг 5. Пароль (app-пароль IMAP-провайдера).\n"
        "Хранится зашифрованным, используется только для чтения."
    )
    await state.set_state(AddMailbox.password)


async def wiz_password(message: Message, state: FSMContext) -> None:
    pw = (message.text or "").strip()
    data = await state.get_data()
    await state.clear()
    if len(pw) < 4:
        await message.answer("Пароль слишком короткий — отмена. /mailbox add")
        return

    tg = message.from_user.id
    host, port, use_ssl = data["host"], data["port"], data["use_ssl"]
    imap_user = data["imap_user"]

    async with get_session_factory()() as session:
        dup = await gates.mailbox_exists_for_user(session, tg, host, imap_user)
    if dup:
        await message.answer("❌ Такой ящик (хост+логин) у тебя уже есть.")
        return

    await message.answer("🔗 Проверяю подключение…")
    import asyncio

    loop = asyncio.get_running_loop()

    def _test() -> tuple[bool, str]:
        try:
            from app.security import mailhost

            mailhost.check_mail_host(host, int(port))
            test_connection(host, port, use_ssl, imap_user, pw)
            return True, "ok"
        except ImapAuthError as e:
            return False, f"авторизация отклонена: {e}"
        except ImapConnError as e:
            return False, f"соединение: {e}"
        except TimeoutError:
            return False, "таймаут подключения"
        except Exception as e:  # noqa: BLE001
            return False, str(e)[:240]

    ok, reason = await loop.run_in_executor(None, _test)
    if not ok:
        await message.answer(f"❌ Подключение не удалось\n{reason}")
        return

    # Watermark at onboarding: only NEW mail from this moment on.
    # Best-effort: if it fails, still add the box with uid watermark 0.
    try:
        start_uid = await loop.run_in_executor(
            None, lambda: highest_uid_for(host, port, use_ssl, imap_user, pw)
        )
    except Exception as e:  # noqa: BLE001 — watermark is optional
        log.warning("watermark failed for %s (uid=0): %s", imap_user, e)
        start_uid = 0
    if start_uid:
        await message.answer(
            f"🕓 Старые письма не буду пересылать — только новые, "
            f"с сейчас (в INBOX было {start_uid})."
        )

    factory = get_session_factory()
    async with factory() as session:
        approval = await gates.is_approval_required(session, tg)
        mb = Mailbox(
            user_id=tg,
            name=(imap_user.split("@")[0] or host)[:120],
            host=host,
            port=port,
            use_ssl=use_ssl,
            folder="INBOX",
            imap_user=imap_user,
            pass_encrypted=encrypt_secret(pw),
            status="pending" if approval else "active",
            last_seen_uid=start_uid or 0,
        )
        session.add(mb)
        await session.flush()
        if message.chat.type == "private":
            session.add(Route(mailbox_id=mb.id, chat_id=message.chat.id, label="личный чат"))
        mb_id, mb_name = mb.id, mb.name
        owner_tg = tg
        await session.commit()

    if approval:
        await _notify_pending_mb(mb_id, mb_name, host, owner_tg)
        await message.answer(
            f"⏳ Ящик #{mb_id} отправлен на одобрение администратору.\n"
            "Увешу в этом чате, как только подтвердят."
        )
    else:
        if runtime.app is not None:
            runtime.app.pool.start(mb_id)
        await message.answer(
            f"✅ Ящик #{mb_id} подключён — входящие письма приходят в этот чат.\n"
            "Другие чаты: в нужном чате — `/route add " + str(mb_id) + "`"
        )


async def list_mailboxes(message: Message, owner_tg: int | None = None) -> None:
    tg = owner_tg if owner_tg is not None else message.from_user.id
    async with get_session_factory()() as session:
        rows = (
            await session.execute(
                select(Mailbox).where(Mailbox.user_id == tg).order_by(Mailbox.id)
            )
        ).scalars().all()
        if not rows:
            from app.bot.handlers_extras import main_menu_kb

            await message.answer(
                "Ящиков пока нет.\nНажми «➕ Подключить почту», чтобы добавить первый.",
                reply_markup=main_menu_kb(),
            )
            return
        limit = await gates.effective_user_limit(session, tg)
    from app.bot.ui import mailbox_smtp_kb

    icons = {"pending": "⏳", "active": "🟢", "error": "🔴", "stopped": "⚪"}
    lines = []
    for r in rows:
        smtp = "✉️ SMTP ✓" if r.smtp_host else "✉️ без SMTP"
        line = f"{icons.get(r.status, '•')} #{r.id} — **{html.escape(r.name)}** — {r.status} · {smtp}"
        if r.last_error:
            line += f"\n     ↳ {str(r.last_error)[:160]}"
        lines.append(line)
    await message.answer(
        "📬 Мои ящики:\n" + "\n".join(lines) + f"\n\nлимит ящиков: {limit}"
        "\nЧтобы ответить на письмо — свайпни его влево (reply). Работает там, где стоит «SMTP ✓».",
        parse_mode="Markdown",
    )
    for r in rows:
        await message.answer(
            f"#{r.id} — {html.escape(r.name)}", reply_markup=mailbox_smtp_kb(r.id)
        )


async def mailbox_del(message: Message, rest: list[str]) -> None:
    if not rest or not rest[0].lstrip("#").isdigit():
        await message.answer("Формат: `/mailbox del <id>` (id — из /mailbox list)")
        return
    mid = int(rest[0].lstrip("#"))
    if not await _check_owner(message, mid):
        return
    if runtime.app is not None:
        await runtime.app.pool.stop(mid)
    async with get_session_factory()() as session:
        mb = await session.get(Mailbox, mid)
        if mb:
            await session.delete(mb)  # cascade: routes + delivered
            await session.commit()
    await message.answer(f"🗑 Ящик #{mid} удалён.")


async def mailbox_stop_start(message: Message, rest: list[str], *, start: bool) -> None:
    if not rest or not rest[0].lstrip("#").isdigit():
        await message.answer(f"Формат: `/mailbox {'start' if start else 'stop'} <id>`")
        return
    mid = int(rest[0].lstrip("#"))
    if not await _check_owner(message, mid):
        return
    if not set_status(mid, "active" if start else "stopped"):
        await message.answer("ящик не найден")
        return
    if runtime.app is not None:
        if start:
            runtime.app.pool.start(mid)
        else:
            await runtime.app.pool.stop(mid)
    await message.answer(f"{'▶ запущен' if start else '⏸ остановлен'} #{mid}")


async def _check_owner(message: Message, mid: int) -> bool:
    async with get_session_factory()() as session:
        row = (await session.execute(select(Mailbox).where(Mailbox.id == mid))).scalar_one_or_none()
    if row is None:
        await message.answer("Ящик не найден.")
        return False
    if row.user_id != message.from_user.id:
        await message.answer("❌ Это не твой ящик.")
        return False
    return True


# ---------------------------------------------------------------------------
# /route — add | list
# ---------------------------------------------------------------------------

async def cmd_route(message: Message) -> None:
    parts = [p for p in (message.text or "").split() if p != "/route"]
    sub = parts[0].lower() if parts else ""
    if sub == "add":
        if len(parts) < 2 or not parts[1].lstrip("#").isdigit():
            await message.answer(
                "В этом чате отправь: `/route add <id_ящика>` (id — из /mailbox list)"
            )
            return
        mid = int(parts[1].lstrip("#"))
        tg = message.from_user.id
        async with get_session_factory()() as session:
            mb = (await session.execute(select(Mailbox).where(Mailbox.id == mid))).scalar_one_or_none()
            if mb is None or mb.user_id != tg:
                # Helpful error: show the user's own mailboxes so the
                # mailbox-id vs chat-id confusion (very common) self-corrects.
                mine = (
                    await session.execute(select(Mailbox).where(Mailbox.user_id == tg))
                ).scalars().all()
                if mine:
                    lines = " · ".join(f"#{m.id} {html.escape(m.name)}" for m in mine)
                    await message.answer(
                        f"❌ Ящика #{mid} нет (или это не твой). "
                        f"ВНИМАНИЕ: это ID ящика, а не ID чата.\n"
                        f"Твои ящики: {lines}\n"
                        f"Повтори с нужным: `/route add <id>`"
                    )
                else:
                    await message.answer(
                        f"❌ Ящиков пока не подключено — начни с `/mailbox add` "
                        "(601721138 — это ID чата, а не ящика)." if mid == message.chat.id
                        else f"❌ Ящиков пока не подключено — начни с `/mailbox add`."
                    )
                return
            chat_id = message.chat.id
            exists = (
                await session.execute(
                    select(Route).where(Route.mailbox_id == mid, Route.chat_id == chat_id)
                )
            ).scalar_one_or_none()
            thread_id = message.message_thread_id if message.is_topic_message else None
            if exists is not None:
                exists.message_thread_id = thread_id
            else:
                session.add(Route(mailbox_id=mid, chat_id=chat_id, message_thread_id=thread_id, label=message.chat.title or str(chat_id)))
            await session.commit()
        await message.answer(f"✅ Чат подключён к ящику #{mid} — новые письма будут приходить сюда.")
    elif sub == "list":
        tg = message.from_user.id
        async with get_session_factory()() as session:
            mbs = (await session.execute(select(Mailbox).where(Mailbox.user_id == tg))).scalars().all()
            if not mbs:
                await message.answer("Ящиков нет.")
                return
            lines = []
            for mb in mbs:
                routes = (await session.execute(select(Route).where(Route.mailbox_id == mb.id))).scalars().all()
                dests = ", ".join((str(r.chat_id) + (f" / топик {r.message_thread_id}" if r.message_thread_id else "")) for r in routes) or "—"
                lines.append(f"#{mb.id} {html.escape(mb.name)} → {dests}")
            await message.answer("📡 Маршруты:\n" + "\n".join(lines))
    else:
        await message.answer("Команды: `/route add <id>` (из нужного чата) · `/route list`")


# ---------------------------------------------------------------------------
# /cancel — FSM escape hatch
# ---------------------------------------------------------------------------

async def cmd_cancel(message: Message, state: FSMContext) -> None:
    if await state.get_state() is not None:
        await state.clear()
        await message.answer("Отменено. /mailbox add — когда будешь готов.")
    else:
        await message.answer("Нечего отменять.")


# ---------------------------------------------------------------------------
# /help
# ---------------------------------------------------------------------------

async def cmd_help(message: Message) -> None:
    from app.bot.handlers_extras import help_text
    from app.bot.ui import reply_menu_kb

    await message.answer(help_text(), parse_mode="HTML", reply_markup=reply_menu_kb())


# ---------------------------------------------------------------------------
# admin quick commands (full control is in the web panel)
# ---------------------------------------------------------------------------

async def cmd_admin(message: Message) -> None:
    if not _admin(message):
        await message.answer("⛔ Только для администратора.")
        return
    parts = [p for p in (message.text or "").split() if not p.startswith("/")]
    if not parts:
        await message.answer(
            "Админ-команды в боте:\n"
            "• `/admin approve <id>` / `/admin reject <id>`\n"
            "• `/admin limit <tg_id> <n>` — лимит ящиков юзеру\n"
            "• `/admin ban <tg_id>` / `/admin unban <tg_id>`\n\n"
            "Всё остальное — в web-панели."
        )
        return
    cmd, arg = parts[0], (parts[1] if len(parts) > 1 else "")

    if cmd in ("approve", "reject") and arg.lstrip("#").isdigit():
        mid = int(arg.lstrip("#"))
        ok, reason = await admin_decide(mb_id=mid, approve=(cmd == "approve"))
        if ok:
            await message.answer(f"✅ #{mid} {'одобрен' if cmd == 'approve' else 'отклонён'}")
        else:
            await message.answer(f"❌ {reason}")
        return

    if cmd == "limit" and len(parts) >= 3:
        try:
            tg = int(parts[1])
            n = int(parts[2])
        except ValueError:
            await message.answer("нужны числа: /admin limit <tg_id> <n>")
            return
        async with get_session_factory()() as session:
            u = await session.get(User, tg)
            if u is None:
                await message.answer("юзер не найден (он ещё не писал боту?)")
                return
            u.per_user_max_mailboxes = n
            await session.commit()
        await message.answer(f"лимит юзера {tg} = {n}")
        return

    if cmd in ("ban", "unban") and arg.isdigit():
        tg = int(arg)
        async with get_session_factory()() as session:
            u = await session.get(User, tg)
            if u is None:
                await message.answer("юзер не найден")
                return
            u.status = "active" if cmd == "unban" else "banned"
            await session.commit()
            if cmd == "ban":
                mbs = (await session.execute(select(Mailbox.id).where(Mailbox.user_id == tg))).scalars().all()
        if cmd == "ban" and runtime.app is not None:
            for rmid in mbs:
                await runtime.app.pool.stop(rmid)
        await message.answer(f"{'⛔ забанен' if cmd == 'ban' else '✅ разбанен'} {tg}")
        return

    await message.answer("Неизвестная команда. /admin — справка.")


async def admin_decide(*, mb_id: int, approve: bool) -> tuple[bool, str]:
    factory = get_session_factory()
    async with factory() as session:
        mb = await session.get(Mailbox, mb_id)
        if mb is None:
            return False, "ящик не найден"
        if mb.status != "pending":
            return False, f"ящик уже в статусе {mb.status}"
        owner = mb.user_id
        if approve:
            total = (
                await session.execute(
                    select(func.count(Mailbox.id)).where(
                        Mailbox.status.in_(["pending", "active"])
                    )
                )
            ).scalar_one()
            if total > get_settings().GLOBAL_MAX_MAILBOXES:
                mb.status = "stopped"
                await session.commit()
                return False, "глобальный лимит исчерпан — ящик остановлен"
            mb.status = "active"
        else:
            mb.status = "stopped"
        await session.commit()

    if approve and runtime.app is not None:
        runtime.app.pool.start(mb_id)
        bot = runtime.app.bot
        try:
            await bot.send_message(owner, f"✅ Твой ящик #{mb_id} одобрен — письма идут.")
        except Exception as e:  # noqa: BLE001
            log.warning("owner notify failed: %s", e)
    return True, ""


async def _notify_pending_mb(mb_id: int, name: str, host: str, owner_tg: int) -> None:
    """Push a pending-mailbox notification to each configured admin TG id."""
    s = get_settings()
    if runtime.app is None:
        return
    text = (
        "⏳ **Новый ящик ждёт одобрения**\n"
        f"юзер: {owner_tg}\n"
        f"ящик: #{mb_id} {html.escape(name)} ({html.escape(host)})\n\n"
        f"`/admin approve {mb_id}` — одобрить\n"
        f"`/admin reject {mb_id}` — отклонить"
    )
    for aid in s.admin_tg_id_set:
        try:
            await runtime.app.bot.send_message(int(aid), text, parse_mode="Markdown")
        except Exception as e:  # noqa: BLE001
            log.warning("admin notify → %s failed: %s", aid, e)


# ---------------------------------------------------------------------------
# /me — self service: who am I, my quota
# ---------------------------------------------------------------------------

async def cmd_me(message: Message) -> None:
    tg = message.from_user.id
    s = get_settings()
    async with get_session_factory()() as session:
        u = (await session.execute(select(User).where(User.tg_id == tg))).scalar_one_or_none()
        used = await gates.user_active_mailboxes(session, tg)
        limit = await gates.effective_user_limit(session, tg)
    status = u.status if u else "active"
    lines = [
        f"👤 ты: {tg}",
        f"статус: {status}" + (" (админ)" if tg in s.admin_tg_id_set else ""),
        f"ящики: {used}/{limit}",
    ]
    await message.answer("\n".join(lines))


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------

def register_handlers(dp: Dispatcher) -> None:
    dp.include_router(build_router())


def build_router():
    from aiogram import Router
    from aiogram.filters import StateFilter

    r = Router(name="mail2tg")

    # FSM wizard steps (strict state)
    r.message(StateFilter(AddMailbox.host))(wiz_host)
    r.message(StateFilter(AddMailbox.port))(wiz_port)
    r.message(StateFilter(AddMailbox.ssl))(wiz_ssl)
    r.message(StateFilter(AddMailbox.login))(wiz_login)
    r.message(StateFilter(AddMailbox.password))(wiz_password)

    # provider-preset menu (any state)
    r.callback_query(lambda c: c.data and c.data.startswith("prov:"))(cb_prov)

    # commands (work in any state; while the wizard is active the plain-message
    # FSM route above still wins, and /cancel always exits the state)
    r.message(Command("mailbox"), StateFilter("*"))(cmd_mailbox)
    r.message(Command("route"), StateFilter("*"))(cmd_route)
    r.message(Command("cancel"), StateFilter("*"))(cmd_cancel)
    r.message(Command("help"), StateFilter("*"))(cmd_help)
    r.message(Command("me"), StateFilter("*"))(cmd_me)
    r.message(Command("admin"), StateFilter("*"))(cmd_admin)
    return r
