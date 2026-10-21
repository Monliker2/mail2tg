"""Inline-keyboard builders for the mail2tg bot.

Callback namespace (registered in handlers_extras.build_extra_router):
   prov:<key>    — provider preset menu → start the add-mailbox wizard
   prov:manual   — same, with no preset (custom IMAP host)
   prov:cancel   — cancel the wizard / go back
   mb:smtp:<mid> — start the SMTP wizard for mailbox #mid

Buttons are stateless — callbacks encode only stable ids/keys, so old
keyboards keep working as long as the underlying rows still exist.
"""
from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.bot.providers import ORDER, PROVIDERS
from app.db.models import DeliveryRecord

PROV_ICONS = {
    "gmail": "🟢 Gmail",
    "yandex": "🟡 Яндекс",
    "mailru": "🔵 Mail.ru / Инкognito",
    "icloud": "🍎 iCloud (Apple)",
    "proton": "🛡 Proton (Bridge)",
    "other": "📮 Свой сервер",
}
STATUS_ICON = {"pending": "⏳", "active": "🟢", "error": "🔴", "stopped": "⚪"}


def provider_menu_kb() -> InlineKeyboardMarkup:
    """First screen of the «подключить ящик» wizard (provider presets)."""
    rows: list[list[InlineKeyboardButton]] = []
    for key in ORDER:
        p = PROVIDERS[key]
        label = f"{PROV_ICONS.get(key, key)} · {p.name}"
        if key in ("proton", "other"):
            label = f"{PROV_ICONS[key]}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"prov:{key}")])
    rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="prov:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def preset_instructions_kb(key: str) -> InlineKeyboardMarkup:
    """After picking a preset: «Понял — подключить» / «Отмена»."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Понял, подключить", callback_data=f"prov:go:{key}")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="prov:cancel")],
        ]
    )


def records_kb(rows: list[DeliveryRecord], mode: str) -> InlineKeyboardMarkup:
    """Inline list of the user's most recent delivered messages.

    mode "reply" → button data rpl:<id>; mode "source" → src:<id>.
    """
    kb: list[list[InlineKeyboardButton]] = []
    for r in rows:
        subj = (r.subject or "(без темы)")[:44]
        date = r.created_at.strftime("%d.%m %H:%M") if r.created_at else ""
        kb.append([InlineKeyboardButton(text=f"{date} · {subj}", callback_data=f"{mode}:{r.id}")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def mailbox_smtp_kb(mid: int) -> InlineKeyboardMarkup:
    """Detail card actions for one mailbox: SMTP wizard entrypoint."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📤 Настроить исходящую печать (SMTP)", callback_data=f"mb:smtp:{mid}")],
        ]
    )
