"""Нормальное меню бота:

  • постоянная нижняя менюшка (reply-keyboard) — «➕ Подключить почту /
    📦 Мои ящики / 📡 Маршруты / ℹ️ Как пользоваться / 👤 Мой лимит»;
  • экран «📦 Мои ящики»: кнопка на каждый ящик + быстрый ⏸/▶;
  • экран «📡 Маршруты»: куда уходят письма, удаление маршрута;
  • карточка ящика: ⏸ Остановить / ▶ Запустить, 📤 SMTP (настроить/отключить),
    🗑 Удалить (с подтверждением), ⬅ К списку;
  • /start и фолбэк тоже дают меню (reply-keyboard), а не стену текста.

Callback-неймспейс:
  mb:open:<id>    — открыть карточку ящика
  mb:start:<id>   — запустить ящик
  mb:stop:<id>    — остановить ящик
  mb:smtpdelask:<id> / mb:smtpdelgo:<id> — отключить SMTP
  mb:delask:<id>  — спросить подтверждение удаления
  mb:delgo:<id>   — удалить
  mb:back         — назад к списку ящиков
  rt:delask:<rid> / rt:delgo:<rid> — удалить маршрут
  (mb:smtp:<id>, prov:*, src:* — в handlers_extras, как и прежде)

Важно: для inline-кнопок владелец берётся из ``query.from_user.id`` (кто
нажал), а НЕ из ``message.from_user.id`` (для inline-клавиатур это авторы
сообщения — сам бот).
"""
from __future__ import annotations

import html
import logging

from aiogram import Dispatcher, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select

from app.bot import runtime
from app.db.database import get_session_factory
from app.db.models import Mailbox

log = logging.getLogger(__name__)

# строки reply-keyboard → алиас без эмодзи (пользователь может набрать сам)
_ALIASES: dict[str, str] = {}
from app.bot.ui import MENU_LABELS  # noqa: E402

for _label, _cb in MENU_LABELS:
    _ALIASES[_label] = _cb
    _ALIASES[_label.split(" ", 1)[1]] = _cb
_ALIASES["Ящики"] = "menu:list"


def _presser(query: CallbackQuery) -> int:
    """Telegram id of the user who pressed the inline button (NOT the message author)."""
    return query.from_user.id


def _qmessage(query: CallbackQuery) -> Message | None:
    m = query.message
    if m is None:
        return None
    if not hasattr(m, "answer"):
        return None
    return m  # type: ignore[return-value]


def _own(mb: Mailbox | None, tg: int) -> bool:
    return mb is not None and mb.user_id == tg


# ---------------------------------------------------------------------------
# экраны
# ---------------------------------------------------------------------------


def _icon(status: str) -> str:
    from app.bot.ui import STATUS_ICON

    return STATUS_ICON.get(status, "•")


async def mailboxes_screen(message: Message, owner_tg: int | None = None) -> None:
    """«📦 Мои ящики» — список с кнопкой на каждый ящик."""
    from app.bot.ui import mailboxes_list_kb, reply_menu_kb

    tg = owner_tg if owner_tg is not None else message.from_user.id
    async with get_session_factory()() as session:
        rows: list[Mailbox] = (
            (await session.execute(select(Mailbox).where(Mailbox.user_id == tg).order_by(Mailbox.id)))
            .scalars()
            .all()
        )
        if not rows:
            await message.answer(
                "Ящиков пока нет.\n"
                "Нажми «➕ Подключить почту» — мастер подскажет, где взять пароль приложения.",
                reply_markup=reply_menu_kb(),
            )
            return
        lines = ["📬 <b>Мои ящики</b>"]
        for r in rows:
            line = f"{_icon(r.status)} <b>#{r.id} · {html.escape(r.name)}</b> — {r.status}"
            line += " · ✉️ SMTP ✓" if r.smtp_host else " · без SMTP"
            if r.last_error:
                line += f"\n↳ {html.escape(str(r.last_error)[:160])}"
            lines.append(line)
        lines.append("\nНажми на ящик — управление кнопками.")
        await message.answer(
            "\n".join(lines), parse_mode="HTML", reply_markup=mailboxes_list_kb(rows)
        )


async def _mailbox_card(message: Message, mid: int, owner_tg: int) -> None:
    """Карточка одного ящика с действиями. ``owner_tg`` = тот, кому показываем
    (из ``query.from_user.id`` при клике, из ``message.from_user.id`` при тексте)."""
    from app.bot.ui import mailbox_card_kb

    async with get_session_factory()() as session:
        mb = await session.get(Mailbox, mid)
        if mb is None or mb.user_id != owner_tg:
            await message.answer("Ящик не найден (или это не твой).")
            return
        name, status = mb.name, mb.status
        has_smtp = mb.smtp_host is not None
        imap_line = f"imap: {html.escape(str(mb.host))}:{mb.port} (ssl={'да' if mb.use_ssl else 'нет'}, {html.escape(str(mb.imap_user))})"
        smtp_line = (
            f"smtp: {mb.smtp_host}:{mb.smtp_port}"
            if has_smtp
            else "SMTP не настроен (ответы не работают)"
        )
        last_err = mb.last_error
        last_uid = mb.last_seen_uid
        from app.db.models import MailboxFolder
        selected = (await session.scalars(select(MailboxFolder).where(
            MailboxFolder.mailbox_id == mid, MailboxFolder.enabled.is_(True)
        ).order_by(MailboxFolder.name))).all()
        configured = await session.scalar(select(MailboxFolder.id).where(
            MailboxFolder.mailbox_id == mid).limit(1))
        folder_line = (
            "папки: " + (html.escape(", ".join(f.name for f in selected)[:1200]) or "все отключены")
            if configured is not None else f"папка: {html.escape(mb.folder)} · UID: {last_uid}"
        )
        unavailable = [f.name for f in selected if f.last_error]
        if unavailable:
            folder_line += "\n⚠️ Недоступные папки: " + html.escape(", ".join(unavailable)[:500])

    icon = _icon(status)
    await message.answer(
        f"{icon} <b>Ящик #{mid} · {html.escape(name)}</b>\n"
        f"статус: <b>{status}</b>\n"
        f"{imap_line}\n"
        f"{smtp_line}\n"
        f"{folder_line}"
        + (f"\n\n⚠️ {html.escape(str(last_err)[:200])}" if last_err else ""),
        parse_mode="HTML",
        reply_markup=mailbox_card_kb(mid, status=status, has_smtp=has_smtp),
    )


# ---------------------------------------------------------------------------
# callback-обработчики управления ящиками
# ---------------------------------------------------------------------------


async def cb_mb_open(query: CallbackQuery) -> None:
    # владелец = нажавший (query.from_user), а не автор inline-сообщения (бот)
    mid = int(query.data.split(":")[2])
    tg = _presser(query)
    await query.answer()
    msg = _qmessage(query)
    if msg is None:
        return
    await _mailbox_card(msg, mid, owner_tg=tg)


async def cb_mb_back(query: CallbackQuery) -> None:
    await query.answer("Список ящиков")
    msg = _qmessage(query)
    if msg is None:
        return
    # screen shows mailboxes of the presser (list is scoped by user)
    from app.bot.ui import mailboxes_list_kb, reply_menu_kb

    tg = _presser(query)
    async with get_session_factory()() as session:
        rows = (
            (await session.execute(select(Mailbox).where(Mailbox.user_id == tg).order_by(Mailbox.id)))
            .scalars()
            .all()
        )
    if not rows:
        await msg.answer("Ящиков пока нет.", reply_markup=reply_menu_kb())
        return
    lines = ["📬 <b>Мои ящики</b>"]
    for r in rows:
        line = f"{_icon(r.status)} <b>#{r.id} · {html.escape(r.name)}</b> — {r.status}"
        line += " · ✉️ SMTP ✓" if r.smtp_host else " · без SMTP"
        lines.append(line)
    lines.append("\nНажми на ящик — управление.")
    await msg.answer("\n".join(lines), parse_mode="HTML", reply_markup=mailboxes_list_kb(rows))


# ---------------------------------------------------------------------------
# «📡 Маршруты» — куда уходят письма + удаление
# ---------------------------------------------------------------------------


async def routes_screen(message: Message, owner_tg: int | None = None) -> None:
    """Список маршрутов юзера (ящик → чат) с удалением по кнопкам."""
    from app.bot.ui import reply_menu_kb, routes_kb
    from app.db.models import Route

    tg = owner_tg if owner_tg is not None else message.from_user.id
    async with get_session_factory()() as session:
        rows = (
            (await session.execute(select(Route).where(Route.mailbox.has(user_id=tg)).order_by(Route.id)))
            .scalars()
            .all()
        )
        mids = {r.mailbox_id for r in rows}
        mbs = (await session.execute(select(Mailbox).where(Mailbox.id.in_(mids)))).scalars().all() if mids else []
        mbmap = {m.id: m for m in mbs}
        items = []
        for r in rows:
            mb = mbmap.get(r.mailbox_id)
            items.append(
                {
                    "route_id": r.id,
                    "mailbox_id": r.mailbox_id,
                    "mailbox_name": mb.name if mb is not None else "?",
                    "status": mb.status if mb is not None else "stopped",
                    "chat_id": r.chat_id,
                    "message_thread_id": r.message_thread_id,
                    "route_label": (r.label or "").strip(),
                }
            )
    if not items:
        # No routes at all: warn that delivery is OFF, and offer one-tap
        # «add THIS chat» per the user's mailbox so the id-confusion path
        # (/route add <chat>) isn't needed.
        tg_now = owner_tg if owner_tg is not None else message.from_user.id
        async with get_session_factory()() as session:
            mine = (
                (await session.execute(select(Mailbox).where(Mailbox.user_id == tg_now).order_by(Mailbox.id)))
                .scalars()
                .all()
            )
        if mine:
            lines = "\n".join(
                f"#{m.id} · {m.name}" for m in mine
            )
            kb = [
                [InlineKeyboardButton(
                    text=f"＋ Ящик #{m.id} ({m.name[:20]}): принимать сюда",
                    callback_data=f"rt:addchat:{m.id}",
                )]
                for m in mine
            ]
            await message.answer(
                "⚠️ Маршруты отсутствуют — **письма сейчас никуда не доставляются.**\n"
                "Кнопка ниже подключит этот чат к ящику (без /route add и без id):\n\n"
                + lines,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=kb),
            )
        else:
            await message.answer(
                "Маршрутов пока нет — и ящиков нет. Подключи почту: `/mailbox add`."
            )
        return
    await message.answer(
        "📡 Куда уходят письма\n"
        "Клик по маршруту — спросит удалить.\n"
        "Кнопка «＋ Этот чат» — подключить текущий чат к ящику.",
        reply_markup=routes_kb(items, chat_id=message.chat.id, message_thread_id=message.message_thread_id if message.is_topic_message else None),
    )


async def cb_rt_delask(query: CallbackQuery) -> None:
    from app.bot.ui import route_delete_confirm_kb

    rid = int(query.data.split(":")[2])
    await query.answer()
    msg = _qmessage(query)
    if msg is None:
        return
    await msg.answer(
        f"🗑 Убрать маршрут #{rid}?\n"
        "Письма этого ящика в этот чат перестанут приходить; остальные чаты не затронуты.",
        reply_markup=route_delete_confirm_kb(rid),
    )


async def cb_rt_delgo(query: CallbackQuery) -> None:
    from app.db.models import Route

    rid = int(query.data.split(":")[2])
    tg = _presser(query)
    async with get_session_factory()() as session:
        r = await session.get(Route, rid)
        owned = r is not None and await session.scalar(
            select(Mailbox.id).where(Mailbox.id == r.mailbox_id, Mailbox.user_id == tg)
        ) is not None
        if not owned:
            await query.answer("маршрут не найден (или не твой)")
            return
        mid = r.mailbox_id
        await session.delete(r)
        await session.commit()
    await query.answer("маршрут убран")
    msg = _qmessage(query)
    if msg is not None:
        await msg.answer(f"🗑 Маршрут #{rid} (ящик #{mid}) удалён.")
        await routes_screen(msg, owner_tg=tg)


async def cb_rt_addchat(query: CallbackQuery) -> None:
    """One-tap: add the CURRENT chat as a delivery destination for mailbox <mid>.

    No /route add, no id typing — the classic mailbox-vs-chat-id mistake
    is structurally impossible on this path."""
    from app.db.models import Route

    mid = int(query.data.split(":")[2])
    tg = _presser(query)
    chat_id = query.message.chat.id
    async with get_session_factory()() as session:
        owned = (
            await session.scalar(
                select(Mailbox.id).where(Mailbox.id == mid, Mailbox.user_id == tg)
            )
        ) is not None
        if not owned:
            await query.answer("ящик не найден (или не твой)")
            return
        exists = await session.scalar(
            select(Route).where(Route.mailbox_id == mid, Route.chat_id == chat_id)
        )
        thread_id = query.message.message_thread_id if query.message.is_topic_message else None
        if exists is not None:
            exists.message_thread_id = thread_id
        else:
            label = query.message.chat.title or str(chat_id)
            session.add(Route(mailbox_id=mid, chat_id=chat_id, message_thread_id=thread_id, label=label))
        await session.commit()
    await query.answer(f"чат подключён к ящику #{mid}")
    msg = _qmessage(query)
    if msg is not None:
        await msg.answer(f"✅ Этот чат теперь будет получать письма от ящика #{mid}.")
        await routes_screen(msg, owner_tg=tg)


async def cb_mb_smtpdelask(query: CallbackQuery) -> None:
    from app.bot.ui import smtp_delete_confirm_kb

    mid = int(query.data.split(":")[2])
    tg = _presser(query)
    async with get_session_factory()() as session:
        mb = await session.get(Mailbox, mid)
        if not _own(mb, tg):
            await query.answer("не твой ящик")
            return
    await query.answer()
    msg = _qmessage(query)
    if msg is None:
        return
    await msg.answer(
        f"🔴 Отключить SMTP у ящика <b>#{mid}</b>?\n"
        "Логины/пароль SMTP будут стёрты из бота — отвечать на письма перестанет работать.",
        parse_mode="HTML",
        reply_markup=smtp_delete_confirm_kb(mid),
    )


async def cb_mb_smtpdelgo(query: CallbackQuery) -> None:
    mid = int(query.data.split(":")[2])
    tg = _presser(query)
    async with get_session_factory()() as session:
        mb = await session.get(Mailbox, mid)
        if not _own(mb, tg):
            await query.answer("не твой ящик")
            return
        mb.smtp_host = None
        mb.smtp_port = None
        mb.smtp_starttls = None
        mb.smtp_user = None
        mb.smtp_pass_encrypted = None
        mb.smtp_from = None
        await session.commit()
    await query.answer("SMTP отключён")
    msg = _qmessage(query)
    if msg is not None:
        await msg.answer(f"🔴 SMTP у ящика #{mid} отключён (креды стёрты из бота).")
        await _mailbox_card(msg, mid, owner_tg=tg)


async def cb_mb_start(query: CallbackQuery) -> None:
    mid = int(query.data.split(":")[2])
    tg = _presser(query)
    async with get_session_factory()() as session:
        if not _own(await session.get(Mailbox, mid), tg):
            await query.answer("не твой ящик")
            return
    if runtime.app is not None:
        runtime.app.pool.start(mid)
    from app.imap._syncdb import set_status

    set_status(mid, "active")
    await query.answer("▶ запущен")
    msg = _qmessage(query)
    if msg is not None:
        await _mailbox_card(msg, mid, owner_tg=tg)


async def cb_mb_stop(query: CallbackQuery) -> None:
    mid = int(query.data.split(":")[2])
    tg = _presser(query)
    async with get_session_factory()() as session:
        if not _own(await session.get(Mailbox, mid), tg):
            await query.answer("не твой ящик")
            return
    if runtime.app is not None:
        await runtime.app.pool.stop(mid)
    from app.imap._syncdb import set_status

    set_status(mid, "stopped")
    await query.answer("⏸ остановлен")
    msg = _qmessage(query)
    if msg is not None:
        await _mailbox_card(msg, mid, owner_tg=tg)


async def cb_mb_delask(query: CallbackQuery) -> None:
    from app.bot.ui import delete_confirm_kb

    mid = int(query.data.split(":")[2])
    await query.answer()
    msg = _qmessage(query)
    if msg is None:
        return
    await msg.answer(
        f"🗑 Удалить ящик <b>#{mid}</b>?\n"
        "Пропадут маршруты и история пересланных писем. Ящик на почте, конечно, останется.",
        parse_mode="HTML",
        reply_markup=delete_confirm_kb(mid),
    )


async def cb_mb_delgo(query: CallbackQuery) -> None:
    mid = int(query.data.split(":")[2])
    tg = _presser(query)
    async with get_session_factory()() as session:
        mb = await session.get(Mailbox, mid)
        if not _own(mb, tg):
            await query.answer("не твой ящик")
            return
        await session.delete(mb)  # cascade: routes + delivered
        await session.commit()
    if runtime.app is not None:
        await runtime.app.pool.stop(mid)
    await query.answer("удалён")
    msg = _qmessage(query)
    if msg is not None:
        await msg.answer(f"🗑 Ящик #{mid} удалён.")
        await mailboxes_screen(msg)


# ---------------------------------------------------------------------------
# текстуальные строки reply-keyboard
# ---------------------------------------------------------------------------


async def on_menu_text(message: Message, state: FSMContext) -> None:
    key = _ALIASES.get((message.text or "").strip())
    if key is None:
        return
    from app.bot import handlers as core
    from app.bot import handlers_extras as ex
    from app.bot.ui import reply_menu_kb

    if key == "menu:add":
        await core.wizard_start(message, state)
        return
    if key == "menu:list":
        await mailboxes_screen(message)
        return
    if key == "menu:routes":
        await routes_screen(message)
        return
    if key == "menu:help":
        await message.answer(ex.help_text(), parse_mode="HTML", reply_markup=reply_menu_kb())
        return
    if key == "menu:me":
        await core.cmd_me(message)
        return


def build_menu_router() -> Router:
    from aiogram.filters import StateFilter

    r = Router(name="mail2tg-menu")
    from app.bot.folders import build_folders_router
    r.include_router(build_folders_router())

    # reply-keyboard строки (точное совпадение; ТОЛЬКО вне FSM)
    r.message(StateFilter(None), lambda m: m.text and m.text.strip() in _ALIASES)(on_menu_text)

    # управление ящиками
    r.callback_query(lambda c: c.data and c.data.startswith("mb:open:"))(cb_mb_open)
    r.callback_query(lambda c: c.data and c.data.startswith("mb:start:"))(cb_mb_start)
    r.callback_query(lambda c: c.data and c.data.startswith("mb:stop:"))(cb_mb_stop)
    r.callback_query(lambda c: c.data and c.data.startswith("mb:smtpdelask:"))(cb_mb_smtpdelask)
    r.callback_query(lambda c: c.data and c.data.startswith("mb:smtpdelgo:"))(cb_mb_smtpdelgo)
    r.callback_query(lambda c: c.data and c.data.startswith("mb:delask:"))(cb_mb_delask)
    r.callback_query(lambda c: c.data and c.data.startswith("mb:delgo:"))(cb_mb_delgo)
    r.callback_query(lambda c: c.data == "mb:back")(cb_mb_back)

    # маршруты
    r.callback_query(lambda c: c.data and c.data.startswith("rt:delask:"))(cb_rt_delask)
    r.callback_query(lambda c: c.data and c.data.startswith("rt:delgo:"))(cb_rt_delgo)
    r.callback_query(lambda c: c.data and c.data.startswith("rt:addchat:"))(cb_rt_addchat)
    return r


def register_menu_router(dp: Dispatcher) -> None:
    dp.include_router(build_menu_router())
