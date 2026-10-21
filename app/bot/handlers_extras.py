"""Extra user-facing handlers: /reply, /source, /plans, /pay, /mailbox smtp.

Kept in a separate module so the core mailbox wizard stays untouched.
"""
from __future__ import annotations

import html
import logging
from email.utils import getaddresses

from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import select

from app.bot import runtime
from app.bot.state import AddSmtp, ReplyText
from app.config import get_settings
from app.crypto import encrypt_secret
from app.db.database import get_session_factory
from app.db.models import DeliveryRecord, Mailbox, Plan, User

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# shared: recent-records inline list
# ---------------------------------------------------------------------------


async def _recent_records(tg_id: int, limit: int = 5) -> list[DeliveryRecord]:
    factory = get_session_factory()
    async with factory() as s:
        rows = (
            (
                await s.execute(
                    select(DeliveryRecord)
                    .where(DeliveryRecord.tg_id == tg_id)
                    .order_by(DeliveryRecord.id.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        # load mailbox name for display
        mbs = {
            mb.id: mb.name
            for mb in (
                await s.execute(select(Mailbox).where(Mailbox.user_id == tg_id)).scalars()
            ).all()
        }
    for r in rows:
        r._mb_name = mbs.get(r.mailbox_id, f"#{r.mailbox_id}")  # type: ignore[attr-defined]
    return rows


def _records_kb(records: list[DeliveryRecord]) -> InlineKeyboardMarkup:
    btns: list[list[InlineKeyboardButton]] = []
    for r in records:
        date = r.created_at.strftime("%d.%m %H:%M")
        subj = (r.subject or "(без темы)")[:48]
        btns.append(
            [
                InlineKeyboardButton(text=f"{date} · {subj}", callback_data=f"rpl:{r.id}"),
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=btns)


def _source_kb(records: list[DeliveryRecord]) -> InlineKeyboardMarkup:
    btns = []
    for r in records:
        date = r.created_at.strftime("%d.%m %H:%M")
        subj = (r.subject or "(без темы)")[:48]
        btns.append([InlineKeyboardButton(text=f"[{date}] {subj}", callback_data=f"src:{r.id}")])
    return InlineKeyboardMarkup(inline_keyboard=btns)


async def cmd_reply(message: Message, state: FSMContext) -> None:
    tg = message.from_user.id
    args = [p for p in (message.text or "").split()[1:] if p != "/reply"]
    if args and args[0].lstrip("#").isdigit():
        await _reply_start(message, int(args[0].lstrip("#")), state)
        return
    records = await _recent_records(tg)
    if not records:
        await message.answer("Писем ещё не было — ответ будет доступен после первого входящего.")
        return
    await message.answer("Выбери письмо, на которое отвечаешь:\n(в ответ уходит обычная почта от твоего ящика)", reply_markup=_records_kb(records))


async def cmd_source(message: Message) -> None:
    tg = message.from_user.id
    args = [p for p in (message.text or "").split()[1:] if p != "/source"]
    if args and args[0].lstrip("#").isdigit():
        from app.delivery.records import get_record, read_eml

        rec = await get_record(int(args[0].lstrip("#")), tg)
        if rec is None:
            await message.answer("Письмо не найдено.")
            return
        data = read_eml(rec)
        if not data:
            await message.answer("Исходник (.eml) не сохранился (или файл удалён).")
            return
        await _send_eml(message, rec, data)
        return
    records = await _recent_records(tg)
    if not records:
        await message.answer("Писем ещё не было.")
        return
    await message.answer("Исходники писем (.eml) — выбери:", reply_markup=_source_kb(records))


async def _send_eml(message: Message, rec, data: bytes) -> None:
    """Send a raw .eml file via the aiogram bot (shared by /source and callback)."""
    import io

    from aiogram.types import BufferedInputFile

    bot = runtime.app.bot if runtime.app is not None else None
    if bot is None:
        return await message.answer("❌ Бот не инициализирован.")
    name = (rec.subject or "message").replace("/", "_")[:60] + ".eml"
    try:
        await bot.send_document(
            message.chat.id,
            document=BufferedInputFile(io.BytesIO(data), filename=name),
        )
    except Exception as e:  # noqa: BLE001
        log.warning("source send failed: %s", e)
        await message.answer(f"❌ Не удалось отправить файл: {str(e)[:120]}")


# ---------------------------------------------------------------------------
# /reply flow: pick record → collect text → send
# ---------------------------------------------------------------------------


async def _reply_start(message: Message, rec_id: int, state: FSMContext) -> None:
    tg = message.from_user.id
    from app.delivery.records import get_record
    from app.outbox import reply as outbox

    rec = await get_record(rec_id, tg)
    if rec is None:
        await message.answer("Письмо не найдено — оно могло удалиться с диска.")
        return
    ok, reason = await outbox.can_reply(tg, rec.mailbox_id)
    if not ok:
        await message.answer(f"❌ Отвечать нельзя: {reason}")
        return
    to_addr = _addr_from_header(rec.from_addr)
    if not to_addr:
        await message.answer("Не разобрался адрес отправителя — ответ некуда посылать.")
        return
    await state.update_data(rec_id=rec.id, mailbox_id=rec.mailbox_id, to_addr=to_addr,
                            ref=rec.message_id, subject=rec.subject)
    await message.answer(
        f"✍️ Ответ на: {rec.subject[:80]}\n"
        f"кому: {to_addr}\n"
        "Напиши текст ответа (просто текстом, один или несколько сообщений склеим, "
        "последний — и отправлю):"
    )
    await state.set_state(ReplyText.text)


def _addr_from_header(from_field: str) -> str:
    parts = getaddresses([from_field])
    return parts[0][1].strip() if parts and parts[0][1] else ""


async def reply_collect(message: Message, state: FSMContext) -> None:
    """Any text while ReplyText.text is active → send the reply."""
    data = await state.get_data()
    if not data.get("to_addr"):
        await state.clear()
        await message.answer("Сессия ответа истекла — /reply снова.")
        return
    body = (message.text or message.caption or "").strip()
    if not body:
        await message.answer("Пусто. Напиши текст или /cancel.")
        return
    await state.clear()

    async with get_session_factory()() as s:
        rec = await s.get(DeliveryRecord, data["rec_id"])
        if rec is None:
            await message.answer("Письмо пропало — /reply")
            return
        mb = rec.mailbox_id
        ref = rec.message_id or ""
        subj = rec.subject or ""
    to_addr = data["to_addr"]

    from app.outbox.reply import send_reply_safe

    tg = message.from_user.id
    ok, text = await send_reply_safe(
        tg_id=tg, mailbox_id=mb, to_addr=to_addr, body=body,
        reference_id=ref, in_reply_to=None, subject=subj,
    )
    await message.answer(("✅ " if ok else "❌ ") + text)


# ---------------------------------------------------------------------------
# inline callbacks: rpl:* src:* pay:* chk:*
# ---------------------------------------------------------------------------


async def cb_reply(query: CallbackQuery, state: FSMContext) -> None:
    rec_id = int(query.data.split(":", 1)[1])
    await query.answer()
    await _reply_start(query.message, rec_id, state)  # type: ignore[arg-type]


async def cb_source(query: CallbackQuery) -> None:
    rec_id = int(query.data.split(":", 1)[1])
    await query.answer()
    tg = query.from_user.id
    from app.delivery.records import get_record, read_eml

    rec = await get_record(rec_id, tg)
    if rec is None or rec.tg_id != tg:
        await query.message.answer("Письмо не найдено.")  # type: ignore[union-attr]
        return
    data = read_eml(rec)
    if not data:
        await query.message.answer("Исходник не сохранился.")  # type: ignore[union-attr]
        return
    await _send_eml(query.message, rec, data)  # type: ignore[arg-type]


async def cmd_plans(message: Message) -> None:
    from app.billing.payment import get_sellable_plans

    plans = await get_sellable_plans()
    if not plans:
        s = get_settings()
        hint = (
            "🛒 Платных планов нет, пока что.\n"
            + ("(оплата выключена: не настроены PLATEGA_* или WALLET_ENABLED=false)"
               if not s.WALLET_ENABLED else
               "(включить планы — задать цену в web-админке → «Платежи»)")
        )
        await message.answer(hint)
        return
    lines = []
    btns = []
    for p in plans:
        price = f"{p.price_cents // 100} ₽"
        extras = []
        extras.append(f"{p.max_mailboxes} ящ.")
        if p.smtp_replies:
            extras.append("ответы ✉️")
        if p.approval_bypass:
            extras.append("без одобрения")
        lines.append(f"• <b>{html.escape(p.name)}</b> — {', '.join(extras)} — <b>{price}</b>")
        btns.append([InlineKeyboardButton(
            text=f"Оплатить «{p.name}» · {price}", callback_data=f"pay:{p.id}"
        )])
    await message.answer("💳 Доступные планы:\n" + "\n".join(lines) + "\nПлатёж через Platega (карта/SBP).",
                         parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=btns))


async def cb_pay(query: CallbackQuery) -> None:
    from app.billing.payment import BillingError, create_payment

    plan_id = int(query.data.split(":", 1)[1])
    await query.answer("Создаю платёж…")
    try:
        pay = await create_payment(plan_id, query.from_user.id)
    except BillingError as e:
        await query.message.answer(f"❌ {e}")  # type: ignore[union-attr]
        return
    except Exception:
        log.exception("payment create failed")
        await query.message.answer("❌ Не удалось создать платёж, попробуй позже.")  # type: ignore[union-attr]
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Я оплатил — проверить", callback_data=f"chk:{pay.txn_id}")],
    ])
    await query.message.answer(  # type: ignore[union-attr]
        "💳 <b>Оплата</b>\n"
        f"Оплати по ссылке: {pay.url}\n"
        "После оплаты нажми кнопку ниже — я проверю статус и зачислю доступы.\n"
        "(webhook зачислит и сам, как только Platega подтвердит)",
        parse_mode="HTML",
        reply_markup=kb,
    )


async def cb_check(query: CallbackQuery) -> None:
    from app.billing.payment import verify_and_check_status

    txn = query.data.split(":", 1)[1]
    await query.answer("Проверяю…")
    status, note = await verify_and_check_status(query.from_user.id, txn)
    if status == "confirmed":
        from app.billing.wallet import user_effective_limit

        limit = await user_effective_limit(query.from_user.id)
        await query.message.answer(  # type: ignore[union-attr]
            f"🎉 {note}\nКвота ящиков теперь: {limit}. Напиши /me — увидишь баланс.",
        )
    else:
        await query.message.answer(note)  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# /mailbox smtp <id> wizard
# ---------------------------------------------------------------------------


async def cmd_mailbox_smtp(message: Message, state: FSMContext, rest: list[str]) -> None:
    if not rest or not rest[0].lstrip("#").isdigit():
        await message.answer("Формат: `/mailbox smtp <id>` — id из /mailbox list")
        return
    mid = int(rest[0])
    tg = message.from_user.id
    async with get_session_factory()() as s:
        mb = await s.get(Mailbox, mid)
        if mb is None or mb.user_id != tg:
            await message.answer("❌ Ящик не найден или не твой.")
            return
        if not await _plan_allows_smtp_setup(tg):
            await message.answer("❌ Твой план без прав на настройку исходящей почты (Plan.smtp_replies).")
            return
        await message.answer(
            f"📤 Настройка исходящей почты (SMTP) для ящика #{mid}.\n"
            "/cancel — отмена.\n\nШаг 1. SMTP-хост (пример: smtp.yandex.ru):"
        )
        await state.update_data(mailbox_id=mid)
        await state.set_state(AddSmtp.host)


async def _plan_allows_smtp_setup(tg_id: int) -> bool:
    s = get_settings()
    if not s.SMTP_REPLIES_ENABLED:
        return False
    async with get_session_factory()() as s2:
        u = await s2.get(User, tg_id)
        if u is None or u.status != "active":
            return False
        p = await s2.get(Plan, u.plan_id) if u.plan_id else None
        # SMTP setup is allowed for any active plan — replying is
        # still gated per-plan at send time (see app.outbox.reply).
        return p is not None


async def wiz_smtp_host(message: Message, state: FSMContext) -> None:
    t = (message.text or "").strip()
    if not t or " " in t:
        await message.answer("Одной строкой хост, напр. `smtp.yandex.ru`")
        return
    await state.update_data(host=t)
    await message.answer("Шаг 2. Порт (465 SSL / 587 STARTTLS; по умолчанию 587):")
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
    await message.answer("Шаг 5. Пароль SMTP (приложение-пароль, если провайдер его требует):")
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
    # mailbox id captured when the wizard started (cmd_mailbox_smtp / callback
    # put it into the FSM data). Fallback: single-mailbox user keeps working.
    mid = data.get("mailbox_id")
    async with get_session_factory()() as s:
        if mid is not None:
            mb = await s.get(Mailbox, int(mid))
        else:
            rows = (
                await s.execute(select(Mailbox).where(Mailbox.user_id == message.from_user.id))
            ).scalars().all()
            mb = rows[0] if rows else None
        if mb is None or mb.user_id != message.from_user.id:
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
        "Теперь /reply — отвечает с этого адреса."
    )


async def cb_mailbox_smtp(query: CallbackQuery, state: FSMContext) -> None:
    """mb:smtp:<mid> — start the SMTP wizard for one mailbox."""
    mid = int(query.data.split(":", 2)[2])
    await query.answer("Запускаю SMTP-магию")
    from app.bot.handlers import _safe_msg_answer

    await _safe_msg_answer(query.message, f"📤 SMTP для ящика #{mid}:")
    await cmd_mailbox_smtp(query.message, state, [str(mid)])  # type: ignore[arg-type]


async def cmd_smtp(message: Message, state: FSMContext) -> None:
    args = [p for p in (message.text or "").split()[1:] if p != "/smtp"]
    await cmd_mailbox_smtp(message, state, args)


# ---------------------------------------------------------------------------
# /plans · /pay shortcut (no callback needed)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------


def build_extra_router():
    from aiogram import Router

    r = Router(name="mail2tg-extras")

    # stateful text first (reply text collector)
    r.message(StateFilter(ReplyText.text))(reply_collect)
    # SMTP wizard
    r.message(StateFilter(AddSmtp.host))(wiz_smtp_host)
    r.message(StateFilter(AddSmtp.port))(wiz_smtp_port)
    r.message(StateFilter(AddSmtp.tls))(wiz_smtp_tls)
    r.message(StateFilter(AddSmtp.login))(wiz_smtp_login)
    r.message(StateFilter(AddSmtp.password))(wiz_smtp_password)

    # commands
    r.message(Command("reply"), StateFilter(None))(cmd_reply)
    r.message(Command("source"), StateFilter(None))(cmd_source)
    r.message(Command("plans"), StateFilter(None))(cmd_plans)
    r.message(Command("smtp"), StateFilter(None))(cmd_smtp)

    # callbacks (any state)
    r.callback_query(lambda c: c.data and c.data.startswith("rpl:"))(cb_reply)
    r.callback_query(lambda c: c.data and c.data.startswith("src:"))(cb_source)
    r.callback_query(lambda c: c.data and c.data.startswith("mb:smtp:"))(cb_mailbox_smtp)
    r.callback_query(lambda c: c.data and c.data.startswith("pay:"))(cb_pay)
    r.callback_query(lambda c: c.data and c.data.startswith("chk:"))(cb_check)
    return r
