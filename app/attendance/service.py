"""Attendance queries: who may manage which team, each day's rows, marks,
a manager's corrections, and what the Teams messages are due to say.

**Who manages a team's attendance** is the team's manager (the team-scoped
``team_manager`` role) or a super user (super admin, CEO or manager: the
organisation's administrators). Team leads are not managers here. Everybody
else sees only their own day, on the check-in page.

**What a day is** comes from the schedule as it stands now: a schedule changed
today changes how last week reads where nobody marked. Marks themselves keep
the workplace's name and the time they were due, so they never change. A
night shift's day is the day it starts.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Final

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.attendance import rules
from app.models.attendance import (
    AttendanceExcuse,
    AttendanceFace,
    AttendanceMark,
    AttendancePerson,
    AttendanceSchedule,
    AttendanceSite,
    MarkKind,
    MarkSource,
    OutsideRule,
)
from app.models.hr_calendar import CalendarKind, HrCalendarEntry
from app.models.leave import LeaveRequest, LeaveStatus
from app.models.role import Role
from app.models.team import Team, TeamMembership
from app.models.user import User
from app.roles.catalogue import ADMIN_ROLES

#: The team-scoped role that manages a team's attendance.
TEAM_MANAGER: Final = "team_manager"
#: The longest stretch one report reads.
REPORT_MAX_DAYS: Final = 93
#: How many earlier marks decide which phone is "usual".
USUAL_DEVICES_FROM: Final = 10
#: A phone that marked for someone else within this long is "shared".
SHARED_DEVICE_WINDOW: Final = timedelta(days=30)


class AttendanceError(Exception):
    """Safe to show. ``status`` is the HTTP status it maps to."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def utcnow() -> datetime:
    return datetime.now(UTC)


# ── who manages what ───────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Scope:
    every_team: bool
    team_ids: frozenset[uuid.UUID] = field(default_factory=frozenset)

    def covers(self, team_id: uuid.UUID) -> bool:
        return self.every_team or team_id in self.team_ids

    @property
    def manages_any(self) -> bool:
        return self.every_team or bool(self.team_ids)


async def scope_for(session: AsyncSession, user: User, roles: set[str]) -> Scope:
    if roles & ADMIN_ROLES:
        return Scope(True)
    rows = await session.scalars(
        select(TeamMembership.team_id)
        .join(Role, Role.id == TeamMembership.role_id)
        .where(TeamMembership.user_id == user.id, Role.key == TEAM_MANAGER)
    )
    return Scope(False, frozenset(rows.all()))


async def teams_for(session: AsyncSession, scope: Scope) -> list[Team]:
    if not scope.manages_any:
        return []
    query = select(Team).where(Team.archived_at.is_(None)).order_by(Team.name)
    if not scope.every_team:
        query = query.where(Team.id.in_(scope.team_ids))
    return list((await session.scalars(query)).all())


async def require_team(session: AsyncSession, scope: Scope, team_id: uuid.UUID) -> Team:
    if not scope.covers(team_id):
        raise AttendanceError(
            "Only this team's manager or a super user can manage its attendance.", 403)
    team = await session.get(Team, team_id)
    if team is None:
        raise AttendanceError("No such team.", 404)
    return team


async def person_row(session: AsyncSession, user: User) -> AttendancePerson:
    """An account holder's attendance row, made when they have none yet."""
    query = select(AttendancePerson).where(AttendancePerson.user_id == user.id)
    if (found := await session.scalar(query)) is not None:
        return found
    person = AttendancePerson(user_id=user.id, created_by_id=user.id)
    person.user = user
    try:
        async with session.begin_nested():
            session.add(person)
    except IntegrityError:  # made by another phone this very moment
        return (await session.scalars(query)).unique().one()
    return person


async def has_face(session: AsyncSession, user_id: uuid.UUID) -> bool:
    return await session.scalar(
        select(AttendanceFace.id).join(AttendancePerson)
        .where(AttendancePerson.user_id == user_id)) is not None


async def is_member(session: AsyncSession, team_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    found = await session.scalar(
        select(TeamMembership.id)
        .where(TeamMembership.team_id == team_id, TeamMembership.user_id == user_id)
        .limit(1)
    )
    return found is not None


async def managers_of(session: AsyncSession, team_ids: Iterable[uuid.UUID]
                      ) -> dict[uuid.UUID, list[User]]:
    """Each team's managers (the team_manager role), whose sign-in is on."""
    ids = list(set(team_ids))
    if not ids:
        return {}
    rows = await session.execute(
        select(TeamMembership.team_id, User)
        .join(Role, Role.id == TeamMembership.role_id)
        .join(User, User.id == TeamMembership.user_id)
        .where(TeamMembership.team_id.in_(ids), Role.key == TEAM_MANAGER,
               User.is_active.is_(True))
    )
    out: dict[uuid.UUID, list[User]] = {}
    for team_id, user in rows.unique().all():
        if all(u.id != user.id for u in out.setdefault(team_id, [])):
            out[team_id].append(user)
    return out


# ── who is on the schedule ─────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Who:
    """Someone on the schedule: an ERP user, or a person without an account
    (``AttendancePerson``, added on the team page). ``key`` is whichever id
    they have; the two never collide."""

    key: uuid.UUID
    name: str
    email: str | None = None
    user_id: uuid.UUID | None = None
    person_id: uuid.UUID | None = None

    @classmethod
    def of_user(cls, user: User) -> Who:
        return cls(user.id, user.display_name, user.email, user_id=user.id)

    @classmethod
    def of_person(cls, person: AttendancePerson) -> Who:
        if person.user_id is not None and person.user is not None:
            return cls.of_user(person.user)
        return cls(person.id, person.display_name, None, person_id=person.id)


def who_of(item: AttendanceSchedule | AttendanceMark | AttendanceExcuse) -> Who:
    """The person a schedule, mark or excuse belongs to."""
    if item.user_id is not None:
        user = getattr(item, "user", None)
        return Who(item.user_id, user.display_name if user else "", user.email if user else None,
                   user_id=item.user_id)
    person = getattr(item, "person", None)
    return Who(item.person_id, person.display_name if person else "",  # type: ignore[arg-type]
               None, person_id=item.person_id)


def _owned_by(column_user, column_person, who: Who):
    """A query condition: rows belonging to ``who``."""
    if who.user_id is not None:
        return column_user == who.user_id
    return column_person == who.person_id


# ── the day's facts: leave and holidays ────────────────────────────────


def _days(start: date, end: date) -> Iterable[date]:
    day = start
    while day <= end:
        yield day
        day += timedelta(days=1)


def holiday_for(holidays: dict[str, str], office: str) -> str | None:
    return holidays.get(office) or holidays.get("all")


async def holidays_between(session: AsyncSession, start: date, end: date
                           ) -> dict[date, dict[str, str]]:
    """HR's holidays on each day of a stretch, by office (``all``, ``AE``,
    ``IN``) → title, in one query."""
    rows = await session.scalars(
        select(HrCalendarEntry).where(
            HrCalendarEntry.kind == CalendarKind.HOLIDAY,
            HrCalendarEntry.starts_on <= end,
            HrCalendarEntry.ends_on >= start,
        )
    )
    out: dict[date, dict[str, str]] = {}
    for entry in rows.all():
        for day in _days(max(start, entry.starts_on), min(end, entry.ends_on)):
            out.setdefault(day, {})[entry.office] = entry.title
    return out


async def leave_between(session: AsyncSession, user_ids: Iterable[uuid.UUID | None],
                        start: date, end: date) -> dict[tuple[uuid.UUID, date], str]:
    """Approved leave on each day of a stretch: ``whole``, ``morning`` or
    ``afternoon``, in one query. Only ERP users file leave; people without an
    account have none."""
    ids = list({i for i in user_ids if i is not None})
    if not ids:
        return {}
    rows = await session.scalars(
        select(LeaveRequest).where(
            LeaveRequest.user_id.in_(ids),
            LeaveRequest.status == LeaveStatus.APPROVED,
            LeaveRequest.start_date <= end,
            LeaveRequest.end_date >= start,
        )
    )
    out: dict[tuple[uuid.UUID, date], str] = {}
    for leave in rows.all():
        kind = str(leave.half_day) if leave.half_day else "whole"
        for day in _days(max(start, leave.start_date), min(end, leave.end_date)):
            # A whole day beats a half one if both are somehow approved.
            if out.get((leave.user_id, day)) != "whole":
                out[(leave.user_id, day)] = kind
    return out


# ── a day's rows ───────────────────────────────────────────────────────


@dataclass(slots=True)
class DayRow:
    day: date
    schedule: AttendanceSchedule | None
    team_id: uuid.UUID
    who: Who
    site_name: str
    office: str
    start_at: datetime
    end_at: datetime
    grace_minutes: int
    check_in: AttendanceMark | None = None
    check_out: AttendanceMark | None = None
    excuse: AttendanceExcuse | None = None
    leave: str | None = None
    holiday: str | None = None
    status: str = ""
    out_status: str | None = None

    def settle(self, now: datetime) -> DayRow:
        self.status = rules.day_status(
            now=now, start_at=self.start_at, end_at=self.end_at,
            grace_minutes=self.grace_minutes,
            check_in=self.check_in.at if self.check_in else None,
            on_leave=self.leave == "whole", holiday=self.holiday is not None,
            excused=self.excuse is not None,
        )
        self.out_status = rules.out_status(
            now=now, end_at=self.end_at,
            check_in=self.check_in.at if self.check_in else None,
            check_out=self.check_out.at if self.check_out else None,
        )
        return self


def _row(schedule: AttendanceSchedule, day: date) -> DayRow:
    office = schedule.site.office
    start_at, end_at = rules.span(day, schedule.starts_at, schedule.ends_at, office)
    return DayRow(
        day=day, schedule=schedule, team_id=schedule.team_id, who=who_of(schedule),
        site_name=schedule.site.name, office=office, start_at=start_at, end_at=end_at,
        grace_minutes=schedule.grace_minutes,
    )


def _orphan(mark: AttendanceMark) -> DayRow:
    """A mark whose schedule has since been taken off: its day still reads."""
    start = mark.due_at if mark.kind == MarkKind.IN else mark.due_at - timedelta(hours=9)
    end = mark.due_at if mark.kind == MarkKind.OUT else mark.due_at + timedelta(hours=9)
    return DayRow(day=mark.work_date, schedule=None, team_id=mark.team_id, who=who_of(mark),
                  site_name=mark.site_name, office="AE", start_at=start, end_at=end,
                  grace_minutes=0)


def _live(query):
    """Schedules that count: on, at a workplace that is on, for someone whose
    sign-in is on (a leaver's goes off after their last day) or, without an
    account, who hasn't been taken off the team's list."""
    live_user = aliased(User)
    live_person = aliased(AttendancePerson)
    return (
        query.join(AttendanceSite, AttendanceSite.id == AttendanceSchedule.site_id)
        .outerjoin(live_user, live_user.id == AttendanceSchedule.user_id)
        .outerjoin(live_person, live_person.id == AttendanceSchedule.person_id)
        .where(AttendanceSchedule.is_active.is_(True), AttendanceSite.is_active.is_(True),
               or_(live_user.is_active.is_(True), live_person.is_active.is_(True)))
    )


def _started_by(schedule: AttendanceSchedule, day: date) -> bool:
    """A schedule made today does not make last month a month of absences."""
    made = schedule.created_at.astimezone(rules.zone(schedule.site.office)).date()
    return day >= made


def _works(s: AttendanceSchedule, day: date) -> bool:
    return rules.works_on(s.weekdays, s.valid_from, s.valid_to, day)


async def _fill(session: AsyncSession, rows: dict, *, start: date, end: date,
                schedules: list[AttendanceSchedule], marks: list[AttendanceMark],
                excuses: list[AttendanceExcuse], now: datetime) -> list[DayRow]:
    for mark in marks:
        key = (mark.schedule_id, mark.who_id, mark.work_date)
        row = rows.get(key)
        if row is None:
            schedule = next((s for s in schedules if s.id == mark.schedule_id), None)
            row = _row(schedule, mark.work_date) if schedule else _orphan(mark)
            rows[key] = row
        if mark.kind == MarkKind.IN:
            row.check_in = mark
        else:
            row.check_out = mark
    for excuse in excuses:
        row = rows.get((excuse.schedule_id, excuse.user_id or excuse.person_id,
                        excuse.work_date))
        if row is not None:
            row.excuse = excuse

    holidays = await holidays_between(session, start, end)
    leave = await leave_between(session, {r.who.user_id for r in rows.values()}, start, end)
    for r in rows.values():
        r.leave = leave.get((r.who.user_id, r.day)) if r.who.user_id else None
        r.holiday = holiday_for(holidays.get(r.day, {}), r.office)
    settled = [r.settle(now) for r in rows.values()]
    settled.sort(key=lambda r: (r.day, r.start_at, r.who.name.casefold()))
    return settled


async def rows_between(session: AsyncSession, *, team_ids: list[uuid.UUID], start: date,
                       end: date, now: datetime, who: Who | None = None
                       ) -> list[DayRow]:
    """Every expected day and every mark between two dates (inclusive), for
    some teams (or one person), settled against ``now``."""
    if end < start:
        start, end = end, start
    if (end - start).days + 1 > REPORT_MAX_DAYS:
        raise AttendanceError(f"Pick {REPORT_MAX_DAYS} days or fewer.")
    query = _live(select(AttendanceSchedule))
    marks_q = select(AttendanceMark).where(AttendanceMark.work_date.between(start, end))
    excuses_q = select(AttendanceExcuse).where(AttendanceExcuse.work_date.between(start, end))
    if who is not None:
        query = query.where(_owned_by(AttendanceSchedule.user_id, AttendanceSchedule.person_id,
                                      who))
        marks_q = marks_q.where(_owned_by(AttendanceMark.user_id, AttendanceMark.person_id, who))
        excuses_q = excuses_q.where(
            _owned_by(AttendanceExcuse.user_id, AttendanceExcuse.person_id, who))
    else:
        query = query.where(AttendanceSchedule.team_id.in_(team_ids))
        marks_q = marks_q.where(AttendanceMark.team_id.in_(team_ids))
        excuses_q = excuses_q.where(AttendanceExcuse.team_id.in_(team_ids))
    schedules = list((await session.scalars(query)).unique().all())
    marks = list((await session.scalars(marks_q)).unique().all())
    excuses = list((await session.scalars(excuses_q)).unique().all())

    rows: dict[tuple[uuid.UUID | None, uuid.UUID, date], DayRow] = {}
    for day in _days(start, end):
        for s in schedules:
            if _works(s, day) and _started_by(s, day):
                rows[(s.id, s.who_id, day)] = _row(s, day)
    return await _fill(session, rows, start=start, end=end, schedules=schedules,
                       marks=marks, excuses=excuses, now=now)


def _day_now(s: AttendanceSchedule, now: datetime) -> date | None:
    """The working day open for this schedule now (a night shift from
    yesterday until it closes), else today when it is a working day."""
    open_day = rules.current_day(
        weekdays=s.weekdays, valid_from=s.valid_from, valid_to=s.valid_to,
        starts_at=s.starts_at, ends_at=s.ends_at, office=s.site.office, now=now)
    if open_day is not None:
        return open_day
    today = rules.local_today(s.site.office, now)
    return today if _works(s, today) else None


async def my_today(session: AsyncSession, who: Who | User, now: datetime) -> list[DayRow]:
    """The caller's working day on each of their schedules, as of now."""
    who = who if isinstance(who, Who) else Who.of_user(who)
    schedules = list((await session.scalars(
        _live(select(AttendanceSchedule)).where(
            _owned_by(AttendanceSchedule.user_id, AttendanceSchedule.person_id, who))
    )).unique().all())
    rows: dict[tuple[uuid.UUID | None, uuid.UUID, date], DayRow] = {}
    for s in schedules:
        day = _day_now(s, now)
        if day is not None:
            rows[(s.id, s.who_id, day)] = _row(s, day)
    if not rows:
        return []
    days = {k[2] for k in rows}
    ids = [k[0] for k in rows]
    marks = list((await session.scalars(
        select(AttendanceMark).where(AttendanceMark.schedule_id.in_(ids),
                                     AttendanceMark.work_date.in_(days))
    )).unique().all())
    excuses = list((await session.scalars(
        select(AttendanceExcuse).where(AttendanceExcuse.schedule_id.in_(ids),
                                       AttendanceExcuse.work_date.in_(days))
    )).unique().all())
    out = await _fill(session, rows, start=min(days), end=max(days), schedules=schedules,
                      marks=marks, excuses=excuses, now=now)
    out.sort(key=lambda r: r.start_at)
    return out


# ── a mark from the phone ──────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class MarkInput:
    schedule_id: uuid.UUID
    kind: str
    latitude: float
    longitude: float
    accuracy_m: float | None
    note: str | None = None
    #: When it was tapped, from the app that kept it while there was no signal.
    tapped_at: datetime | None = None
    #: The phone itself said the location comes from a fake-GPS app (Android).
    mocked: bool = False


@dataclass(frozen=True, slots=True)
class Client:
    ip: str | None
    user_agent: str | None
    device: str | None


async def _usual_devices(session: AsyncSession, who: Who) -> set[str]:
    rows = await session.scalars(
        select(AttendanceMark.device)
        .where(_owned_by(AttendanceMark.user_id, AttendanceMark.person_id, who),
               AttendanceMark.device.is_not(None))
        .order_by(AttendanceMark.at.desc())
        .limit(USUAL_DEVICES_FROM)
    )
    return {d for d in rows.all() if d}


async def _shared_device(session: AsyncSession, who: Who, device: str | None,
                         now: datetime) -> bool:
    """This phone marked for somebody else lately: one person marking for two."""
    if not device:
        return False
    mine = _owned_by(AttendanceMark.user_id, AttendanceMark.person_id, who)
    found = await session.scalar(
        select(AttendanceMark.id).where(
            AttendanceMark.device == device, ~mine,
            AttendanceMark.at >= now - SHARED_DEVICE_WINDOW,
        ).limit(1)
    )
    return found is not None


async def _existing(session: AsyncSession, schedule_id: uuid.UUID, day: date
                    ) -> dict[str, AttendanceMark]:
    rows = (await session.scalars(
        select(AttendanceMark).where(AttendanceMark.schedule_id == schedule_id,
                                     AttendanceMark.work_date == day)
    )).unique().all()
    return {m.kind: m for m in rows}


async def make_mark(session: AsyncSession, *, user: User | None = None, who: Who | None = None,
                    data: MarkInput, client: Client, now: datetime,
                    extra_flags: Iterable[str] = ()) -> AttendanceMark:
    """A check-in or check-out from the phone. ``who`` is the person (``user``
    is the same for a signed-in caller); ``extra_flags`` adds what only the
    caller knows — ``other_phone`` from a personal link."""
    who = who or Who.of_user(user)  # type: ignore[arg-type]
    if data.kind not in (MarkKind.IN, MarkKind.OUT):
        raise AttendanceError("A mark is a check-in or a check-out.")
    schedule = await session.get(AttendanceSchedule, data.schedule_id)
    if schedule is None or schedule.who_id != who.key:
        raise AttendanceError("That isn't one of your schedules.", 404)
    site = schedule.site
    if not schedule.is_active or not site.is_active:
        raise AttendanceError("This schedule is switched off. Ask your manager.", 409)
    if site.latitude is None or site.longitude is None:
        raise AttendanceError(f"{site.name}'s location isn't set yet. Ask your manager.", 409)
    when = rules.tapped(data.tapped_at, now)
    if when is None:
        raise AttendanceError("That was tapped too long ago to send. Ask your manager to add "
                              "it.", 409)
    moment, sent_late = when
    day = _day_now(schedule, moment)
    if day is None:
        raise AttendanceError(f"You're not on the schedule at {site.name} today.", 409)

    start_at, end_at = rules.span(day, schedule.starts_at, schedule.ends_at, site.office)
    existing = await _existing(session, schedule.id, day)
    why_not = rules.may_mark(data.kind, now=moment, start_at=start_at, end_at=end_at,
                             has_in=MarkKind.IN in existing, has_out=MarkKind.OUT in existing)
    if why_not:
        raise AttendanceError(why_not, 409)
    if data.kind == MarkKind.OUT and moment <= existing[MarkKind.IN].at:
        raise AttendanceError("The check-out has to be after the check-in.", 409)

    place = rules.where(lat=data.latitude, lon=data.longitude, accuracy=data.accuracy_m,
                        site_lat=site.latitude, site_lon=site.longitude,
                        radius_m=site.radius_m,
                        refuse_outside=site.outside_rule == OutsideRule.REFUSE)
    if place.refused:
        raise AttendanceError(
            f"You're {rules.nice_distance(place.distance_m)} from {site.name}. Mark "
            f"your attendance when you're there (within {site.radius_m} m).", 422)

    due = start_at if data.kind == MarkKind.IN else end_at
    mark = AttendanceMark(
        user_id=who.user_id, person_id=who.person_id, team_id=schedule.team_id,
        schedule_id=schedule.id, site_id=site.id,
        site_name=site.name, work_date=day, kind=data.kind, at=moment, recorded_at=now,
        source=MarkSource.PHONE, due_at=due, minutes_from_due=rules.minutes_after(moment, due),
        latitude=data.latitude, longitude=data.longitude, accuracy_m=data.accuracy_m,
        distance_m=round(place.distance_m, 1), inside=place.inside,
        ip=client.ip, user_agent=(client.user_agent or "")[:400] or None,
        device=client.device,
        flags=rules.flags(
            inside=place.inside, accuracy=data.accuracy_m, ip=client.ip,
            office_ips=rules.parse_ips(site.office_ips), device=client.device,
            usual_devices=await _usual_devices(session, who),
            shared_device=await _shared_device(session, who, client.device, now))
        + ["sent_late"] * sent_late + ["fake_location"] * data.mocked
        + [f for f in extra_flags if f],
        note=(data.note or "").strip()[:300] or None,
    )
    session.add(mark)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise AttendanceError("That's already marked.", 409) from None
    return mark


# ── a manager's corrections ────────────────────────────────────────────


def _reason(text: str | None) -> str:
    reason = (text or "").strip()
    if len(reason) < 3:
        raise AttendanceError("Say why (a few words), so the record explains itself.", 422)
    return reason[:300]


def _correctable_day(schedule: AttendanceSchedule, day: date, now: datetime) -> None:
    if not _works(schedule, day):
        raise AttendanceError(
            f"{schedule.who_name} isn't on this schedule on {day:%a %d %b}.", 422)
    start_at, _ = rules.span(day, schedule.starts_at, schedule.ends_at, schedule.site.office)
    if start_at - rules.IN_OPENS > now:
        raise AttendanceError("That day hasn't come yet.", 422)


async def add_manual_mark(session: AsyncSession, *, actor: User,
                          schedule: AttendanceSchedule, day: date, kind: str, clock: time,
                          reason: str | None, now: datetime) -> AttendanceMark:
    """A check-in or check-out the phone didn't make, at the time the manager
    says, with their reason. Never over a mark the phone did make."""
    if kind not in (MarkKind.IN, MarkKind.OUT):
        raise AttendanceError("A correction adds a check-in or a check-out.")
    why = _reason(reason)
    _correctable_day(schedule, day, now)
    office = schedule.site.office
    start_at, end_at = rules.span(day, schedule.starts_at, schedule.ends_at, office)
    # The time given is the workplace's clock on the shift's day; for a night
    # shift, a check-out at or before the start time is the next morning.
    moment = rules.at(day, clock, office)
    if rules.overnight(schedule.starts_at, schedule.ends_at) and clock <= schedule.starts_at \
            and kind == MarkKind.OUT:
        moment = rules.at(day + timedelta(days=1), clock, office)
    if moment > now:
        raise AttendanceError("That time hasn't come yet.", 422)
    existing = await _existing(session, schedule.id, day)
    if kind in existing:
        word = "check-in" if kind == MarkKind.IN else "check-out"
        raise AttendanceError(f"There's already a {word} for that day.", 409)
    if kind == MarkKind.OUT:
        came = existing.get(MarkKind.IN)
        if came is None:
            raise AttendanceError("Add the check-in first.", 409)
        if moment <= came.at:
            raise AttendanceError("The check-out has to be after the check-in.", 422)
    elif MarkKind.OUT in existing and moment >= existing[MarkKind.OUT].at:
        raise AttendanceError("The check-in has to be before the check-out.", 422)
    due = start_at if kind == MarkKind.IN else end_at
    mark = AttendanceMark(
        user_id=schedule.user_id, person_id=schedule.person_id, team_id=schedule.team_id,
        schedule_id=schedule.id,
        site_id=schedule.site_id, site_name=schedule.site.name, work_date=day, kind=kind,
        at=moment, recorded_at=now, source=MarkSource.MANAGER, added_by_id=actor.id,
        due_at=due, minutes_from_due=rules.minutes_after(moment, due),
        flags=["manager"], note=why,
    )
    mark.added_by = actor
    session.add(mark)
    await session.flush()
    return mark


async def remove_manual_mark(session: AsyncSession, mark: AttendanceMark) -> None:
    if mark.source != MarkSource.MANAGER:
        raise AttendanceError(
            "A mark made from the person's phone stays: it's the record. Excuse the day "
            "instead if it shouldn't count.", 409)
    if mark.kind == MarkKind.IN and mark.schedule_id is not None:
        later = await _existing(session, mark.schedule_id, mark.work_date)
        if MarkKind.OUT in later:
            raise AttendanceError("Remove the check-out first.", 409)
    await session.delete(mark)


async def excuse_day(session: AsyncSession, *, actor: User, schedule: AttendanceSchedule,
                     day: date, reason: str | None, now: datetime) -> AttendanceExcuse:
    why = _reason(reason)
    _correctable_day(schedule, day, now)
    excuse = AttendanceExcuse(schedule_id=schedule.id, user_id=schedule.user_id,
                              person_id=schedule.person_id, team_id=schedule.team_id,
                              work_date=day, reason=why, added_by_id=actor.id, created_at=now)
    excuse.added_by = actor
    session.add(excuse)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise AttendanceError("That day is already excused.", 409) from None
    return excuse


# ── what the Teams messages are due to say ─────────────────────────────


@dataclass(frozen=True, slots=True)
class LinkDue:
    #: ``in`` (the check-in link), ``nudge`` (not checked in after the
    #: grace) or ``out`` (the check-out link).
    kind: str
    schedule_id: uuid.UUID
    work_date: date
    #: None for someone without an account (no Teams): WhatsApp or nothing.
    email: str | None
    name: str
    site_name: str
    office: str
    start_at: datetime
    end_at: datetime
    user_id: uuid.UUID | None = None
    person_id: uuid.UUID | None = None


async def links_due(session: AsyncSession, now: datetime) -> list[LinkDue]:
    """Every check-in link, nudge and check-out link due now, across all
    teams. Nobody on leave for the whole day, on a holiday or excused gets
    one; a check-out link only after a check-in. A night shift that began
    yesterday is still yesterday's."""
    schedules = list((await session.scalars(_live(select(AttendanceSchedule)))).unique().all())
    candidates: list[tuple[AttendanceSchedule, date, datetime, datetime]] = []
    for s in schedules:
        today = rules.local_today(s.site.office, now)
        for day in (today, today - timedelta(days=1)):
            if not _works(s, day):
                continue
            start_at, end_at = rules.span(day, s.starts_at, s.ends_at, s.site.office)
            in_window = start_at - timedelta(minutes=s.link_minutes_before) <= now \
                <= start_at + rules.IN_LINK_UNTIL
            out_window = end_at <= now <= end_at + rules.OUT_LINK_UNTIL
            if in_window or out_window:
                candidates.append((s, day, start_at, end_at))
    if not candidates:
        return []

    pairs = [and_(AttendanceMark.schedule_id == s.id, AttendanceMark.work_date == d)
             for s, d, _, _ in candidates]
    done = {(sid, d, kind) for sid, d, kind in (await session.execute(
        select(AttendanceMark.schedule_id, AttendanceMark.work_date, AttendanceMark.kind)
        .where(or_(*pairs))
    )).all()}
    excused = {(sid, d) for sid, d in (await session.execute(
        select(AttendanceExcuse.schedule_id, AttendanceExcuse.work_date)
        .where(or_(*(and_(AttendanceExcuse.schedule_id == s.id,
                          AttendanceExcuse.work_date == d) for s, d, _, _ in candidates)))
    )).all()}
    first = min(d for _, d, _, _ in candidates)
    last = max(d for _, d, _, _ in candidates)
    holidays = await holidays_between(session, first, last)
    leave = await leave_between(session, {s.user_id for s, _, _, _ in candidates}, first, last)

    out: list[LinkDue] = []
    for s, day, start_at, end_at in candidates:
        if (s.id, day) in excused or (s.user_id and leave.get((s.user_id, day)) == "whole"):
            continue
        if holiday_for(holidays.get(day, {}), s.site.office):
            continue
        has_in = (s.id, day, MarkKind.IN) in done
        has_out = (s.id, day, MarkKind.OUT) in done
        kinds = [k for k in (MarkKind.IN, MarkKind.OUT)
                 if rules.link_due(k, now=now, start_at=start_at, end_at=end_at,
                                   minutes_before=s.link_minutes_before, has_in=has_in,
                                   has_out=has_out)]
        if rules.nudge_due(now=now, start_at=start_at, end_at=end_at,
                           grace_minutes=s.grace_minutes, has_in=has_in):
            kinds.append("nudge")
        out.extend(
            LinkDue(kind=k, schedule_id=s.id, work_date=day,
                    email=s.user.email.lower() if s.user is not None else None,
                    name=s.who_name, site_name=s.site.name, office=s.site.office,
                    start_at=start_at, end_at=end_at, user_id=s.user_id,
                    person_id=s.person_id)
            for k in kinds
        )
    return out


@dataclass(slots=True)
class Digest:
    """One message to a team's managers: a start time's grace has passed,
    and these people are not in, late, or marked from outside."""

    team: Team
    day: date
    start_at: datetime
    office: str
    not_in: list[DayRow]
    late: list[DayRow]
    outside: list[DayRow]

    @property
    def key(self) -> str:
        return (f"attendance-digest:{self.team.id}:{self.day.isoformat()}:"
                f"{self.start_at.strftime('%H%M')}")


@dataclass(slots=True)
class Summary:
    """The team's day, once its last shift has ended."""

    team: Team
    day: date
    rows: list[DayRow]

    @property
    def key(self) -> str:
        return f"attendance-summary:{self.team.id}:{self.day.isoformat()}"


async def _recent_rows(session: AsyncSession, now: datetime) -> tuple[list[DayRow],
                                                                       dict[uuid.UUID, Team]]:
    teams = {t.id: t for t in (await session.scalars(
        select(Team).where(Team.archived_at.is_(None),
                           Team.id.in_(select(AttendanceSchedule.team_id).distinct()))
    )).all()}
    if not teams:
        return [], {}
    today = rules.local_today("AE", now)
    rows = await rows_between(session, team_ids=list(teams), start=today - timedelta(days=1),
                              end=today + timedelta(days=1), now=now)
    return [r for r in rows if r.schedule is not None], teams


async def alerts_due(session: AsyncSession, now: datetime) -> tuple[list[Digest],
                                                                     list[Summary]]:
    """What the managers are due to hear now: digests (a start time's grace
    just passed) and day summaries (an hour after the team's last end)."""
    rows, teams = await _recent_rows(session, now)
    digests: list[Digest] = []
    slots: dict[tuple[uuid.UUID, date, datetime], list[DayRow]] = {}
    for r in rows:
        slots.setdefault((r.team_id, r.day, r.start_at), []).append(r)
    for (team_id, day, start_at), group in slots.items():
        grace = max(r.grace_minutes for r in group)
        if not start_at + timedelta(minutes=grace + 1) <= now <= start_at + rules.IN_LINK_UNTIL:
            continue
        not_in = [r for r in group if r.status == rules.Status.NOT_IN]
        late = [r for r in group if r.status == rules.Status.LATE]
        outside = [r for r in group if r.check_in and r.check_in.inside is False]
        if not_in or late or outside:
            digests.append(Digest(team=teams[team_id], day=day, start_at=start_at,
                                  office=group[0].office, not_in=not_in, late=late,
                                  outside=outside))

    summaries: list[Summary] = []
    days: dict[tuple[uuid.UUID, date], list[DayRow]] = {}
    for r in rows:
        days.setdefault((r.team_id, r.day), []).append(r)
    for (team_id, day), group in days.items():
        last_end = max(r.end_at for r in group)
        if last_end + rules.SUMMARY_AFTER <= now <= last_end + rules.SUMMARY_AFTER \
                + timedelta(hours=3):
            summaries.append(Summary(team=teams[team_id], day=day, rows=group))
    return digests, summaries
