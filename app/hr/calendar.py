"""HR's holiday and notice calendar.

HR writes it; everybody reads it. The dashboard asks one question, "what
should I know about right now?", and :func:`upcoming` answers it. That means
every entry whose window (``show_from`` through ``ends_on``) covers today, on
the viewer's office calendar, plus the next holiday after them so the card is
never empty when something is coming.

**Whose office.** Payroll records each employee's country, and that is the
only place in the system that knows it. Somebody not on payroll gets every
office's entries, each labelled with its office. Hiding a holiday from a person
it might apply to is worse than showing a Dubai holiday in Kochi.

**The pop-up** shows once per person. Moving an entry's dates or office clears
who has seen it, so a holiday that moves is announced again. Fixing a typo in
the title does not.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import delete, func, or_, select, true
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.hr.staff import office_today
from app.models.hr_calendar import CalendarKind, HrCalendarEntry, HrCalendarSeen, Office
from app.models.payroll import PayrollEmployee
from app.models.user import User

#: How long before a holiday it starts showing, unless HR picks another day.
HOLIDAY_LEAD_DAYS = 14
#: The longest an entry may run. A year is generous for a notice and absurd
#: for a holiday, and stops a mistyped year from producing a decade-long one.
MAX_SPAN_DAYS = 366


class CalendarError(Exception):
    """A calendar change was refused. Safe to show a user."""


@dataclass
class EntryInput:
    kind: CalendarKind
    title: str
    starts_on: date
    ends_on: date | None
    details: str | None
    office: Office
    show_from: date | None
    popup: bool


def default_show_from(kind: str, starts_on: date, today: date) -> date:
    """A holiday shows two weeks ahead; a notice shows from the day it is posted."""
    if kind == CalendarKind.HOLIDAY:
        return starts_on - timedelta(days=HOLIDAY_LEAD_DAYS)
    return min(today, starts_on)


def _clean(data: EntryInput, today: date) -> EntryInput:
    title = " ".join(data.title.split())
    if not title:
        raise CalendarError("Give it a name.")
    ends_on = data.ends_on or data.starts_on
    if ends_on < data.starts_on:
        raise CalendarError("The last day is before the first day.")
    if (ends_on - data.starts_on).days >= MAX_SPAN_DAYS:
        raise CalendarError("That runs for over a year. Check the dates.")
    show_from = data.show_from or default_show_from(data.kind, data.starts_on, today)
    if show_from > ends_on:
        raise CalendarError(
            "It would start showing after its last day, so nobody would see it. "
            "Pick an earlier 'show from' date."
        )
    details = (data.details or "").strip() or None
    return EntryInput(
        kind=data.kind,
        title=title,
        starts_on=data.starts_on,
        ends_on=ends_on,
        details=details,
        office=data.office,
        show_from=show_from,
        popup=data.popup,
    )


# ── reading ────────────────────────────────────────────────────────────


async def office_of(session: AsyncSession, user_id: uuid.UUID) -> str | None:
    """The viewer's office, from their payroll record. None when not on payroll."""
    return await session.scalar(
        select(PayrollEmployee.country).where(PayrollEmployee.user_id == user_id)
    )


def _for_office(office: str | None):
    """Entries for everyone, plus the viewer's own office. All of them when unknown."""
    if office is None:
        return true()
    return HrCalendarEntry.office.in_([Office.ALL.value, office])


@dataclass
class Upcoming:
    today: date
    office: str | None
    showing: list[HrCalendarEntry]
    seen: set[uuid.UUID]
    next_holiday: HrCalendarEntry | None


async def upcoming(session: AsyncSession, user: User) -> Upcoming:
    today = office_today()
    office = await office_of(session, user.id)
    showing = list(
        (
            await session.scalars(
                select(HrCalendarEntry)
                .where(
                    HrCalendarEntry.show_from <= today,
                    HrCalendarEntry.ends_on >= today,
                    _for_office(office),
                )
                .order_by(HrCalendarEntry.starts_on, HrCalendarEntry.created_at)
            )
        ).all()
    )
    ids = [e.id for e in showing]
    seen: set[uuid.UUID] = set()
    if ids:
        seen = set(
            (
                await session.scalars(
                    select(HrCalendarSeen.entry_id).where(
                        HrCalendarSeen.user_id == user.id, HrCalendarSeen.entry_id.in_(ids)
                    )
                )
            ).all()
        )
    next_query = (
        select(HrCalendarEntry)
        .where(
            HrCalendarEntry.kind == CalendarKind.HOLIDAY.value,
            HrCalendarEntry.starts_on > today,
            _for_office(office),
        )
        .order_by(HrCalendarEntry.starts_on)
        .limit(1)
    )
    if ids:
        next_query = next_query.where(HrCalendarEntry.id.not_in(ids))
    next_holiday = await session.scalar(next_query)
    return Upcoming(
        today=today, office=office, showing=showing, seen=seen, next_holiday=next_holiday
    )


async def year(session: AsyncSession, year_: int, *, hr: bool) -> list[HrCalendarEntry]:
    """Every entry touching the year, in date order.

    Everybody sees every holiday, all offices. Notices are HR's until they start
    showing: one scheduled for next month may not be meant to be read yet.
    """
    first, last = date(year_, 1, 1), date(year_, 12, 31)
    query = (
        select(HrCalendarEntry)
        .where(HrCalendarEntry.starts_on <= last, HrCalendarEntry.ends_on >= first)
        .order_by(HrCalendarEntry.starts_on, HrCalendarEntry.created_at)
    )
    if not hr:
        query = query.where(
            or_(
                HrCalendarEntry.kind == CalendarKind.HOLIDAY.value,
                HrCalendarEntry.show_from <= office_today(),
            )
        )
    return list((await session.scalars(query)).all())


async def seen_counts(session: AsyncSession, ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, int]:
    ids = list(ids)
    if not ids:
        return {}
    rows = await session.execute(
        select(HrCalendarSeen.entry_id, func.count())
        .where(HrCalendarSeen.entry_id.in_(ids))
        .group_by(HrCalendarSeen.entry_id)
    )
    return {entry_id: count for entry_id, count in rows.all()}


# ── writing ────────────────────────────────────────────────────────────


async def mark_seen(session: AsyncSession, user_id: uuid.UUID, ids: Iterable[uuid.UUID]) -> None:
    ids = list(dict.fromkeys(ids))
    if not ids:
        return
    # Only ids that exist. An entry deleted while the pop-up was open would
    # otherwise fail the foreign key and lose the rest of the batch.
    real = (
        await session.scalars(select(HrCalendarEntry.id).where(HrCalendarEntry.id.in_(ids)))
    ).all()
    if not real:
        return
    await session.execute(
        insert(HrCalendarSeen)
        .values([{"entry_id": entry_id, "user_id": user_id} for entry_id in real])
        .on_conflict_do_nothing(index_elements=["entry_id", "user_id"])
    )


async def create(session: AsyncSession, *, actor: User, data: EntryInput) -> HrCalendarEntry:
    clean = _clean(data, office_today())
    entry = HrCalendarEntry(
        kind=clean.kind.value,
        title=clean.title,
        starts_on=clean.starts_on,
        ends_on=clean.ends_on,
        details=clean.details,
        office=clean.office.value,
        show_from=clean.show_from,
        popup=clean.popup,
        created_by=actor,
        updated_by=actor,
    )
    session.add(entry)
    await session.flush()
    # Whoever posted it knows about it already.
    await mark_seen(session, actor.id, [entry.id])
    return entry


async def update(
    session: AsyncSession, entry: HrCalendarEntry, *, actor: User, data: EntryInput
) -> HrCalendarEntry:
    clean = _clean(data, office_today())
    moved = (
        entry.starts_on != clean.starts_on
        or entry.ends_on != clean.ends_on
        or entry.office != clean.office.value
    )
    entry.kind = clean.kind.value
    entry.title = clean.title
    entry.starts_on = clean.starts_on
    entry.ends_on = clean.ends_on  # type: ignore[assignment]
    entry.details = clean.details
    entry.office = clean.office.value
    entry.show_from = clean.show_from  # type: ignore[assignment]
    entry.popup = clean.popup
    entry.updated_by = actor
    await session.flush()
    if moved:
        # New dates are news: everybody gets the pop-up again, except the
        # person who made the change.
        await session.execute(delete(HrCalendarSeen).where(HrCalendarSeen.entry_id == entry.id))
        await mark_seen(session, actor.id, [entry.id])
    return entry


async def remove(session: AsyncSession, entry: HrCalendarEntry) -> None:
    await session.delete(entry)
    await session.flush()
