"""Attendance over HTTP.

* ``/attendance/teams``, ``/sites``, ``/members``, ``/schedules``, ``/day``,
  ``/report``: a team's manager or a super user (``service.scope_for``).
* ``/attendance/my`` and ``/my/marks``: the signed-in person's own day, used
  by the check-in page (``app.attendance.page``), which is served from this
  API's own address so the sign-in cookie works on iPhones too. A remembered
  phone (``passes``) answers these as well as the sign-in.
* ``/attendance/phones``: the team's remembered phones, for its manager to
  forget one (a lost phone, a shared one).
"""

from __future__ import annotations

import csv
import io
import uuid
from datetime import date, datetime, time, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance import passes, rules, service
from app.attendance.passes import AttendanceUser
from app.attendance.service import AttendanceError, DayRow, Scope
from app.auth.deps import CurrentUser
from app.core.config import Settings, get_settings
from app.core.db import get_session
from app.models.attendance import (
    AttendanceExcuse,
    AttendanceMark,
    AttendancePass,
    AttendancePerson,
    AttendanceSchedule,
    AttendanceSite,
)
from app.models.team import Team, TeamMembership
from app.models.user import User
from app.roles.deps import CurrentRoles
from app.teams import service as teams_service

router = APIRouter(prefix="/attendance", tags=["attendance"])

Session = Annotated[AsyncSession, Depends(get_session)]

#: The cookie naming the browser a mark came from (see ``page``).
DEVICE_COOKIE = "hamdaz_device"


def _fail(exc: AttendanceError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


async def _scope(user: CurrentUser, roles: CurrentRoles, session: Session) -> Scope:
    return await service.scope_for(session, user, roles)


ManagerScope = Annotated[Scope, Depends(_scope)]


async def _team(session: AsyncSession, scope: Scope, team_id: uuid.UUID) -> Team:
    try:
        return await service.require_team(session, scope, team_id)
    except AttendanceError as exc:
        raise _fail(exc) from exc


async def _team_ids(session: AsyncSession, scope: Scope, team_id: uuid.UUID | None
                    ) -> list[uuid.UUID]:
    """One team, or (none named) every team the caller manages."""
    if team_id is not None:
        return [(await _team(session, scope, team_id)).id]
    if not scope.manages_any:
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "Only a team's manager or a super user can see attendance.")
    return [t.id for t in await service.teams_for(session, scope)]


# ── shapes ─────────────────────────────────────────────────────────────


class TeamRef(BaseModel):
    id: uuid.UUID
    name: str
    slug: str


class TeamsOut(BaseModel):
    every_team: bool
    teams: list[TeamRef]


class PersonRef(BaseModel):
    #: The user's id, or the attendance-only person's.
    id: uuid.UUID
    name: str
    #: None for someone without an account.
    email: str | None = None
    #: ``user``: an ERP account. ``person``: added on the team page, no account.
    kind: Literal["user", "person"] = "user"


def _person(user: User) -> PersonRef:
    return PersonRef(id=user.id, name=user.display_name, email=user.email)


def _who(who: service.Who) -> PersonRef:
    return PersonRef(id=who.key, name=who.name, email=who.email,
                     kind="user" if who.user_id else "person")


def map_url(lat: float, lon: float) -> str:
    return f"https://www.google.com/maps/search/?api=1&query={lat:.6f},{lon:.6f}"


class SiteOut(BaseModel):
    id: uuid.UUID
    #: None for a company office: every team can use it.
    team_id: uuid.UUID | None
    team_name: str | None
    is_global: bool
    name: str
    address: str | None
    #: None until somebody sets the pin; a workplace without one stays off.
    latitude: float | None
    longitude: float | None
    radius_m: int
    office: Literal["AE", "IN"]
    office_label: str
    outside_rule: Literal["flag", "refuse"]
    office_ips: str | None
    is_active: bool
    staff_count: int
    map_url: str | None


def _clean_ips(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    bad = rules.bad_ips(value)
    if bad:
        raise ValueError(f"not an IP address: {', '.join(bad)}")
    return ", ".join(sorted(rules.parse_ips(value)))


NO_PIN = "Set the workplace's location before switching it on: check-ins are judged by it."


class SiteIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    address: str | None = Field(default=None, max_length=2000)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    radius_m: int = Field(default=200, ge=20, le=5000)
    office: Literal["AE", "IN"] = "AE"
    outside_rule: Literal["flag", "refuse"] = "flag"
    office_ips: str | None = Field(default=None, max_length=400)
    is_active: bool = True

    @field_validator("office_ips")
    @classmethod
    def _ips(cls, value: str | None) -> str | None:
        return _clean_ips(value)

    @model_validator(mode="after")
    def _pin(self) -> SiteIn:
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("give both latitude and longitude, or neither")
        if self.is_active and self.latitude is None:
            raise ValueError(NO_PIN)
        return self


class SiteCreate(SiteIn):
    #: None: a company office, for every team (administrators only).
    team_id: uuid.UUID | None = None


class SitePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    address: str | None = Field(default=None, max_length=2000)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    radius_m: int | None = Field(default=None, ge=20, le=5000)
    office: Literal["AE", "IN"] | None = None
    outside_rule: Literal["flag", "refuse"] | None = None
    office_ips: str | None = Field(default=None, max_length=400)
    is_active: bool | None = None
    #: Administrators only. True: a company office for every team. False: back
    #: to one team's (``team_id``), refused while other teams have staff there.
    is_global: bool | None = None
    team_id: uuid.UUID | None = None

    @field_validator("office_ips")
    @classmethod
    def _ips(cls, value: str | None) -> str | None:
        return _clean_ips(value)


def _site_out(site: AttendanceSite, staff: int) -> SiteOut:
    placed = site.latitude is not None and site.longitude is not None
    return SiteOut(
        id=site.id, team_id=site.team_id, team_name=site.team.name if site.team else None,
        is_global=site.team_id is None, name=site.name,
        address=site.address, latitude=site.latitude, longitude=site.longitude,
        radius_m=site.radius_m, office=site.office,  # type: ignore[arg-type]
        office_label=rules.OFFICE_NAMES.get(site.office, site.office),
        outside_rule=site.outside_rule,  # type: ignore[arg-type]
        office_ips=site.office_ips, is_active=site.is_active, staff_count=staff,
        map_url=map_url(site.latitude, site.longitude) if placed else None,  # type: ignore[arg-type]
    )


class ScheduleOut(BaseModel):
    id: uuid.UUID
    team_id: uuid.UUID
    person: PersonRef
    user_id: uuid.UUID | None = None
    person_id: uuid.UUID | None = None
    #: Never signed in to the ERP: the check-in link will ask them to.
    never_signed_in: bool
    site_id: uuid.UUID
    site_name: str
    office: Literal["AE", "IN"]
    weekdays: list[int]
    days_label: str
    starts_at: str
    ends_at: str
    times_label: str
    #: The end is the next morning.
    overnight: bool
    grace_minutes: int
    link_minutes_before: int
    valid_from: date | None
    valid_to: date | None
    note: str | None
    is_active: bool


def _hhmm(value: time) -> str:
    return f"{value.hour:02d}:{value.minute:02d}"


def _schedule_out(s: AttendanceSchedule) -> ScheduleOut:
    return ScheduleOut(
        id=s.id, team_id=s.team_id, person=_who(service.who_of(s)),
        user_id=s.user_id, person_id=s.person_id,
        # Someone without an account never signs in: their link is personal.
        never_signed_in=s.user is not None and s.user.last_login_at is None,
        site_id=s.site_id,
        site_name=s.site.name, office=s.site.office,  # type: ignore[arg-type]
        weekdays=sorted(s.weekdays), days_label=rules.days_label(s.weekdays),
        starts_at=_hhmm(s.starts_at), ends_at=_hhmm(s.ends_at),
        times_label=rules.times_label(s.starts_at, s.ends_at),
        overnight=rules.overnight(s.starts_at, s.ends_at), grace_minutes=s.grace_minutes,
        link_minutes_before=s.link_minutes_before,
        valid_from=s.valid_from, valid_to=s.valid_to, note=s.note, is_active=s.is_active,
    )


def _weekdays(value: list[int]) -> list[int]:
    days = sorted(set(value))
    if not days or any(d < 0 or d > 6 for d in days):
        raise ValueError("pick at least one weekday (0 = Monday … 6 = Sunday)")
    return days


class ScheduleIn(BaseModel):
    #: Someone with an account, or ``person_id``: someone without one.
    user_id: uuid.UUID | None = None
    person_id: uuid.UUID | None = None
    site_id: uuid.UUID
    weekdays: list[int]
    starts_at: time
    ends_at: time
    grace_minutes: int = Field(default=10, ge=0, le=240)
    link_minutes_before: int = Field(default=0, ge=0, le=120)
    valid_from: date | None = None
    valid_to: date | None = None
    note: str | None = Field(default=None, max_length=300)
    is_active: bool = True

    @field_validator("weekdays")
    @classmethod
    def _days(cls, value: list[int]) -> list[int]:
        return _weekdays(value)

    @model_validator(mode="after")
    def _ordered(self) -> ScheduleIn:
        if (self.user_id is None) == (self.person_id is None):
            raise ValueError("pick one person: a team member or someone without an account")
        if self.ends_at == self.starts_at:
            raise ValueError("the start and end can't be the same time (an end before the "
                             "start is a night shift that ends the next morning)")
        if self.valid_from and self.valid_to and self.valid_to < self.valid_from:
            raise ValueError("'until' must be on or after 'from'")
        return self


class ScheduleCreate(ScheduleIn):
    team_id: uuid.UUID


class SchedulePatch(BaseModel):
    site_id: uuid.UUID | None = None
    weekdays: list[int] | None = None
    starts_at: time | None = None
    ends_at: time | None = None
    grace_minutes: int | None = Field(default=None, ge=0, le=240)
    link_minutes_before: int | None = Field(default=None, ge=0, le=120)
    valid_from: date | None = None
    valid_to: date | None = None
    note: str | None = Field(default=None, max_length=300)
    is_active: bool | None = None

    @field_validator("weekdays")
    @classmethod
    def _days(cls, value: list[int] | None) -> list[int] | None:
        return None if value is None else _weekdays(value)


class MemberOut(BaseModel):
    person: PersonRef
    role_keys: list[str]
    never_signed_in: bool
    is_active: bool
    schedules: int


class Flag(BaseModel):
    key: str
    label: str


class MarkOut(BaseModel):
    id: uuid.UUID
    kind: Literal["in", "out"]
    #: ``phone``: tapped, with its location. ``manager``: added by a manager.
    source: Literal["phone", "manager"]
    at: datetime
    at_label: str
    minutes_from_due: int
    #: None on a manager's mark (no location).
    distance_m: float | None
    distance_label: str | None
    inside: bool | None
    accuracy_m: float | None
    flags: list[Flag]
    map_url: str | None
    ip: str | None
    #: Their own note; on a manager's mark, the manager's reason.
    note: str | None
    added_by_name: str | None


def _mark_out(m: AttendanceMark, office: str) -> MarkOut:
    placed = m.latitude is not None and m.longitude is not None
    return MarkOut(
        id=m.id, kind=m.kind, source=m.source,  # type: ignore[arg-type]
        at=m.at, at_label=rules.clock(m.at, office),
        minutes_from_due=m.minutes_from_due, distance_m=m.distance_m,
        distance_label=rules.nice_distance(m.distance_m) if m.distance_m is not None else None,
        inside=m.inside, accuracy_m=m.accuracy_m,
        flags=[Flag(key=f, label=rules.FLAG_LABELS.get(f, f)) for f in m.flags or []],
        map_url=map_url(m.latitude, m.longitude) if placed else None,  # type: ignore[arg-type]
        ip=m.ip, note=m.note,
        added_by_name=m.added_by.display_name if m.added_by_id and m.added_by else None,
    )


class ExcuseOut(BaseModel):
    id: uuid.UUID
    reason: str
    added_by_name: str | None
    created_at: datetime


class DayRowOut(BaseModel):
    day: date
    person: PersonRef
    schedule_id: uuid.UUID | None
    site_name: str
    office: str
    start_at: datetime
    end_at: datetime
    times_label: str
    status: str
    status_label: str
    #: Minutes late on a late check-in.
    late_minutes: int | None
    check_in: MarkOut | None
    check_out: MarkOut | None
    out_status: str | None
    out_label: str | None
    leave: str | None
    holiday: str | None
    excuse: ExcuseOut | None
    #: Hours between check-in and check-out.
    hours: float | None


def _row_out(r: DayRow) -> DayRowOut:
    late = r.check_in.minutes_from_due if r.check_in and r.status == rules.Status.LATE else None
    hours = None
    if r.check_in and r.check_out:
        hours = round((r.check_out.at - r.check_in.at).total_seconds() / 3600, 2)
    return DayRowOut(
        day=r.day, person=_who(r.who),
        schedule_id=r.schedule.id if r.schedule else None, site_name=r.site_name,
        office=r.office, start_at=r.start_at, end_at=r.end_at,
        times_label=(rules.times_label(r.schedule.starts_at, r.schedule.ends_at) if r.schedule
                     else f"{rules.clock(r.start_at, r.office)} – "
                          f"{rules.clock(r.end_at, r.office)}"),
        status=r.status, status_label=rules.STATUS_LABELS.get(r.status, r.status),
        late_minutes=late,
        check_in=_mark_out(r.check_in, r.office) if r.check_in else None,
        check_out=_mark_out(r.check_out, r.office) if r.check_out else None,
        out_status=r.out_status,
        out_label=rules.OUT_LABELS.get(r.out_status) if r.out_status else None,
        leave=r.leave, holiday=r.holiday, hours=hours,
        excuse=ExcuseOut(id=r.excuse.id, reason=r.excuse.reason, created_at=r.excuse.created_at,
                         added_by_name=r.excuse.added_by.display_name
                         if r.excuse.added_by else None) if r.excuse else None,
    )


class DayOut(BaseModel):
    day: date
    rows: list[DayRowOut]
    counts: dict[str, int]


# ── teams ──────────────────────────────────────────────────────────────


@router.get("/teams", response_model=TeamsOut, summary="Teams whose attendance I manage")
async def my_teams(scope: ManagerScope, session: Session) -> TeamsOut:
    teams = await service.teams_for(session, scope)
    return TeamsOut(every_team=scope.every_team,
                    teams=[TeamRef(id=t.id, name=t.name, slug=t.slug) for t in teams])


# ── workplaces ─────────────────────────────────────────────────────────


COMPANY_ONLY = "Company offices are set by an administrator."


async def _staff_counts(session: AsyncSession, site_ids: list[uuid.UUID],
                        team_ids: list[uuid.UUID] | None = None) -> dict[uuid.UUID, int]:
    """People on the schedule at each workplace; at a company office, only
    the teams asked about (a manager sees their own people there)."""
    if not site_ids:
        return {}
    query = (
        select(AttendanceSchedule.site_id, func.count(func.distinct(
            func.coalesce(AttendanceSchedule.user_id, AttendanceSchedule.person_id))))
        .where(AttendanceSchedule.site_id.in_(site_ids), AttendanceSchedule.is_active.is_(True))
        .group_by(AttendanceSchedule.site_id)
    )
    if team_ids is not None:
        query = query.where(AttendanceSchedule.team_id.in_(team_ids))
    return dict((await session.execute(query)).all())  # type: ignore[arg-type]


@router.get("/sites", response_model=list[SiteOut],
            summary="The company offices, and a team's own workplaces")
async def list_sites(scope: ManagerScope, session: Session,
                     team_id: Annotated[uuid.UUID | None, Query()] = None) -> list[SiteOut]:
    ids = await _team_ids(session, scope, team_id)
    sites = list((await session.scalars(
        select(AttendanceSite)
        .where(or_(AttendanceSite.team_id.in_(ids), AttendanceSite.team_id.is_(None)))
        .order_by(AttendanceSite.team_id.is_(None).desc(), AttendanceSite.is_active.desc(),
                  AttendanceSite.name)
    )).unique().all())
    counts = await _staff_counts(session, [s.id for s in sites], ids)
    return [_site_out(s, counts.get(s.id, 0)) for s in sites]


async def _site(session: AsyncSession, scope: Scope, site_id: uuid.UUID) -> AttendanceSite:
    """A workplace the caller may change: their team's, or (administrators)
    a company office."""
    site = await session.get(AttendanceSite, site_id)
    if site is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such workplace.")
    if site.team_id is None:
        if not scope.every_team:
            raise HTTPException(status.HTTP_403_FORBIDDEN, COMPANY_ONLY)
    else:
        await _team(session, scope, site.team_id)
    return site


@router.post("/sites", response_model=SiteOut, status_code=status.HTTP_201_CREATED,
             summary="Add a workplace: a team's own, or a company office")
async def create_site(payload: SiteCreate, user: CurrentUser, scope: ManagerScope,
                      session: Session) -> SiteOut:
    if payload.team_id is None and not scope.every_team:
        raise HTTPException(status.HTTP_403_FORBIDDEN, COMPANY_ONLY)
    team = await _team(session, scope, payload.team_id) if payload.team_id else None
    site = AttendanceSite(**payload.model_dump(exclude={"team_id"}),
                          team_id=team.id if team else None,
                          created_by_id=user.id, updated_by_id=user.id)
    site.team = team
    session.add(site)
    await session.flush()
    return _site_out(site, 0)


@router.patch("/sites/{site_id}", response_model=SiteOut, summary="Change a workplace")
async def update_site(site_id: uuid.UUID, payload: SitePatch, user: CurrentUser,
                      scope: ManagerScope, session: Session) -> SiteOut:
    site = await _site(session, scope, site_id)
    fields = payload.model_fields_set
    if "is_global" in fields and payload.is_global is not None:
        if not scope.every_team:
            raise HTTPException(status.HTTP_403_FORBIDDEN, COMPANY_ONLY)
        if payload.is_global:
            site.team_id, site.team = None, None
        elif site.team_id is None:
            if payload.team_id is None:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                    "Say which team the workplace is for.")
            team = await _team(session, scope, payload.team_id)
            others = await session.scalar(
                select(func.count()).select_from(AttendanceSchedule)
                .where(AttendanceSchedule.site_id == site.id,
                       AttendanceSchedule.team_id != team.id))
            if others:
                raise HTTPException(status.HTTP_409_CONFLICT,
                                    f"Other teams have {others} schedule(s) at {site.name}. "
                                    "Move them first, or keep it a company office.")
            site.team_id, site.team = team.id, team
    for key in fields - {"is_global", "team_id"}:
        value = getattr(payload, key)
        if value is None and key not in ("address", "office_ips"):
            continue
        setattr(site, key, value)
    if (site.latitude is None) != (site.longitude is None):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "Give both latitude and longitude.")
    if site.is_active and site.latitude is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, NO_PIN)
    site.updated_by_id = user.id
    await session.flush()
    ids = None if site.team_id is None else [site.team_id]
    counts = await _staff_counts(session, [site.id], ids)
    return _site_out(site, counts.get(site.id, 0))


@router.delete("/sites/{site_id}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Remove a workplace and the schedules at it")
async def delete_site(site_id: uuid.UUID, scope: ManagerScope, session: Session) -> Response:
    site = await _site(session, scope, site_id)
    await session.delete(site)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── staff and their schedules ──────────────────────────────────────────


@router.get("/members", response_model=list[MemberOut], summary="A team's people")
async def list_members(team_id: Annotated[uuid.UUID, Query()], scope: ManagerScope,
                       session: Session) -> list[MemberOut]:
    team = await _team(session, scope, team_id)
    members = await teams_service.list_members(session, team.id)
    counts = dict((await session.execute(
        select(AttendanceSchedule.user_id, func.count())
        .where(AttendanceSchedule.team_id == team.id)
        .group_by(AttendanceSchedule.user_id)
    )).all())
    return [
        MemberOut(person=_person(u), role_keys=sorted({r.role.key for r in rows}),
                  never_signed_in=u.last_login_at is None, is_active=u.is_active,
                  schedules=counts.get(u.id, 0))  # type: ignore[arg-type]
        for u, rows in members
    ]


@router.get("/schedules", response_model=list[ScheduleOut], summary="Who works where, when")
async def list_schedules(scope: ManagerScope, session: Session,
                         team_id: Annotated[uuid.UUID | None, Query()] = None
                         ) -> list[ScheduleOut]:
    ids = await _team_ids(session, scope, team_id)
    found = list((await session.scalars(
        select(AttendanceSchedule).where(AttendanceSchedule.team_id.in_(ids))
    )).unique().all())
    found.sort(key=lambda s: (not s.is_active, s.who_name.casefold(), s.starts_at))
    return [_schedule_out(s) for s in found]


async def _clash(session: AsyncSession, *, who: service.Who, weekdays: list[int],
                 starts_at: time, ends_at: time, valid_from: date | None,
                 valid_to: date | None, skip: uuid.UUID | None = None) -> str | None:
    """Another of their schedules at the same time on a shared weekday."""
    mine_q = (AttendanceSchedule.user_id == who.user_id if who.user_id
              else AttendanceSchedule.person_id == who.person_id)
    others = (await session.scalars(
        select(AttendanceSchedule).where(mine_q, AttendanceSchedule.is_active.is_(True))
    )).unique().all()
    mine = rules.week_intervals(weekdays, starts_at, ends_at)
    for o in others:
        if o.id == skip:
            continue
        if not rules.clashes(mine, rules.week_intervals(o.weekdays, o.starts_at, o.ends_at)):
            continue
        if (valid_to and o.valid_from and valid_to < o.valid_from) or \
                (o.valid_to and valid_from and o.valid_to < valid_from):
            continue
        return (f"{o.who_name} is already on the schedule at {o.site.name} "
                f"({rules.days_label(o.weekdays)}, "
                f"{rules.times_label(o.starts_at, o.ends_at)}).")
    return None


@router.post("/schedules", response_model=ScheduleOut, status_code=status.HTTP_201_CREATED,
             summary="Put someone on the schedule")
async def create_schedule(payload: ScheduleCreate, user: CurrentUser, scope: ManagerScope,
                          session: Session) -> ScheduleOut:
    team = await _team(session, scope, payload.team_id)
    member: User | None = None
    outsider: AttendancePerson | None = None
    if payload.user_id is not None:
        member = await session.get(User, payload.user_id)
        if member is None or not await service.is_member(session, team.id, member.id):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                f"Pick someone in {team.name}. Add them to the team first.")
        who = service.Who.of_user(member)
    else:
        outsider = await session.get(AttendancePerson, payload.person_id)
        if outsider is None or outsider.user_id is not None or outsider.team_id != team.id \
                or not outsider.is_active:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                f"Pick someone on {team.name}'s list.")
        who = service.Who.of_person(outsider)
    site = await session.get(AttendanceSite, payload.site_id)
    # A company office (no team) or one of this team's own.
    if site is None or site.team_id not in (None, team.id):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"Pick one of {team.name}'s workplaces.")
    clash = await _clash(session, who=who, weekdays=payload.weekdays,
                         starts_at=payload.starts_at, ends_at=payload.ends_at,
                         valid_from=payload.valid_from, valid_to=payload.valid_to)
    if clash:
        raise HTTPException(status.HTTP_409_CONFLICT, clash)
    schedule = AttendanceSchedule(
        **payload.model_dump(exclude={"team_id"}), team_id=team.id,
        created_by_id=user.id, updated_by_id=user.id,
    )
    schedule.user, schedule.person, schedule.site = member, outsider, site
    session.add(schedule)
    await session.flush()
    return _schedule_out(schedule)


async def _schedule(session: AsyncSession, scope: Scope, schedule_id: uuid.UUID
                    ) -> AttendanceSchedule:
    schedule = await session.get(AttendanceSchedule, schedule_id)
    if schedule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such schedule.")
    await _team(session, scope, schedule.team_id)
    return schedule


@router.patch("/schedules/{schedule_id}", response_model=ScheduleOut,
              summary="Change someone's schedule")
async def update_schedule(schedule_id: uuid.UUID, payload: SchedulePatch, user: CurrentUser,
                          scope: ManagerScope, session: Session) -> ScheduleOut:
    schedule = await _schedule(session, scope, schedule_id)
    changes = {k: getattr(payload, k) for k in payload.model_fields_set}
    for key in ("site_id", "weekdays", "starts_at", "ends_at", "grace_minutes",
                "link_minutes_before", "is_active"):
        if key in changes and changes[key] is None:
            del changes[key]
    if "site_id" in changes:
        site = await session.get(AttendanceSite, changes["site_id"])
        if site is None or site.team_id not in (None, schedule.team_id):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                "Pick one of this team's workplaces.")
        schedule.site = site
    merged = {
        "weekdays": changes.get("weekdays", schedule.weekdays),
        "starts_at": changes.get("starts_at", schedule.starts_at),
        "ends_at": changes.get("ends_at", schedule.ends_at),
        "valid_from": changes.get("valid_from", schedule.valid_from),
        "valid_to": changes.get("valid_to", schedule.valid_to),
    }
    if merged["ends_at"] == merged["starts_at"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "The start and end can't be the same time.")
    if merged["valid_from"] and merged["valid_to"] and merged["valid_to"] < merged["valid_from"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "'Until' must be on or after 'from'.")
    if changes.get("is_active", schedule.is_active):
        clash = await _clash(session, who=service.who_of(schedule), skip=schedule.id,
                             **merged)
        if clash:
            raise HTTPException(status.HTTP_409_CONFLICT, clash)
    for key, value in changes.items():
        setattr(schedule, key, value)
    schedule.updated_by_id = user.id
    await session.flush()
    return _schedule_out(schedule)


@router.delete("/schedules/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Take someone off the schedule (their marks stay)")
async def delete_schedule(schedule_id: uuid.UUID, scope: ManagerScope,
                          session: Session) -> Response:
    schedule = await _schedule(session, scope, schedule_id)
    await session.delete(schedule)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── a manager's corrections ────────────────────────────────────────────


class CorrectionIn(BaseModel):
    schedule_id: uuid.UUID
    day: date
    #: ``in`` / ``out``: add the check-in or check-out the phone didn't make.
    #: ``excuse``: the day doesn't count against them.
    kind: Literal["in", "out", "excuse"]
    #: The time, in the workplace's clock, for ``in`` and ``out``.
    at: time | None = None
    reason: str = Field(min_length=3, max_length=300)

    @model_validator(mode="after")
    def _time_given(self) -> CorrectionIn:
        if self.kind != "excuse" and self.at is None:
            raise ValueError("give the time of the check-in or check-out")
        return self


@router.post("/corrections", response_model=DayRowOut, status_code=status.HTTP_201_CREATED,
             summary="Add a missed check-in or check-out, or excuse a day")
async def correct(payload: CorrectionIn, user: CurrentUser, scope: ManagerScope,
                  session: Session) -> DayRowOut:
    schedule = await _schedule(session, scope, payload.schedule_id)
    now = service.utcnow()
    try:
        if payload.kind == "excuse":
            await service.excuse_day(session, actor=user, schedule=schedule, day=payload.day,
                                     reason=payload.reason, now=now)
        else:
            await service.add_manual_mark(session, actor=user, schedule=schedule,
                                          day=payload.day, kind=payload.kind,
                                          clock=payload.at,  # type: ignore[arg-type]
                                          reason=payload.reason, now=now)
    except AttendanceError as exc:
        raise _fail(exc) from exc
    rows = await service.rows_between(session, team_ids=[schedule.team_id], start=payload.day,
                                      end=payload.day, now=now)
    row = next((r for r in rows if r.schedule and r.schedule.id == schedule.id), None)
    if row is None:  # pragma: no cover - the day was just checked to be a working day
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That day isn't on the schedule.")
    return _row_out(row)


@router.delete("/marks/{mark_id}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Remove a check-in or check-out a manager added")
async def delete_mark(mark_id: uuid.UUID, scope: ManagerScope, session: Session) -> Response:
    mark = await session.get(AttendanceMark, mark_id)
    if mark is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such mark.")
    await _team(session, scope, mark.team_id)
    try:
        await service.remove_manual_mark(session, mark)
    except AttendanceError as exc:
        raise _fail(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/excuses/{excuse_id}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Take back an excused day")
async def delete_excuse(excuse_id: uuid.UUID, scope: ManagerScope, session: Session) -> Response:
    excuse = await session.get(AttendanceExcuse, excuse_id)
    if excuse is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such excuse.")
    await _team(session, scope, excuse.team_id)
    await session.delete(excuse)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── the day and the report ─────────────────────────────────────────────


def _counts(rows: list[DayRowOut]) -> dict[str, int]:
    out: dict[str, int] = {"scheduled": len(rows)}
    for r in rows:
        out[r.status] = out.get(r.status, 0) + 1
        if r.check_in and any(f.key == "outside" for f in r.check_in.flags):
            out["outside"] = out.get("outside", 0) + 1
        if r.out_status:
            out[r.out_status] = out.get(r.out_status, 0) + 1
    return out


@router.get("/day", response_model=DayOut, summary="Everyone's day: in, late, not in, away")
async def day(scope: ManagerScope, session: Session,
              team_id: Annotated[uuid.UUID | None, Query()] = None,
              on: Annotated[date | None, Query(alias="date")] = None) -> DayOut:
    ids = await _team_ids(session, scope, team_id)
    now = service.utcnow()
    the_day = on or rules.local_today("AE", now)
    rows = await service.rows_between(session, team_ids=ids, start=the_day, end=the_day,
                                      now=now)
    out = [_row_out(r) for r in rows]
    return DayOut(day=the_day, rows=out, counts=_counts(out))


async def _report(session: AsyncSession, scope: Scope, team_id: uuid.UUID | None,
                  start: date, end: date) -> list[DayRowOut]:
    ids = await _team_ids(session, scope, team_id)
    try:
        rows = await service.rows_between(session, team_ids=ids, start=start, end=end,
                                          now=service.utcnow())
    except AttendanceError as exc:
        raise _fail(exc) from exc
    return [_row_out(r) for r in rows]


@router.get("/report", response_model=list[DayRowOut], summary="Each person's days, by date")
async def report(scope: ManagerScope, session: Session, start: Annotated[date, Query()],
                 end: Annotated[date, Query()],
                 team_id: Annotated[uuid.UUID | None, Query()] = None) -> list[DayRowOut]:
    return await _report(session, scope, team_id, start, end)


def _metres(m: MarkOut | None) -> str | int:
    return round(m.distance_m) if m and m.distance_m is not None else ""


def _flags(m: MarkOut | None) -> str:
    return "; ".join(f.label for f in m.flags) if m else ""


BOM = chr(0xFEFF)


def _csv(rows: list[list], name: str) -> Response:
    buffer = io.StringIO()
    csv.writer(buffer).writerows(rows)
    return Response(
        # The byte-order mark makes Excel read the file as UTF-8.
        content=BOM + buffer.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get("/report.csv", summary="The report as a spreadsheet")
async def report_csv(scope: ManagerScope, session: Session, start: Annotated[date, Query()],
                     end: Annotated[date, Query()],
                     team_id: Annotated[uuid.UUID | None, Query()] = None) -> Response:
    rows = await _report(session, scope, team_id, start, end)
    lines: list[list] = [["Date", "Person", "Email", "Workplace", "Hours", "Status",
                          "Late (min)", "Check in", "In distance (m)", "In flags", "Check out",
                          "Out", "Out distance (m)", "Out flags", "Worked (h)", "Leave",
                          "Holiday", "Excused"]]
    for r in rows:
        i, o = r.check_in, r.check_out
        lines.append([
            r.day.isoformat(), r.person.name, r.person.email or "", r.site_name,
            r.times_label,
            r.status_label, r.late_minutes or "", i.at_label if i else "", _metres(i),
            _flags(i), o.at_label if o else "", r.out_label or "", _metres(o), _flags(o),
            r.hours if r.hours is not None else "", r.leave or "", r.holiday or "",
            r.excuse.reason if r.excuse else "",
        ])
    return _csv(lines, f"attendance {start.isoformat()} to {end.isoformat()}.csv")


#: One letter per day on the month sheet.
SHEET_CODES: dict[str, str] = {
    rules.Status.ON_TIME: "P", rules.Status.LATE: "L", rules.Status.NOT_IN: "A",
    rules.Status.ABSENT: "A", rules.Status.LEAVE: "LV", rules.Status.HOLIDAY: "H",
    rules.Status.EXCUSED: "E", rules.Status.UPCOMING: "", rules.Status.DUE: "",
}


def _month(value: str) -> tuple[date, date]:
    try:
        first = datetime.strptime(value, "%Y-%m").date()
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "month is YYYY-MM, like 2026-11.") from exc
    after = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return first, after - timedelta(days=1)


@router.get("/sheet.csv", summary="The month sheet: people by days, with totals")
async def sheet_csv(scope: ManagerScope, session: Session, month: Annotated[str, Query()],
                    team_id: Annotated[uuid.UUID | None, Query()] = None) -> Response:
    first, last = _month(month)
    rows = await _report(session, scope, team_id, first, last)
    days = [first + timedelta(days=n) for n in range((last - first).days + 1)]
    people: dict[uuid.UUID, tuple[PersonRef, dict[date, list[DayRowOut]]]] = {}
    for r in rows:
        people.setdefault(r.person.id, (r.person, {}))[1].setdefault(r.day, []).append(r)
    totals = ["Present", "Late", "Absent", "Leave", "Holiday", "Excused", "Hours"]
    lines: list[list] = [["Person", "Email", *[f"{d.day} {d:%a}" for d in days], *totals]]
    for person, by_day in sorted(people.values(), key=lambda p: p[0].name.casefold()):
        count = dict.fromkeys(totals, 0.0)
        cells = []
        for d in days:
            codes = []
            for r in by_day.get(d, []):
                code = SHEET_CODES.get(r.status, "")
                codes.append(code)
                count["Present"] += r.status in (rules.Status.ON_TIME, rules.Status.LATE)
                count["Late"] += r.status == rules.Status.LATE
                count["Absent"] += r.status in (rules.Status.ABSENT, rules.Status.NOT_IN)
                count["Leave"] += r.status == rules.Status.LEAVE
                count["Holiday"] += r.status == rules.Status.HOLIDAY
                count["Excused"] += r.status == rules.Status.EXCUSED
                count["Hours"] += r.hours or 0
            cells.append("/".join(c for c in codes if c))
        lines.append([person.name, person.email or "", *cells,
                      *[int(count[k]) for k in totals[:-1]], round(count["Hours"], 1)])
    lines.append([])
    lines.append(["P present on time, L late, A absent, LV leave, H holiday, E excused"])
    return _csv(lines, f"attendance sheet {month}.csv")


# ── the person's own ───────────────────────────────────────────────────


class MyOut(BaseModel):
    name: str
    today: list[DayRowOut]
    recent: list[DayRowOut]
    #: The phone app may keep a tap made with no signal and send it later.
    takes_late: bool = True
    #: Their face is set up.
    face: bool = False
    #: It hasn't matched on this phone yet, so a check-in here asks for it.
    ask_face: bool = False
    #: They have a Hamdaz account, so the app can offer the rest of it.
    account: bool = True
    #: Their employee ID for the app, when they were given one.
    uid: str | None = None
    #: Blue or pink, as the Organisation page has them: the app's face scan
    #: wears it.
    colour: Literal["blue", "pink"] | None = None


@router.get("/my", response_model=MyOut, summary="My day, and my last two weeks")
async def my(user: AttendanceUser, session: Session) -> MyOut:
    now = service.utcnow()
    today = await service.my_today(session, user, now)
    end = rules.local_today("AE", now) - timedelta(days=1)
    recent = await service.rows_between(session, team_ids=[], start=end - timedelta(days=13),
                                        end=end, now=now, who=service.Who.of_user(user))
    recent = [r for r in recent if r.status not in (rules.Status.UPCOMING,)]
    recent.sort(key=lambda r: (r.day, r.start_at), reverse=True)
    return MyOut(name=user.display_name, today=[_row_out(r) for r in today],
                 recent=[_row_out(r) for r in recent])


class MarkIn(BaseModel):
    schedule_id: uuid.UUID
    kind: Literal["in", "out"]
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy_m: float | None = Field(default=None, ge=0, le=1_000_000)
    note: str | None = Field(default=None, max_length=300)
    #: The phone app's: when it was tapped (no signal then), and whether the
    #: phone says its location is a fake one.
    tapped_at: AwareDatetime | None = None
    mocked: bool = False
    #: The face check just made for it (``attendance.faces``).
    face: str | None = Field(default=None, max_length=1000)


class MarkResult(BaseModel):
    message: str
    row: DayRowOut | None


@router.post("/my/marks", response_model=MarkResult, status_code=status.HTTP_201_CREATED,
             summary="Check in or out, with where the phone is")
async def mark(payload: MarkIn, request: Request, user: AttendanceUser,
               session: Session) -> MarkResult:
    now = service.utcnow()
    client = service.Client(
        ip=rules.client_ip(request.headers.get("x-forwarded-for"),
                           request.client.host if request.client else None),
        user_agent=request.headers.get("user-agent"),
        device=(request.cookies.get(DEVICE_COOKIE) or "")[:64] or None,
    )
    try:
        made = await service.make_mark(
            session, user=user, client=client, now=now,
            data=service.MarkInput(schedule_id=payload.schedule_id, kind=payload.kind,
                                   latitude=payload.latitude, longitude=payload.longitude,
                                   accuracy_m=payload.accuracy_m, note=payload.note),
            # Their face is set up for the app; this page can't ask for it.
            extra_flags=["no_face"] if await service.has_face(session, user.id) else [],
        )
    except AttendanceError as exc:
        raise _fail(exc) from exc
    return await mark_reply(session, service.Who.of_user(user), made, now)


async def mark_reply(session: AsyncSession, who: service.Who, made: AttendanceMark,
                     now) -> MarkResult:
    """What the phone shows after a mark: when, where, and whether it was late."""
    site_name, office = made.site_name, "AE"
    today = await service.my_today(session, who, now)
    row = next((r for r in today if r.schedule and r.schedule.id == made.schedule_id), None)
    if row is not None:
        office = row.office
    when = rules.clock(made.at, office)
    where = (f"at {site_name}" if made.inside
             else f"{rules.nice_distance(made.distance_m)} from {site_name}")
    if made.kind == "in":
        late = made.minutes_from_due
        grace = row.grace_minutes if row else 0
        lead = f"Checked in {when}, {where}."
        tail = f" That's {late} min late." if late > grace else ""
    else:
        lead, tail = f"Checked out {when}, {where}.", ""
    if not made.inside:
        tail += " You're outside the workplace, so your manager will see it flagged."
    return MarkResult(message=lead + tail, row=_row_out(row) if row else None)


@router.post("/my/forget-phone", status_code=status.HTTP_204_NO_CONTENT,
             summary="Sign this phone out of attendance")
async def forget_my_phone(request: Request, session: Session,
                          settings: Annotated[Settings, Depends(get_settings)]) -> Response:
    """The person's own: the next link asks them to sign in again. Nothing to
    do (no pass, or one already gone) is not an error."""
    now = service.utcnow()
    found = await passes.check(session, request.cookies.get(passes.PASS_COOKIE), now=now,
                               days=settings.attendance_remember_days)
    if found is not None:
        user, row = found
        await passes.forget(session, row, by=user.id, now=now)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    passes.clear_cookie(response, settings)
    return response


# ── remembered phones, for a manager ───────────────────────────────────


class PhoneOut(BaseModel):
    id: uuid.UUID
    person: PersonRef
    label: str
    created_at: datetime
    last_used_at: datetime
    #: When it lapses unless it is used again.
    expires_at: datetime


@router.get("/phones", response_model=list[PhoneOut],
            summary="The team's phones remembered for attendance")
async def list_phones(team_id: Annotated[uuid.UUID, Query()], scope: ManagerScope,
                      session: Session, settings: Annotated[Settings, Depends(get_settings)]
                      ) -> list[PhoneOut]:
    team = await _team(session, scope, team_id)
    now = service.utcnow()
    days = settings.attendance_remember_days
    rows = (await session.execute(
        select(AttendancePass, User)
        .join(User, User.id == AttendancePass.user_id)
        .where(AttendancePass.user_id.in_(
            select(TeamMembership.user_id).where(TeamMembership.team_id == team.id)),
               *passes.live(now, days))
        .order_by(AttendancePass.last_used_at.desc())
    )).all()
    return [PhoneOut(id=p.id, person=_person(u), label=passes.phone_label(p.user_agent),
                     created_at=p.created_at, last_used_at=p.last_used_at,
                     expires_at=p.last_used_at + timedelta(days=days)) for p, u in rows]


@router.delete("/phones/{phone_id}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Forget a remembered phone: its next link asks to sign in")
async def forget_phone(phone_id: uuid.UUID, team_id: Annotated[uuid.UUID, Query()],
                       user: CurrentUser, scope: ManagerScope, session: Session) -> Response:
    team = await _team(session, scope, team_id)
    row = await session.get(AttendancePass, phone_id)
    if row is None or not await service.is_member(session, team.id, row.user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such phone in this team.")
    if row.forgotten_at is None:
        await passes.forget(session, row, by=user.id, now=service.utcnow())
    return Response(status_code=status.HTTP_204_NO_CONTENT)
