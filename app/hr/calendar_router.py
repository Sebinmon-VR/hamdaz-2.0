"""The holiday and notice calendar.

Reading is open to everybody signed in, because the whole point is that
everybody sees it. Writing is HR's. See ``app.hr.calendar`` for the rules.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import CurrentUser
from app.core.config import get_settings
from app.core.db import get_session
from app.hr import calendar
from app.hr import calendar_audience as audience
from app.hr.access import HRUser, IsHR
from app.hr.staff import office_today
from app.models.hr_calendar import CalendarKind, HrCalendarEntry, Office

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
    #: Ticked teams and picked people; only when office is "selected".
    team_ids: list[uuid.UUID]
    user_ids: list[uuid.UUID]
    #: Sent by email, once per person, from show_from.
    email: bool
    #: To their phones, once, from show_from; and a reminder the day before.
    push: bool
    push_before: bool
    #: On dashboards today.
    showing: bool
    #: Whether the caller has had the pop-up. Only on the dashboard's answer.
    seen: bool | None = None
    #: How many people have had the pop-up. HR only.
    seen_count: int | None = None
    #: How many people have been mailed it. HR only.
    mailed_count: int | None = None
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
    #: For office "selected": active teams whose members it is for, and people
    #: by name. Archived teams and people who have left are dropped.
    team_ids: list[uuid.UUID] = Field(default_factory=list, max_length=100)
    user_ids: list[uuid.UUID] = Field(default_factory=list, max_length=500)
    email: bool = False
    push: bool = False
    push_before: bool = False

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
            team_ids=list(self.team_ids),
            user_ids=list(self.user_ids),
            email=self.email,
            push=self.push,
            push_before=self.push_before,
        )


class CalendarSeenIn(BaseModel):
    ids: list[uuid.UUID] = Field(max_length=100)


class AudienceTeamOut(BaseModel):
    id: uuid.UUID
    name: str
    #: Members who still work here.
    members: int


class AudiencePersonOut(BaseModel):
    id: uuid.UUID
    name: str
    email: str


class AudienceOptionsOut(BaseModel):
    #: Active teams only: archived ones cannot be picked.
    teams: list[AudienceTeamOut]
    #: People who still work here.
    people: list[AudiencePersonOut]
    #: Whether this backend sends the email at all (HR_CALENDAR_MAIL_ENABLED).
    mail_enabled: bool
    #: When set, a trial: only these addresses are mailed.
    mail_only_to: list[str]


class AudienceIn(BaseModel):
    office: Office
    team_ids: list[uuid.UUID] = Field(default_factory=list, max_length=100)
    user_ids: list[uuid.UUID] = Field(default_factory=list, max_length=500)


class AudienceReachOut(BaseModel):
    count: int
    people: list[AudiencePersonOut]


def _out(
    entry: HrCalendarEntry,
    today: date,
    *,
    seen: bool | None = None,
    seen_count: int | None = None,
    mailed_count: int | None = None,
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
        office_label=audience.audience_label(entry),
        show_from=entry.show_from,
        popup=entry.popup,
        team_ids=[link.team_id for link in entry.team_links],
        user_ids=[link.user_id for link in entry.person_links],
        email=entry.email,
        push=entry.push,
        push_before=entry.push_before,
        showing=entry.show_from <= today <= entry.ends_on,
        seen=seen,
        seen_count=seen_count,
        mailed_count=mailed_count,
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
    mailed = await calendar.mailed_counts(session, [entry.id])
    return _out(
        entry,
        office_today(),
        seen_count=counts.get(entry.id, 0),
        mailed_count=mailed.get(entry.id, 0),
    )


def _kick_mail(request: Request, entry: HrCalendarEntry) -> None:
    worker = getattr(request.app.state, "hr_calendar_mail_worker", None)
    if worker is not None and entry.email:
        worker.kick()
    phones = getattr(request.app.state, "push_worker", None)
    if phones is not None and entry.push:
        phones.kick()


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


@router.get(
    "/audience",
    response_model=AudienceOptionsOut,
    summary="The active teams and people an entry can be for",
)
async def audience_options(_hr: HRUser, session: Session) -> AudienceOptionsOut:
    today = office_today()
    settings = get_settings()
    teams = await audience.active_teams(session, today)
    people = await audience.active_people(session, today)
    return AudienceOptionsOut(
        teams=[AudienceTeamOut(id=t.id, name=t.name, members=t.members) for t in teams],
        people=[AudiencePersonOut(id=p.id, name=p.display_name, email=p.email) for p in people],
        mail_enabled=settings.hr_calendar_mail_enabled,
        mail_only_to=sorted(settings.hr_calendar_mail_only_list),
    )


@router.post(
    "/audience/reach",
    response_model=AudienceReachOut,
    summary="Who an audience reaches today, by name",
)
async def audience_reach(payload: AudienceIn, _hr: HRUser, session: Session) -> AudienceReachOut:
    people = await audience.recipients(
        session,
        office=payload.office.value,
        team_ids=await audience.usable_team_ids(session, payload.team_ids),
        user_ids=await audience.usable_user_ids(session, payload.user_ids, office_today()),
        today=office_today(),
    )
    return AudienceReachOut(
        count=len(people),
        people=[AudiencePersonOut(id=p.id, name=p.display_name, email=p.email) for p in people],
    )


@router.get("", response_model=list[CalendarEntryOut], summary="A year of holidays and notices")
async def list_year(
    user: CurrentUser,
    hr: IsHR,
    session: Session,
    year: Annotated[int | None, Query(ge=2000, le=2100)] = None,
) -> list[CalendarEntryOut]:
    today = office_today()
    entries = await calendar.year(session, year or today.year, hr=hr, viewer=user)
    ids = [e.id for e in entries]
    counts = await calendar.seen_counts(session, ids) if hr else {}
    mailed = await calendar.mailed_counts(session, ids) if hr else {}
    return [
        _out(
            e,
            today,
            seen_count=counts.get(e.id, 0) if hr else None,
            mailed_count=mailed.get(e.id, 0) if hr else None,
        )
        for e in entries
    ]


@router.post(
    "",
    response_model=CalendarEntryOut,
    status_code=status.HTTP_201_CREATED,
    summary="Add a holiday or post a notice",
)
async def create(
    payload: CalendarEntryIn, actor: HRUser, session: Session, request: Request
) -> CalendarEntryOut:
    try:
        entry = await calendar.create(session, actor=actor, data=payload.to_input())
    except calendar.CalendarError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    await session.commit()
    await session.refresh(entry)
    _kick_mail(request, entry)
    return await _hr_out(session, entry)


@router.put("/{entry_id}", response_model=CalendarEntryOut, summary="Change an entry")
async def update(
    entry_id: uuid.UUID,
    payload: CalendarEntryIn,
    actor: HRUser,
    session: Session,
    request: Request,
) -> CalendarEntryOut:
    entry = await _entry(session, entry_id)
    try:
        await calendar.update(session, entry, actor=actor, data=payload.to_input())
    except calendar.CalendarError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    await session.commit()
    await session.refresh(entry)
    _kick_mail(request, entry)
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
