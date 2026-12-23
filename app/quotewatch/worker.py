"""The quote watch's loop: every few minutes, each member's new inbox mail.

Polling the delta rather than a Graph subscription: several inboxes, and a
quote that waits three minutes loses nothing. One instance reads — a Postgres
advisory lock settles it — and only where ``settings.mailwatch_worker_on``
(production, unless MAILWATCH_WORKER_ENABLED says otherwise): a laptop on the
same database must not read alongside it. Off until a super admin switches it
on; the Teams half is in ``app.quotewatch.teams``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Final

from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.model import AgentModel
from app.comparison.extraction import QuoteExtractor
from app.core.config import Settings
from app.core.llm import TextModel
from app.intake.graph_mail import MailReader
from app.proposals.sharepoint import SharePointProposals
from app.quotewatch import offers, service
from app.quotewatch.mailbox import ReadOnlyMailbox
from app.suppliers import incoming

logger = logging.getLogger("hamdaz.quotewatch.worker")

#: Arbitrary, and constant: nobody else in this database uses it.
LOCK: Final = 812_419
#: Held while found quotes' prices are read (a session lock, not a
#: transaction's: the reading commits each quote on its own).
PRICES_LOCK: Final = 812_420
EVERY_SECONDS: Final = 180


class QuoteWatchWorker:
    def __init__(
        self,
        *,
        factory: async_sessionmaker[AsyncSession],
        reader: MailReader,
        model: AgentModel | None,
        sharepoint: SharePointProposals | None,
        extractor: QuoteExtractor | None = None,
        text_model: TextModel | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._factory = factory
        self._box = ReadOnlyMailbox(reader)
        self._model = model
        self._sharepoint = sharepoint
        # For reading a found quote's prices and checking them (offers.py).
        self._extractor = extractor
        self._text_model = text_model
        self._settings = settings
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="quote-watch")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        await asyncio.sleep(30)
        while True:
            await self.run_once()
            await asyncio.sleep(EVERY_SECONDS)

    async def run_once(self) -> None:
        try:
            async with self._factory() as session:
                if not await session.scalar(
                    text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": LOCK}
                ):
                    return
                row = await service.get_settings(session)
                if row.enabled:
                    report = await service.read_new(
                        session, box=self._box, model=self._model, sharepoint=self._sharepoint
                    )
                    if report.errors:
                        logger.warning("quote watch read: %s", "; ".join(report.errors))
                await session.commit()
        except ProgrammingError:
            logger.warning("quote watch: its tables are missing (migration b5d8e2f4a1c7 not run)")
        except Exception:  # noqa: BLE001 - a loop must not die
            logger.exception("quote watch pass failed")
        await self.read_prices()
        await self.fill_library()

    async def fill_library(self) -> None:
        """Every quote found, into the supplier library (app/suppliers/incoming.py)."""
        if self._settings is None:
            return
        try:
            await incoming.file_new(
                self._factory, box=self._box, model=self._text_model, settings=self._settings
            )
        except Exception:  # noqa: BLE001 - a loop must not die
            logger.exception("supplier library: adding new quotes failed")

    async def read_prices(self) -> None:
        """The found quotes' prices, read and checked, outside the read's
        transaction (a reading can take a minute). Its own lock: one reader."""
        if self._extractor is None or self._settings is None:
            return
        try:
            async with self._factory() as session:
                if not await session.scalar(
                    text("SELECT pg_try_advisory_lock(:k)"), {"k": PRICES_LOCK}
                ):
                    return
                try:
                    await offers.read_pending(
                        self._factory, box=self._box, extractor=self._extractor,
                        model=self._text_model, settings=self._settings,
                    )
                finally:
                    await session.execute(
                        text("SELECT pg_advisory_unlock(:k)"), {"k": PRICES_LOCK})
                    await session.commit()
        except Exception:  # noqa: BLE001 - a loop must not die
            logger.exception("quote watch: reading prices failed")
