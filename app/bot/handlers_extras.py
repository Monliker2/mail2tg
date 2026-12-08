"""Extra user-facing handlers: raw-.eml delivery (button), /mailbox smtp wizard, /help.

Reply UX: answering a delivered mail is done ONLY by replying (swipe left) to
the bot's mail message — see app/bot/inline_reply.py (reads the hidden
`mail2tg:<record_id>` tag from the QUOTED bot message and sends the SMTP
reply directly). No /reply command, no «reply» button.

Raw .eml: the ONLY way is the «📄 Исходник» button that ships with each
delivered letter (see app/delivery/deliver.py).  There is no /source command
and no «pick from a list» screen anymore — the raw bytes live only in the
bounded RAM cache (app/delivery/rawcache.py), are NOT written to disk, and
are **purged from RAM right after the .eml file is sent** (explicit ask —
the bot keeps no plaintext mail at rest nor in memory longer than needed).
"""
from __future__ import annotations

import logging

from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app.bot import runtime
from app.bot.state import AddSmtp, EditImap
from app.crypto import encrypt_secret
from app.db.database import get_session_factory
from app.db.models import Mailbox, User
from app.imap.manager import ImapAuthError, ImapConnError, test_connection
from sqlalchemy import select

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# raw .eml delivery (button on the delivered letter)
# ---------------------------------------------------------------------------


async def _send_eml(message: Message, rec, data: bytes) -> None:
    """Send the raw .eml file, then purge it from the RAM cache."""
    from aiogram.types import BufferedInputFile

    bot = runtime.app.bot if runtime.app is not None else None
    if bot is None:
        await message.answer("❌ Бот не инициализирован.")
        return
    name = (rec.subject or "message").replace("/", "_")[:60] + ".eml"
    sent = False
    try:
        await bot.send_document(
            message.chat.id,
            document=BufferedInputFile(data, filename=name),
            message_thread_id=message.message_thread_id,
        )
        sent = True
    except Exception as e:  # noqa: BLE001
        log.warning("source send failed: %s", e)
        await message.answer(f"❌ Не удалось отправить файл: {str(e)[:120]}")
    if sent:
        # User explicitly asked to remove the raw after delivery.
        from app.delivery import rawcache

        rawcache.remove(rec.id)


async def cb_source(query: CallbackQuery) -> None:
    """src:<id> — send the raw .eml once, then purge it from RAM.

    RAM LRU first; on a miss (restart / eviction) ``read_eml_fallback``
    pulls the raw from IMAP by UID with the mailbox's own credentials,
    so the button keeps working as long as the message is still in its
    IMAP folder.  Ownership checked via get_record (tg-scoped).  ACKed
    immediately, so the button spinner disappears while the IMAP fetch /
    file upload runs.
    """
    from app.delivery.records import get_record, read_eml_fallback

    rec_id = int(query.data.split(":", 1)[1])
    tg = query.from_user.id
    rec = await get_record(rec_id, tg)
    if rec is None or rec.tg_id != tg:
        await query.answer("письмо не найдено")
        return
    data = await read_eml_fallback(rec)
    if not data:
        await query.answer(
            "нет исходника: кэш пуст, а с IMAP не скачалось "
            "(ящик недоступен или письмо удалено на сервере)"
        )
        return
    if query.message is None or not hasattr(query.message, "answer"):
        return
    await query.answer("Отправляю…")  # ack immediately; spinner goes away
    await _send_eml(query.message, rec, data)  # type: ignore[arg-type]


async def cb_mailbox_smtp(query: CallbackQuery, state: FSMContext) -> None:
    """mb:smtp:<mid> — start the SMTP wizard for one mailbox.

    NOTE: owns-ship check happens inside cmd_mailbox_smtp against
    ``query.from_user.id`` (the presser), NOT the message author (which is
    the bot itself for inline keyboards).
    """
    from app.bot.handlers import _safe_msg_answer

    mid = int(query.data.split(":", 2)[2])
    tg = query.from_user.id
    await query.answer()
    if query.message is None or not hasattr(query.message, "answer"):
        return
    await _safe_msg_answer(query.message, f"📤 SMTP для ящика #{mid}:")
    await cmd_mailbox_smtp_tg(query.message, tg, mid, state)


# ---------------------------------------------------------------------------
# /mailbox smtp <id> wizard
# ---------------------------------------------------------------------------


async def _smtp_setup_allowed(tg_id: int) -> bool:
    """Outgoing-mail setup is allowed if the global SMTP switch is on and the
    user is not banned (the reply itself is re-checked at send time)."""
    from app.db.models import Setting

    async with get_session_factory()() as s:
        u = await s.get(User, tg_id)
        if u is None or u.status != "active":
            return False
        row = (
            await s.execute(select(Setting).where(Setting.key == "smtp_replies_enabled"))
        ).scalar_one_or_none()
    if row is None:
        return True  # default-on; inline-reply also re-checks global settings
    return row.value.strip().lower() in ("1", "true", "yes", "on")


async def cmd_mailbox_smtp(message: Message, state: FSMContext, rest: list[str]) -> None:
    if not rest or not rest[0].lstrip("#").isdigit():
        await message.answer("Формат: `/mailbox smtp <id>` — id видно в «📦 Мои ящики»")
        return
    mid = int(rest[0])
    tg = message.from_user.id
    await cmd_mailbox_smtp_tg(message, tg, mid, state)


async def cmd_mailbox_smtp_tg(message, tg: int, mid: int, state: FSMContext) -> None:
    """Owner-checked start of the SMTP wizard (message, owner tg, mailbox id)."""
    if not await _smtp_setup_allowed(tg):
        await message.answer(
            "❌ Исходящая почта (ответы) сейчас выключены или аккаунт заблокирован."
        )
        return
    async with get_session_factory()() as s:
        mb = await s.get(Mailbox, mid)
        if mb is None or mb.user_id != tg:
            await message.answer("❌ Ящик не найден или не твой.")
            return
    await message.answer(
        f"📤 Настройка исходящей почты (SMTP) для ящика #{mid}. "
        "Нужна, чтобы отвечать на письма (reply на письмо).\n"
        "/cancel — отмена.\n\n"
        "Шаг 1. SMTP-хост (например smtp.yandex.ru):"
    )
    await state.update_data(mailbox_id=mid)
    await state.set_state(AddSmtp.host)


async def wiz_smtp_host(message: Message, state: FSMContext) -> None:
    t = (message.text or "").strip()
    if not t or " " in t:
        await message.answer("Одной строкой хост, напр. `smtp.yandex.ru`")
        return
    await state.update_data(host=t)
    await message.answer("Шаг 2. Порт (465 = SSL, 587 = STARTTLS; по умолчанию 587):")
    await state.set_state(AddSmtp.port)


async def wiz_smtp_port(message: Message, state: FSMContext) -> None:
    t = (message.text or "").strip()
    if t in ("", "587"):
        port = 587
    elif not t.isdigit() or not (1 <= int(t) <= 65535):
        await message.answer("Числовой порт (1-65535), напр. 587 или 465")
        return
    else:
        port = int(t)
    await state.update_data(port=port)
    await message.answer("Шаг 3. TLS: ssl / starttls / off (по умолчанию starttls)")
    await state.set_state(AddSmtp.tls)


async def wiz_smtp_tls(message: Message, state: FSMContext) -> None:
    t = (message.text or "").strip().lower()
    tls = t if t in ("ssl", "starttls", "off") else "starttls"
    await state.update_data(tls=tls)
    await message.answer("Шаг 4. Логин (обычно тот же e-mail):")
    await state.set_state(AddSmtp.login)


async def wiz_smtp_login(message: Message, state: FSMContext) -> None:
    t = (message.text or "").strip()
    if not t:
        await message.answer("Логин")
        return
    await state.update_data(smtp_user=t)
    await message.answer(
        "Шаг 5. Пароль SMTP (внешний/аппликационный пароль, если провайдер требует):"
    )
    await state.set_state(AddSmtp.password)


async def wiz_smtp_password(message: Message, state: FSMContext) -> None:
    pw = (message.text or "").strip()
    data = await state.get_data()
    await state.clear()
    host, port = data["host"], int(data["port"])
    tls = data["tls"]
    su = data["smtp_user"]
    if len(pw) < 4:
        await message.answer("Слишком короткий — отмена. `/mailbox smtp <id>`")
        return
    starttls = bool(tls == "starttls")
    try:
        from app.security import mailhost

        mailhost.check_mail_host(host, int(port))
    except Exception as e:  # noqa: BLE001 — SSRF/allowlist guard
        await message.answer(f"❌ SMTP не сохранён: {str(e)[:240]}")
        return
    # mailbox id captured when the wizard started (cmd_mailbox_smtp_tg /
    # callback puts it into FSM data). Fallback: single-mailbox user still works.
    mid = data.get("mailbox_id")
    tg = message.from_user.id
    async with get_session_factory()() as s:
        if mid is not None:
            mb = await s.get(Mailbox, int(mid))
        else:
            rows = (
                await s.execute(select(Mailbox).where(Mailbox.user_id == tg)).scalars()
            ).all()
            mb = rows[0] if rows else None
        if mb is None or mb.user_id != tg:
            await message.answer("Ящик не найден или это не твой.")
            return
        mb.smtp_host = host
        mb.smtp_port = port
        mb.smtp_starttls = starttls
        mb.smtp_user = su
        mb.smtp_pass_encrypted = encrypt_secret(pw)
        mb.smtp_from = su
        mb_id = mb.id
        await s.commit()
    await message.answer(
        f"✅ SMTP сохранён для ящика #{mb_id}.\n"
        f"host: {host}:{port} · tls: {tls}\n"
        "Теперь ответы (reply на письмо) уходят с этого адреса."
    )


async def cmd_smtp(message: Message, state: FSMContext) -> None:
    """Legacy one-word form of /mailbox smtp — same wizard."""
    args = [p for p in (message.text or "").split()[1:] if p != "/smtp"]
    await cmd_mailbox_smtp(message, state, args)


# ---------------------------------------------------------------------------
# /mailbox imap <id> — reconfigure incoming (IMAP) settings of an existing box
# ---------------------------------------------------------------------------


async def cb_mailbox_imap(query: CallbackQuery, state: FSMContext) -> None:
    """mb:imap:<mid> — start the IMAP (incoming) wizard for one mailbox."""
    from app.bot.handlers import _safe_msg_answer

    mid = int(query.data.split(":", 2)[2])
    tg = query.from_user.id
    await query.answer()
    if query.message is None or not hasattr(query.message, "answer"):
        return
    await _safe_msg_answer(query.message, f"📥 IMAP (входящие) для ящика #{mid}:")
    await cmd_mailbox_imap_tg(query.message, tg, mid, state)


async def cmd_mailbox_imap(message: Message, state: FSMContext, rest: list[str]) -> None:
    if not rest or not rest[0].lstrip("#").isdigit():
        await message.answer("Формат: `/mailbox imap <id>` — id видно в «📦 Мои ящики»")
        return
    mid = int(rest[0])
    tg = message.from_user.id
    await cmd_mailbox_imap_tg(message, tg, mid, state)


async def cmd_mailbox_imap_tg(message, tg: int, mid: int, state: FSMContext) -> None:
    """Owner-checked start of the IMAP-reconfigure wizard."""
    async with get_session_factory()() as s:
        mb = await s.get(Mailbox, mid)
        if mb is None or mb.user_id != tg:
            await message.answer("❌ Ящик не найден или не твой.")
            return
        cur_host, cur_port, cur_ssl = mb.host, mb.port, mb.use_ssl
        cur_user = mb.imap_user
    await message.answer(
        f"📥 Настройка входящей почты (IMAP) для ящика #{mid}. "
        "Это где бот ЧИТАЕТ письма.\n"
        "Текущие: "
        f"{cur_host}:{cur_port} (ssl={'да' if cur_ssl else 'нет'}), логин {cur_user}.\n"
        "/cancel — отмена.\n\n"
        "Шаг 1. IMAP-хост (например imap.yandex.ru):"
    )
    await state.update_data(mailbox_id=mid)
    await state.set_state(EditImap.host)


async def wiz_imap_host(message: Message, state: FSMContext) -> None:
    t = (message.text or "").strip()
    if not t or " " in t:
        await message.answer("Одной строкой хост, напр. `imap.yandex.ru`")
        return
    await state.update_data(host=t)
    await message.answer("Шаг 2. Порт (993 SSL / 143 plain; по умолчанию 993):")
    await state.set_state(EditImap.port)


async def wiz_imap_port(message: Message, state: FSMContext) -> None:
    t = (message.text or "").strip()
    if t in ("", "993"):
        port = 993
    elif not t.isdigit() or not (1 <= int(t) <= 65535):
        await message.answer("Числовой порт (1-65535), напр. 993 или 143")
        return
    else:
        port = int(t)
    await state.update_data(port=port)
    await message.answer("Шаг 3. SSL? (да/нет, по умолчанию да)")
    await state.set_state(EditImap.ssl)


async def wiz_imap_ssl(message: Message, state: FSMContext) -> None:
    t = (message.text or "").strip().lower()
    use_ssl = t not in ("нет", "no", "0", "false", "plain")
    await state.update_data(use_ssl=use_ssl)
    await message.answer("Шаг 4. Логин IMAP (обычно тот же e-mail):")
    await state.set_state(EditImap.login)


async def wiz_imap_login(message: Message, state: FSMContext) -> None:
    t = (message.text or "").strip()
    if not t:
        await message.answer("Логин")
        return
    await state.update_data(imap_user=t)
    await message.answer(
        "Шаг 5. Пароль IMAP (внешний/аппликационный пароль, если провайдер требует):"
    )
    await state.set_state(EditImap.password)


async def wiz_imap_password(message: Message, state: FSMContext) -> None:
    pw = (message.text or "").strip()
    data = await state.get_data()
    await state.clear()
    host, port = data["host"], int(data["port"])
    use_ssl = data["use_ssl"]
    imap_user = data["imap_user"]
    mid = data.get("mailbox_id")
    if len(pw) < 4:
        await message.answer("Слишком короткий — отмена. `/mailbox imap <id>`")
        return
    tg = message.from_user.id
    try:
        from app.security import mailhost

        mailhost.check_mail_host(host, int(port))
    except Exception as e:  # noqa: BLE001 — SSRF/allowlist guard
        await message.answer(f"❌ IMAP не сохранён: {str(e)[:240]}")
        return
    # live connect test, like onboarding
    import asyncio

    loop = asyncio.get_running_loop()

    def _test() -> tuple[bool, str]:
        try:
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
        await message.answer(
            f"❌ Подключение не удалось — ничего не менял.\n{reason}"
        )
        return

    async with get_session_factory()() as s:
        mb = await s.get(Mailbox, int(mid)) if mid is not None else None
        if mb is None or mb.user_id != tg:
            await message.answer("Ящик не найден или это не твой.")
            return
        mb.host = host
        mb.port = port
        mb.use_ssl = use_ssl
        mb.imap_user = imap_user
        mb.pass_encrypted = encrypt_secret(pw)
        mb.last_error = None
        mb_id = mb.id
        status = mb.status
        await s.commit()
    # restart the worker if it was running — it re-reads the DB row each cycle,
    # so new credentials apply immediately without dropping the UID watermark.
    if runtime.app is not None:
        if status == "active":
            await runtime.app.pool.stop(mb_id)
            runtime.app.pool.start(mb_id)
    await message.answer(
        f"✅ IMAP обновлён для ящика #{mb_id}. "
        f"host: {host}:{port} · ssl: {'да' if use_ssl else 'нет'}\n"
        "Старые отметки UID сохранены — старые письма повторно не пришлются."
    )


# ---------------------------------------------------------------------------
# main menu + /help instruction
# ---------------------------------------------------------------------------


def main_menu_kb():
    """The persistent bottom menu (delegate to ui.reply_menu_kb — single source)."""
    from app.bot.ui import reply_menu_kb

    return reply_menu_kb()


def help_text() -> str:
    return (
        "📖 <b>Как пользоваться ботом</b>\n\n"
        "<b>1. Подключить почту</b>\n"
        "Нажми «➕ Подключить почту» и пройди мастер (Yandex / Mail.ru / Gmail / "
        "свой сервер) — подскажу, где взять пароль приложения. Старые письма "
        "не пересылаю, только новые от момента подключения.\n\n"
        "<b>2. Ответить на письмо — свайп влево (reply)</b>\n"
        "Один раз настрой исходящую почту: «📦 Мои ящики» → на карточке «📤 SMTP» "
        "(или /mailbox smtp &lt;id&gt;). После этого просто ответь на любое моё письмо "
        "(свайп влево) — текст улетит на почту с <i>твоего</i> адреса. Письма до "
        "обновления бота (без внутренней метки) на reply не отвечаются.\n\n"
        "<b>3. Исходники (.eml)</b>\n"
        "Кнопка «📄 Исходник» прямо под письмом — отдаёт файл .eml, который "
        "можно открыть в Thunderbird/Outlook или приложить к письму. "
        "После отправки файл удаляется из памяти бота.\n\n"
        "<b>4. Маршруты</b>\n"
        "/route add &lt;id&gt; — принимать письма ящика в этот чат.\n"
        "/route list — куда сейчас уходят письма.\n\n"
        "<b>5. Лимиты</b>\n"
        "«👤 Мой лимит» — сколько ящиков у тебя и каков предел. "
        "Не хватает — попроси администратора поднять.\n\n"
        "<b>Полезное</b>\n"
        "• /cancel — отменить любой мастер\n"
        "• /me — твой статус\n"
        "• /mailbox — управление ящиками"
    )


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------


def build_extra_router():
    from aiogram import Router

    r = Router(name="mail2tg-extras")

    # SMTP wizard
    r.message(StateFilter(AddSmtp.host))(wiz_smtp_host)
    r.message(StateFilter(AddSmtp.port))(wiz_smtp_port)
    r.message(StateFilter(AddSmtp.tls))(wiz_smtp_tls)
    r.message(StateFilter(AddSmtp.login))(wiz_smtp_login)
    r.message(StateFilter(AddSmtp.password))(wiz_smtp_password)

    # IMAP (incoming) re-configuration wizard
    r.message(StateFilter(EditImap.host))(wiz_imap_host)
    r.message(StateFilter(EditImap.port))(wiz_imap_port)
    r.message(StateFilter(EditImap.ssl))(wiz_imap_ssl)
    r.message(StateFilter(EditImap.login))(wiz_imap_login)
    r.message(StateFilter(EditImap.password))(wiz_imap_password)

    # commands
    r.message(Command("smtp"), StateFilter(None))(cmd_smtp)

    # main-menu inline-keyboard entry (used by /mailbox legacy screen)
    async def _menu_cb(query: CallbackQuery, state: FSMContext) -> None:
        from app.bot import handlers as core  # local import: core imports extras too

        await query.answer()
        kind = (query.data or "").split(":", 1)[-1]
        msg = query.message
        if msg is None or not hasattr(msg, "answer"):
            return
        if kind == "add":
            await core.wizard_start(msg, state, owner_tg=query.from_user.id)
        elif kind == "list":
            await core.list_mailboxes(msg, owner_tg=query.from_user.id)
        elif kind == "routes":
            from app.bot.menu import routes_screen

            await routes_screen(msg, owner_tg=query.from_user.id)
        elif kind == "help":
            from app.bot.ui import reply_menu_kb

            await msg.answer(help_text(), parse_mode="HTML", reply_markup=reply_menu_kb())
        elif kind == "me":
            await core.cmd_me(msg)

    r.callback_query(lambda c: c.data and c.data.startswith("menu:"))(_menu_cb)

    # record callbacks (any state)
    r.callback_query(lambda c: c.data and c.data.startswith("src:"))(cb_source)
    r.callback_query(lambda c: c.data and c.data.startswith("mb:smtp:"))(cb_mailbox_smtp)
    r.callback_query(lambda c: c.data and c.data.startswith("mb:imap:"))(cb_mailbox_imap)
    return r
