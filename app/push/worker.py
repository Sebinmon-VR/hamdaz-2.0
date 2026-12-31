"""Sends what is due: messages at their time, holidays from their day, and the
ERP's alerts as they come.

One server sends (production, or ``PUSH_WORKER_ENABLED``): a laptop on the same
database would send as well. Even two would not send one twice, see
``app.push.messages``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.push import messages

logger = logging.getLogger("hamdaz.push")

EVERY_SECONDS = 20
#: Holidays and receipts can wait a little: every ninth round, three minutes.
SLOW_ROUNDS = 9


class PushWorker:
    def __init__(self, *, factory: async_sessionmaker[AsyncSession], http: httpx.AsyncClient,
                 settings: Settings) -> None:
        self._factory = factory
        self.sender = messages.Sender(http=http, settings=settings, only=settings.push_only_list)
        self.sends_here = settings.push_worker_on
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._round = 0

    def start(self) -> None:
        if self._task is None and self.sends_here:
            self._task = asyncio.create_task(self._loop())
            logger.info("phone notifications worker started")

    def kick(self) -> None:
        """Something was written: send it now, not at the next round."""
        self._round = 0
        self._wake.set()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        await asyncio.sleep(30)
        while True:
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001 - a loop must not die
                logger.exception("phone notifications round failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=EVERY_SECONDS)
            self._wake.clear()

    async def run_once(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        slow, self._round = self._round % SLOW_ROUNDS == 0, self._round + 1
        async with self._factory() as session:
            if slow:
                await messages.make_holidays(session, now)
            await self.sender.messages(session, now)
            await self.sender.alerts(session, now)
            if slow:
                await self.sender.receipts(session, now)
