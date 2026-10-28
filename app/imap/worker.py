"""Worker pool: one async task per active mailbox.

Each cycle does all blocking work in ONE executor call
(`_syncdb.poll_once`), then delivers results on the event loop.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable

from app.config import get_settings
from app.imap._syncdb import mark_delivered, mark_error, poll_once
from app.imap.manager import ImapAuthError, ImapConnError

log = logging.getLogger(__name__)

# delivery(mailbox_id, uid, raw_bytes, oversize, msg_size) -> bool
#   True  → message is settled (delivered / skipped / gave up) → watermark may advance
#   False → still retrying → worker must HOLD the watermark for the next cycle
DeliveryCallback = Callable[[int, int, bytes, bool, int], Awaitable[bool]]


class MailboxWorker:
    def __init__(self, mailbox_id: int, delivery: DeliveryCallback) -> None:
        self.mailbox_id = mailbox_id
        self.delivery = delivery
        self._task: asyncio.Task | None = None
        self._stopping = asyncio.Event()

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stopping.clear()
        self._task = asyncio.create_task(
            self._run(), name=f"mailworker-{self.mailbox_id}"
        )
        log.info("worker started for mailbox %s", self.mailbox_id)

    async def stop(self, join: bool = True) -> None:
        self._stopping.set()
        if self._task:
            self._task.cancel()
            if join:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._task
        self._task = None

    async def _run(self) -> None:
        settings = get_settings()
        loop = asyncio.get_running_loop()
        backoff = 5
        while not self._stopping.is_set():
            try:
                result = await loop.run_in_executor(None, poll_once, self.mailbox_id)
                if result is None:
                    log.info("mailbox %s row gone; worker exits", self.mailbox_id)
                    return
                status, high_uid, messages = result
                if status != "active":
                    # parked / error state — wait longer for state to change
                    await self._sleep(30)
                    continue

                all_ok = True
                for it in messages:
                    try:
                        settled = await self.delivery(
                            self.mailbox_id, it.uid, it.raw, it.oversize, it.size
                        )
                    except Exception:
                        log.exception(
                            "delivery failed mb=%s uid=%s", self.mailbox_id, it.uid
                        )
                        settled = False
                    if not settled:
                        all_ok = False
                # Only advance the UID watermark after the whole batch
                # processed, so undeliverable mails get retried next cycle.
                if messages and all_ok:
                    await loop.run_in_executor(
                        None, mark_delivered, self.mailbox_id, high_uid
                    )
                backoff = 5 if all_ok else min(backoff * 2, 300)
            except ImapAuthError as e:
                log.error("mailbox %s: auth failed: %s", self.mailbox_id, e)
                await loop.run_in_executor(None, mark_error, self.mailbox_id, str(e))
                await self._sleep(600)  # bad creds won't fix themselves
                continue
            except ImapConnError as e:
                log.warning("mailbox %s: conn error: %s", self.mailbox_id, e)
                await loop.run_in_executor(None, mark_error, self.mailbox_id, str(e))
                await self._sleep(backoff)
                backoff = min(backoff * 2, 300)
                continue
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("worker mailbox %s unexpected error", self.mailbox_id)
                with contextlib.suppress(Exception):
                    await loop.run_in_executor(
                        None, mark_error, self.mailbox_id, "internal error (see logs)"
                    )
                await self._sleep(backoff)
                backoff = min(backoff * 2, 300)
                continue
            await self._sleep(settings.POLL_INTERVAL_SECONDS)

    async def _sleep(self, seconds: int) -> None:
        try:
            await asyncio.wait_for(self._stopping.wait(), timeout=seconds)
        except TimeoutError:
            pass


class WorkerPool:
    """Manages MailboxWorkers keyed by mailbox id."""

    def __init__(self, delivery: DeliveryCallback) -> None:
        self._workers: dict[int, MailboxWorker] = {}
        self.delivery = delivery

    def start(self, mailbox_id: int) -> MailboxWorker:
        w = self._workers.get(mailbox_id)
        if w is None:
            w = MailboxWorker(mailbox_id, self.delivery)
            self._workers[mailbox_id] = w
        asyncio.ensure_future(w.start())
        return w

    async def stop(self, mailbox_id: int) -> None:
        w = self._workers.pop(mailbox_id, None)
        if w:
            await w.stop()

    async def stop_all(self) -> None:
        for mid in list(self._workers.keys()):
            await self.stop(mid)

    @property
    def active_ids(self) -> list[int]:
        return list(self._workers.keys())
