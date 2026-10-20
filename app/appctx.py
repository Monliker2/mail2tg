"""Shared runtime context wired into the bot dispatcher via workflow_data.

Handlers receive `app: App` as a named kwarg (aiogram resolves it from
workflow_data by name).
"""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot

from app.imap.worker import WorkerPool

log = logging.getLogger(__name__)


class App:
    """Aggregate of long-lived services for the whole process."""

    def __init__(self, bot: Bot, pool: WorkerPool) -> None:
        self.bot = bot
        self.pool = pool
        self._stop: asyncio.Event | None = None

    async def start_worker(self, mailbox_id: int) -> None:
        self.pool.start(mailbox_id)

    async def stop_worker(self, mailbox_id: int) -> None:
        await self.pool.stop(mailbox_id)

    async def shutdown(self) -> None:
        await self.pool.stop_all()
