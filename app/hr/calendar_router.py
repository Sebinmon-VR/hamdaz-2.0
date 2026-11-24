"""The holiday and notice calendar.

Reading is open to everybody signed in, because the whole point is that
everybody sees it. Writing is HR's. See ``app.hr.calendar`` for the rules.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import CurrentUser
from app.core.db import get_session
from app.hr import calendar
from app.hr.access import HRUser, IsHR
from app.hr.staff import office_today
from app.models.hr_calendar import OFFICE_LABELS, CalendarKind, HrCalendarEntry, Office

router = APIRouter(prefix="/hr/calendar", tags=["hr"])

Session = Annotated[AsyncSession, Depends(get_session)]


class CalendarEntryOut(BaseModel):
    id: uuid.UUID
    kind: CalendarKind
    title: str
    starts_on: date
    ends_on: date
    days: int
    details: str | None
    office: Office
    office_label: str
    show_from: date
    popup: bool
    #: On dashboards today.
    showing: bool
    #: Whether the caller has had the pop-up. Only on the dashboard's answer.
    seen: bool | None = None
    #: How many people have had the pop-up. HR only.
    seen_count: int | None = None
    created_by_name: str | None
    updated_at: datetime


class CalendarUpcomingOut(BaseModel):
    today: date
    #: The caller's office from payroll; null when they are not on payroll, in
    #: which case they get every office's entries.
    office: Office | None
    showing: list[CalendarEntryOut]
    #: The first holiday after the ones showing, so the card can say what is next.
    next_holiday: CalendarEntryOut | None


class CalendarEntryIn(BaseModel):
    kind: CalendarKind
    title: str = Field(min_length=1, max_length=200)
    starts_on: date
    #: Defaults to ``starts_on``: a one-day entry.
    ends_on: date | None = None
    details: str | None = Field(default=None, max_length=4000)
    office: Office = Office.ALL
    #: Defaults to two weeks before a holiday, or today for a notice.
    show_from: date | None = None
    popup: bool = True

    def to_input(self) -> calendar.EntryInput:
        return calendar.EntryInput(
            kind=self.kind,
            title=self.title,
            starts_on=self.starts_on,
            ends_on=self.ends_on,
            details=self.details,
            office=self.office,
            show_from=self.show_from,
            popup=self.popup,
        )


class CalendarSeenIn(BaseModel):
    ids: list[uuid.UUID] = Field(max_length=100)


def _out(
    entry: HrCalendarEntry,
    today: date,
    *,
    seen: bool | None = None,
    seen_count: int | None = None,
) -> CalendarEntryOut:
    return CalendarEntryOut(
        id=entry.id,
        kind=CalendarKind(entry.kind),
        title=entry.title,
        starts_on=entry.starts_on,
        ends_on=entry.ends_on,
        days=entry.day_count,
        details=entry.details,
        office=Office(entry.office),
        office_label=OFFICE_LABELS.get(entry.office, entry.office),
        show_from=entry.show_from,
        popup=entry.popup,
        showing=entry.show_from <= today <= entry.ends_on,
        seen=seen,
        seen_count=seen_count,
        created_by_name=entry.created_by.display_name if entry.created_by else None,
        updated_at=entry.updated_at,
    )


async def _entry(session: AsyncSession, entry_id: uuid.UUID) -> HrCalendarEntry:
    entry = await session.get(HrCalendarEntry, entry_id)
    if entry is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such entry")
    return entry


async def _hr_out(session: AsyncSession, entry: HrCalendarEntry) -> CalendarEntryOut:
    counts = await calendar.seen_counts(session, [entry.id])
    return _out(entry, office_today(), seen_count=counts.get(entry.id, 0))


@router.get("/upcoming", response_model=CalendarUpcomingOut, summary="What the dashboard shows me")
async def upcoming(user: CurrentUser, session: Session) -> CalendarUpcomingOut:
    found = await calendar.upcoming(session, user)
    return CalendarUpcomingOut(
        today=found.today,
        office=Office(found.office) if found.office else None,
        showing=[_out(e, found.today, seen=e.id in found.seen) for e in found.showing],
        next_holiday=_out(found.next_holiday, found.today) if found.next_holiday else None,
    )


@router.post(
    "/seen",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="I have had these pop-ups",
)
async def mark_seen(payload: CalendarSeenIn, user: CurrentUser, session: Session) -> Response:
    await calendar.mark_seen(session, user.id, payload.ids)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("", response_model=list[CalendarEntryOut], summary="A year of holidays and notices")
async def list_year(
    _user: CurrentUser,
    hr: IsHR,
    session: Session,
    year: Annotated[int | None, Query(ge=2000, le=2100)] = None,
) -> list[CalendarEntryOut]:
    today = office_today()
    entries = await calendar.year(session, year or today.year, hr=hr)
    counts = await calendar.seen_counts(session, [e.id for e in entries]) if hr else {}
    return [_out(e, today, seen_count=counts.get(e.id, 0) if hr else None) for e in entries]


@router.post(
    "",
    response_model=CalendarEntryOut,
    status_code=status.HTTP_201_CREATED,
    summary="Add a holiday or post a notice",
)
async def create(payload: CalendarEntryIn, actor: HRUser, session: Session) -> CalendarEntryOut:
    try:
        entry = await calendar.create(session, actor=actor, data=payload.to_input())
    except calendar.CalendarError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    await session.commit()
    await session.refresh(entry)
    return await _hr_out(session, entry)


@router.put("/{entry_id}", response_model=CalendarEntryOut, summary="Change an entry")
async def update(
    entry_id: uuid.UUID, payload: CalendarEntryIn, actor: HRUser, session: Session
) -> CalendarEntryOut:
    entry = await _entry(session, entry_id)
    try:
        await calendar.update(session, entry, actor=actor, data=payload.to_input())
    except calendar.CalendarError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    await session.commit()
    await session.refresh(entry)
    return await _hr_out(session, entry)


@router.delete(
    "/{entry_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete an entry",
)
async def delete(entry_id: uuid.UUID, _hr: HRUser, session: Session) -> Response:
    await calendar.remove(session, await _entry(session, entry_id))
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
