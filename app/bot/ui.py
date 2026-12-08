"""Inline-keyboard builders for the mail2tg bot.

Callback namespace:
   prov:<key>     — provider preset menu → start the add-mailbox wizard
   prov:go:<key>  — preset accepted, continue wizard
   prov:cancel    — cancel the wizard / go back
   mb:open:<id>   — mailbox card
   mb:start:<id> / mb:stop:<id> — quick start/stop (list + card)
   mb:smtp:<mid>  — start the SMTP wizard for mailbox #mid
   mb:smtpdelask:<mid> — confirm «отключить SMTP»
   mb:smtpdelgo:<mid>  — wipe SMTP creds
   mb:delask:<id> / mb:delgo:<id> — remove mailbox
   mb:back        — back to the mailbox list
   rt:delask:<rid> / rt:delgo:<rid> — remove a route
   src:<id>       — raw .eml of a delivered mail (served from RAM cache)

Buttons are stateless — callbacks encode only stable ids/keys, so old
keyboards keep working as long as the underlying rows still exist.
"""
from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.bot.providers import ORDER, PROVIDERS

STATUS_ICON = {"pending": "⏳", "active": "🟢", "error": "🔴", "stopped": "⚪"}

PROV_ICONS = {
    "gmail": "🟢 Gmail",
    "yandex": "🟡 Яндекс",
    "mailru": "🔵 Mail.ru / Inkognito",
    "icloud": "🍎 iCloud (Apple)",
    "proton": "🛡 Proton (Bridge)",
    "other": "📮 Свой сервер",
}


def provider_menu_kb() -> InlineKeyboardMarkup:
    """First screen of the «подключить ящик» wizard (provider presets)."""
    rows: list[list[InlineKeyboardButton]] = []
    for key in ORDER:
        rows.append([InlineKeyboardButton(text=PROV_ICONS.get(key, key), callback_data=f"prov:{key}")])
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


def mailbox_smtp_kb(mid: int) -> InlineKeyboardMarkup:
    """Detail-card entrypoint to the SMTP wizard for mailbox #mid."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📤 Настроить исходящую почту (SMTP)", callback_data=f"mb:smtp:{mid}")],
        ]
    )


def delete_confirm_kb(mid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🗑 Да, удалить", callback_data=f"mb:delgo:{mid}")],
            [InlineKeyboardButton(text="↩ Отмена", callback_data=f"mb:open:{mid}")],
        ]
    )


def smtp_delete_confirm_kb(mid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔴 Да, отключить SMTP", callback_data=f"mb:smtpdelgo:{mid}")],
            [InlineKeyboardButton(text="↩ Отмена", callback_data=f"mb:open:{mid}")],
        ]
    )


def routes_kb(items: list[dict], chat_id: int | None = None, message_thread_id: int | None = None) -> InlineKeyboardMarkup:
    """Per-route remove buttons. ``items`` rows:
    {"route_id","mailbox_id","mailbox_name","status","chat_id","route_label"}."""
    kb: list[list[InlineKeyboardButton]] = []
    _seen: set[int] = set()
    for it in items:
        icon = STATUS_ICON.get(it.get("status", ""), "•")
        lab = str(it.get("route_label") or "").strip()
        chat = f"{lab[:22]} ({it['chat_id']})" if lab else str(it["chat_id"])
        if it.get("message_thread_id"):
            chat = f"топик {it['message_thread_id']} · {chat}"
        mb_label = f"#{it['mailbox_id']} · {str(it.get('mailbox_name') or '?')[:14]}"
        kb.append(
            [
                InlineKeyboardButton(
                    text=f"{icon} {mb_label} → {chat[:24]}",
                    callback_data=f"rt:delask:{it['route_id']}",
                )
            ]
        )
        mid = it["mailbox_id"]
        if (
            chat_id is not None
            and mid not in _seen
            and (int(it["chat_id"]) != int(chat_id) or it.get("message_thread_id") != message_thread_id)
        ):
            kb.append(
                [InlineKeyboardButton(
                    text="＋ Этот чат: принимать сюда",
                    callback_data=f"rt:addchat:{mid}",
                )]
            )
            _seen.add(mid)
    return InlineKeyboardMarkup(inline_keyboard=kb)


def route_delete_confirm_kb(rid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔴 Да, убрать маршрут", callback_data=f"rt:delgo:{rid}")],
            [InlineKeyboardButton(text="↩ Отмена", callback_data="menu:routes")],
        ]
    )


def back_to_list_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅ К списку ящиков", callback_data="mb:back")]])


# ---------------------------------------------------------------------------
# Persistent main menu (reply keyboard — stays at the bottom of the chat)
# ---------------------------------------------------------------------------

MENU_LABELS: list[tuple[str, str]] = [
    ("➕ Подключить почту", "menu:add"),
    ("📦 Мои ящики", "menu:list"),
    ("📡 Маршруты", "menu:routes"),
    ("ℹ️ Как пользоваться", "menu:help"),
    ("👤 Мой лимит", "menu:me"),
]

MENU_TEXTS = {label for label, _ in MENU_LABELS}


def reply_menu_kb():
    """The persistent bottom menu (Telegram reply keyboard)."""
    from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

    labels = [label for label, _ in MENU_LABELS]
    rows = [[KeyboardButton(text=t) for t in labels[i : i + 2]] for i in range(0, len(labels), 2)]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, one_time_keyboard=False)


def mailboxes_list_kb(rows: list) -> InlineKeyboardMarkup:
    """One mailbox button per row + quick ⏸/▶ + «подключить ещё».

    NOTE: «➕ Подключить ещё ящик» is callback ``menu:add`` (handled with the
    presser's id), NOT the text alias — it appears inside another message.
    """
    kb: list[list[InlineKeyboardButton]] = []
    for r in rows:
        if r.status == "active":
            buttons = [
                InlineKeyboardButton(text=f"#{r.id} · {r.name[:34]}", callback_data=f"mb:open:{r.id}"),
                InlineKeyboardButton(text="⏸", callback_data=f"mb:stop:{r.id}"),
            ]
        elif r.status == "pending":
            buttons = [InlineKeyboardButton(text=f"⏳ #{r.id} · {r.name[:34]} · ждёт одобрения", callback_data=f"mb:open:{r.id}")]
        else:
            buttons = [
                InlineKeyboardButton(text=f"#{r.id} · {r.name[:34]}", callback_data=f"mb:open:{r.id}"),
                InlineKeyboardButton(text="▶", callback_data=f"mb:start:{r.id}"),
            ]
        kb.append(buttons)
    kb.append([InlineKeyboardButton(text="➕ Подключить ещё ящик", callback_data="menu:add")])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def mailbox_card_kb(mid: int, *, status: str, has_smtp: bool) -> InlineKeyboardMarkup:
    """Action buttons for the single-mailbox card."""
    running = status == "active"
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="⏸ Остановить пересылку" if running else "▶ Запустить пересылку",
                callback_data=f"{'mb:stop' if running else 'mb:start'}:{mid}",
            )
        ],
        [InlineKeyboardButton(text="📂 Папки для пересылки", callback_data=f"folders:open:{mid}:0")],
        [InlineKeyboardButton(text="📥 IMAP: перенастроить (входящие)", callback_data=f"mb:imap:{mid}")],
    ]
    if has_smtp:
        rows.append([InlineKeyboardButton(text="📤 SMTP: перенастроить", callback_data=f"mb:smtp:{mid}")])
        rows.append([InlineKeyboardButton(text="🔴 Отключить SMTP", callback_data=f"mb:smtpdelask:{mid}")])
    else:
        rows.append([InlineKeyboardButton(text="📤 Настроить SMTP (ответы)", callback_data=f"mb:smtp:{mid}")])
    rows.append([InlineKeyboardButton(text="🗑 Удалить ящик", callback_data=f"mb:delask:{mid}")])
    rows.append([InlineKeyboardButton(text="⬅ К списку ящиков", callback_data="mb:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
