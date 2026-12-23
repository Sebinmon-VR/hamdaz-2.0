"""New supplier quotes into the library, as they arrive.

The quote watch already finds every quote in the team's inboxes. Each one is
read once here with the library's own reader (``reading.read``: one Haiku look,
about a fifth of a US cent) and filed the way the first ones were. Quotes for
no known task count too: who sells what matters either way.

Read only towards the mailboxes, and nobody is told. What came of each mail is
kept (``SupplierMailRead``), so none is paid for twice; one that could not be
read is tried again later, a few times.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import exists, or_, select, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import llm
from app.core.config import Settings
from app.models.quotewatch import QuoteMail, QuoteWatchSettings
from app.models.supplier import SupplierMailRead, SupplierOffer
from app.quotewatch.classify import QUOTE
from app.quotewatch.mailbox import ReadOnlyMailbox
from app.suppliers import fill, reading
from app.suppliers.library import Record

logger = logging.getLogger("hamdaz.suppliers.incoming")

#: One reader over every process (a session lock: the reading takes a while).
LOCK: Final = 812_432
#: Mails read per round of the quote watch, and how far back it catches up.
PER_ROUND: Final = 4
CATCH_UP: Final = timedelta(days=30)
#: After a failure: again in an hour, then two, four and eight; then left.
TRIES: Final = 5

FILED: Final = "filed"
NOT_QUOTE: Final = "not_quote"
RETRY: Final = "retry"
GAVE_UP: Final = "gave_up"


async def _waiting(session: AsyncSession, limit: int) -> list[QuoteMail]:
    now = datetime.now(UTC)
    in_library = exists().where(SupplierOffer.source_key == "mail:" + QuoteMail.message_key)
    return list((await session.scalars(
        select(QuoteMail)
        .outerjoin(SupplierMailRead, SupplierMailRead.message_key == QuoteMail.message_key)
        .where(
            QuoteMail.kind == QUOTE,
            QuoteMail.received_at >= now - CATCH_UP,
            ~in_library,
            or_(SupplierMailRead.message_key.is_(None),
                (SupplierMailRead.state == RETRY) & (SupplierMailRead.next_try_at <= now)),
        )
        .order_by(QuoteMail.received_at)
        .limit(limit)
    )).all())


def record_of(mail: QuoteMail, found: reading.Found) -> Record:
    return Record(
        source="mail", key=f"mail:{mail.message_key}", company=found.company,
        offer=found.offer or {}, state=found.state, problems=found.problems,
        details=found.details, offered_at=mail.received_at,
        about={
            "mailbox": mail.mailbox, "sender_email": mail.sender_email,
            "sender_name": (mail.sender_name or "")[:200], "subject": mail.subject,
            "web_link": mail.web_link, "files": found.files,
        },
    )


async def _note(session: AsyncSession, key: str, state: str, *, error: str | None = None,
                cost: float = 0.0) -> None:
    """What came of one mail. The caller commits."""
    row = await session.get(SupplierMailRead, key)
    if row is None:
        row = SupplierMailRead(message_key=key, tries=0, cost_usd=0)
        session.add(row)
    now = datetime.now(UTC)
    row.tries += 1
    if state == RETRY and row.tries >= TRIES:
        state = GAVE_UP
    row.state, row.error = state, (error or "")[:1000] or None
    row.cost_usd = float(row.cost_usd or 0) + cost
    row.read_at = now
    row.next_try_at = now + timedelta(hours=2 ** (row.tries - 1)) if state == RETRY else None


async def file_new(
    factory: async_sessionmaker[AsyncSession], *, box: ReadOnlyMailbox,
    model: llm.TextModel | None, settings: Settings, limit: int = PER_ROUND,
) -> int:
    """Read and file the quotes waiting, oldest first; how many were filed."""
    if model is None or not model.can_see:
        return 0
    async with factory() as held:
        if not await held.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK}):
            return 0
        try:
            return await _file(factory, box, model, settings, limit)
        except ProgrammingError:
            logger.warning("supplier library: a table is missing (migration a7d3f9b2c6e4 not run)")
            return 0
        finally:
            await held.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK})
            await held.commit()


async def _file(factory: async_sessionmaker[AsyncSession], box: ReadOnlyMailbox,
                model: llm.TextModel, settings: Settings, limit: int) -> int:
    async with factory() as session:
        if not await session.scalar(select(QuoteWatchSettings.enabled)):
            return 0  # the quote watch is off: so is this
        mails = await _waiting(session, limit)
    good: list[tuple[Record, float]] = []
    for mail in mails:
        try:
            found = await reading.read(
                box, mail.mailbox, mail.graph_message_id, model=model, settings=settings)
            why, cost = "; ".join(found.problems), found.cost_usd
        except Exception as exc:  # noqa: BLE001 - one mail must not stop the rest
            logger.warning("supplier library: a quote from %s was not read: %s", mail.supplier, exc)
            found, why, cost = None, f"{type(exc).__name__}: {exc}", 0.0
        if found is not None and found.state in (reading.OK, reading.CHECK):
            good.append((record_of(mail, found), cost))
            continue
        not_quote = found is not None and found.state == reading.NOT_QUOTE
        async with factory() as session:
            await _note(session, mail.message_key, NOT_QUOTE if not_quote else RETRY,
                        error=why, cost=cost)
            await session.commit()
    if not good:
        return 0
    try:
        async with factory() as session:
            for record, cost in good:
                await _note(session, record.key.removeprefix("mail:"), FILED, cost=cost)
            filed = await fill.save(session, [record for record, _ in good])  # commits both
    except Exception as exc:  # noqa: BLE001 - noted, so it is not read again every round
        logger.exception("supplier library: %d quotes could not be filed", len(good))
        async with factory() as session:
            for record, cost in good:
                await _note(session, record.key.removeprefix("mail:"), RETRY,
                            error=f"not filed: {exc}", cost=cost)
            await session.commit()
        return 0
    logger.info("supplier library: %d quotes added, %d joined to one already in, %d new suppliers",
                filed.offers, filed.joined, filed.suppliers_added)
    return filed.offers
