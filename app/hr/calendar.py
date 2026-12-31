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

**Selected teams and people** — the members of active teams HR ticks, plus
people picked by name — see an entry nobody else does. See
``app.hr.calendar_audience``.

**The pop-up** shows once per person. Moving an entry's dates or office clears
who has seen it, so a holiday that moves is announced again. Fixing a typo in
the title does not.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.hr import calendar_audience as audience
from app.hr.staff import office_today
from app.models.hr_calendar import (
    CalendarKind,
    HrCalendarEntry,
    HrCalendarMailed,
    HrCalendarPerson,
    HrCalendarSeen,
    HrCalendarTeam,
    Office,
)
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
    #: Only read when ``office`` is SELECTED.
    team_ids: list[uuid.UUID] = field(default_factory=list)
    user_ids: list[uuid.UUID] = field(default_factory=list)
    email: bool = False
    #: To their phones, from show_from; and a reminder the day before.
    push: bool = False
    push_before: bool = False


def default_show_from(kind: str, starts_on: date, today: date) -> date:
    """A holiday shows two weeks ahead; a notice shows from the day it is posted."""
    if kind == CalendarKind.HOLIDAY:
        return starts_on - timedelta(days=HOLIDAY_LEAD_DAYS)
    return min(today, starts_on)


async def _clean(session: AsyncSession, data: EntryInput, today: date) -> EntryInput:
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
    team_ids: list[uuid.UUID] = []
    user_ids: list[uuid.UUID] = []
    if data.office == Office.SELECTED:
        # Archived teams and people who have left are dropped here, so they
        # cannot be saved onto an entry even by a stale page.
        team_ids = await audience.usable_team_ids(session, data.team_ids)
        user_ids = await audience.usable_user_ids(session, data.user_ids, today)
        if not team_ids and not user_ids:
            raise CalendarError("Pick at least one active team or one person.")
    return EntryInput(
        kind=data.kind,
        title=title,
        starts_on=data.starts_on,
        ends_on=ends_on,
        details=details,
        office=data.office,
        show_from=show_from,
        popup=data.popup,
        team_ids=team_ids,
        user_ids=user_ids,
        email=data.email,
        push=data.push,
        push_before=data.push_before,
    )


# ── reading ────────────────────────────────────────────────────────────


async def office_of(session: AsyncSession, user_id: uuid.UUID) -> str | None:
    """The viewer's office, from their payroll record. None when not on payroll."""
    return await session.scalar(
        select(PayrollEmployee.country).where(PayrollEmployee.user_id == user_id)
    )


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
                    audience.for_viewer(office, user.id),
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
            audience.for_viewer(office, user.id),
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


async def year(
    session: AsyncSession, year_: int, *, hr: bool, viewer: User
) -> list[HrCalendarEntry]:
    """Every entry touching the year, in date order.

    Everybody sees every office's holidays. Notices are HR's until they start
    showing: one scheduled for next month may not be meant to be read yet. An
    entry for selected teams and people is shown only to them (and HR).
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
            ),
            or_(
                HrCalendarEntry.office != Office.SELECTED.value,
                audience.for_viewer(Office.ALL.value, viewer.id),
            ),
        )
    return list((await session.scalars(query)).all())


async def mailed_counts(session: AsyncSession, ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, int]:
    ids = list(ids)
    if not ids:
        return {}
    rows = await session.execute(
        select(HrCalendarMailed.entry_id, func.count())
        .where(HrCalendarMailed.entry_id.in_(ids))
        .group_by(HrCalendarMailed.entry_id)
    )
    return {entry_id: count for entry_id, count in rows.all()}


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


def _sync_links(entry: HrCalendarEntry, clean: EntryInput) -> None:
    """Make the entry's teams and people the chosen ones.

    Kept rows stay as they are; only the difference is added or removed, so the
    session never holds two objects for one (entry, team) key.
    """
    want_teams = clean.team_ids if clean.office == Office.SELECTED else []
    want_people = clean.user_ids if clean.office == Office.SELECTED else []
    entry.team_links = [link for link in entry.team_links if link.team_id in want_teams] + [
        HrCalendarTeam(team_id=t)
        for t in want_teams
        if t not in {link.team_id for link in entry.team_links}
    ]
    entry.person_links = [
        link for link in entry.person_links if link.user_id in want_people
    ] + [
        HrCalendarPerson(user_id=u)
        for u in want_people
        if u not in {link.user_id for link in entry.person_links}
    ]


async def create(session: AsyncSession, *, actor: User, data: EntryInput) -> HrCalendarEntry:
    clean = await _clean(session, data, office_today())
    entry = HrCalendarEntry(
        kind=clean.kind.value,
        title=clean.title,
        starts_on=clean.starts_on,
        ends_on=clean.ends_on,
        details=clean.details,
        office=clean.office.value,
        show_from=clean.show_from,
        popup=clean.popup,
        email=clean.email,
        push=clean.push,
        push_before=clean.push_before,
        created_by=actor,
        updated_by=actor,
        # Filled before add: a new row's collections must never be lazy-loaded.
        team_links=[],
        person_links=[],
    )
    _sync_links(entry, clean)
    session.add(entry)
    await session.flush()
    # Whoever posted it knows about it already.
    await mark_seen(session, actor.id, [entry.id])
    return entry


async def update(
    session: AsyncSession, entry: HrCalendarEntry, *, actor: User, data: EntryInput
) -> HrCalendarEntry:
    clean = await _clean(session, data, office_today())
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
    entry.email = clean.email
    entry.push, entry.push_before = clean.push, clean.push_before
    _sync_links(entry, clean)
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
