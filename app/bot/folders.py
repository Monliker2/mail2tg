"""Per-mailbox folder selection. Callback payloads contain IDs, never folder names."""
from __future__ import annotations

import asyncio
import html
import logging
from collections import defaultdict
from dataclasses import replace

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton as Button, InlineKeyboardMarkup
from sqlalchemy import select

from app.bot import runtime
from app.db.database import get_session_factory
from app.db.models import Mailbox, MailboxFolder
from app.imap.manager import ImapAccount, ImapFolderError, highest_uid, list_folders

log = logging.getLogger(__name__)
_locks = defaultdict(asyncio.Lock)
PAGE_SIZE = 12
MISSING_FOLDER = "Папка отсутствует на почтовом сервере."


async def _owned(session, mid, owner):
    mb = await session.get(Mailbox, mid)
    if mb is None or mb.user_id != owner:
        raise ValueError("Ящик не найден (или это не твой).")
    return mb


async def _screen(query, mid, page):
    async with get_session_factory()() as session:
        await _owned(session, mid, query.from_user.id)
        folders = (await session.scalars(select(MailboxFolder).where(
            MailboxFolder.mailbox_id == mid).order_by(MailboxFolder.name))).all()
    page = max(0, min(page, (len(folders) - 1) // PAGE_SIZE))
    rows = [[Button(text=f"{'✅' if f.enabled else '⬜'} {'⚠️ ' if f.last_error else ''}{f.name}"[:64],
                    callback_data=f"folders:set:{mid}:{f.id}:{int(not f.enabled)}:{page}")]
            for f in folders[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]]
    nav = []
    if page:
        nav.append(Button(text="⬅", callback_data=f"folders:page:{mid}:{page - 1}"))
    if (page + 1) * PAGE_SIZE < len(folders):
        nav.append(Button(text="➡", callback_data=f"folders:page:{mid}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.extend([
        [Button(text="🔄 Обновить список", callback_data=f"folders:open:{mid}:{page}")],
        [Button(text="⬅ К ящику", callback_data=f"mb:open:{mid}")],
    ])
    text = (
        f"📂 <b>Папки ящика #{mid}</b>\n"
        "✅ — пересылать, ⬜ — не пересылать. Нажми на папку, чтобы изменить.\n\n"
        "При включении папки пересылаются только новые письма, поступившие после включения. "
        "Можно отключить все папки. Новые папки автоматически не включаются."
    )
    if any(f.last_error for f in folders):
        text += (
            "\n\n⚠️ — папка отсутствует или недоступна на сервере. "
            "Остальные папки продолжают работать. Можно отключить такую папку "
            "или восстановить её на почте — бот проверит её снова автоматически."
        )
    try:
        await query.message.edit_text(
            text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except TelegramBadRequest as exc:
        if "message is not modified" not in exc.message.lower():
            raise


async def cb_folders(query):
    parts = query.data.split(":")
    action, mid = parts[1], int(parts[2])
    await query.answer()
    async with _locks[mid]:
        try:
            async with get_session_factory()() as session:
                mb = await _owned(session, mid, query.from_user.id)
                account = ImapAccount.from_row(mb) if action != "page" else None
            page = int(parts[-1])
            if action == "page":
                await _screen(query, mid, page)
                return
            # Discover first: a failed connection must not change selection.
            names = await asyncio.to_thread(list_folders, account) if action == "open" else []
            baseline = None
            if action == "set":
                fid, enabled = int(parts[3]), bool(int(parts[4]))
                async with get_session_factory()() as session:
                    folder = await session.get(MailboxFolder, fid)
                    if folder is None or folder.mailbox_id != mid:
                        raise ValueError("Папка не найдена. Обнови список.")
                    if enabled and not folder.enabled:
                        baseline = await asyncio.to_thread(highest_uid, replace(account, folder=folder.name))
            pool = runtime.app.pool if runtime.app is not None else None
            if pool:
                await pool.stop(mid)
            try:
                async with get_session_factory()() as session:
                    mb = await _owned(session, mid, query.from_user.id)
                    existing = (await session.scalars(select(MailboxFolder).where(
                        MailboxFolder.mailbox_id == mid))).all()
                    if action == "open":
                        known = {f.name for f in existing}
                        for folder in existing:
                            if folder.name not in names:
                                folder.last_error = MISSING_FOLDER
                            elif folder.last_error == MISSING_FOLDER:
                                folder.last_error = None
                        # First use preserves the existing single-folder watermark.
                        if not existing:
                            session.add(MailboxFolder(mailbox_id=mid, name=mb.folder,
                                                      enabled=True, last_seen_uid=mb.last_seen_uid))
                            known.add(mb.folder)
                        for name in names:
                            if name not in known:
                                session.add(MailboxFolder(mailbox_id=mid, name=name, enabled=False))
                    else:
                        folder = await session.get(MailboxFolder, fid)
                        if folder is None or folder.mailbox_id != mid:
                            raise ValueError("Папка не найдена.")
                        folder.enabled = enabled
                        if baseline is not None:
                            folder.last_seen_uid = baseline
                    await session.commit()
            finally:
                if pool:
                    async with get_session_factory()() as session:
                        mb = await session.get(Mailbox, mid)
                        if mb is not None and mb.status in ("active", "error"):
                            pool.start(mid)
            await _screen(query, mid, page)
        except Exception as exc:
            log.warning("folder settings failed mb=%s: %s", mid, exc)
            if isinstance(exc, ImapFolderError):
                text = "Папка отсутствует или недоступна на почтовом сервере. Обнови список папок."
            else:
                text = str(exc) if isinstance(exc, ValueError) else "Не удалось получить папки или сохранить настройку. Проверь доступность почты и попробуй снова."
            await query.message.answer(html.escape(text), parse_mode="HTML")


def build_folders_router():
    router = Router(name="mailbox-folders")
    router.callback_query(lambda q: q.data and q.data.startswith("folders:"))(cb_folders)
    return router
