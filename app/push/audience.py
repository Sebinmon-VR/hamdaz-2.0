"""Who a message is for, and which of their phones can be reached.

The same rules as the holiday calendar (``app.hr.calendar_audience``): active
teams only, people who still work here, a team's members read at the send. Added
here: staff who have only an employee ID. They have no account, so they are in
no team the ERP knows of; attendance does know, by the team that added them and
the workplaces on their schedule.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.phone import TOKEN_DAYS
from app.hr import calendar_audience
from app.models.app_session import AppSession
from app.models.attendance import AttendancePerson, AttendanceSchedule, AttendanceSite
from app.models.hr_calendar import OFFICE_LABELS, Office
from app.models.push import PushPhone
from app.models.team import Team
from app.models.user import User


@dataclass(frozen=True, slots=True)
class Reached:
    """One person: an account, or an employee ID alone."""

    name: str
    user_id: uuid.UUID | None = None
    person_id: uuid.UUID | None = None
    email: str | None = None

    @property
    def key(self) -> uuid.UUID:
        return self.user_id or self.person_id  # type: ignore[return-value]


@dataclass(frozen=True, slots=True)
class Audience:
    office: str
    team_ids: list[uuid.UUID] = field(default_factory=list)
    user_ids: list[uuid.UUID] = field(default_factory=list)
    person_ids: list[uuid.UUID] = field(default_factory=list)

    @classmethod
    def of(cls, row) -> Audience:
        """From a row that keeps the lists as text (a message or a switch)."""
        return cls(office=row.office, team_ids=_ids(row.team_ids), user_ids=_ids(row.user_ids),
                   person_ids=_ids(getattr(row, "person_ids", None) or []))


def _ids(values: Iterable[str]) -> list[uuid.UUID]:
    out = []
    for value in values or []:
        try:
            out.append(uuid.UUID(str(value)))
        except ValueError:
            continue
    return out


def _id_only():
    """Attendance's own people: active, with no account."""
    return select(AttendancePerson).where(
        AttendancePerson.user_id.is_(None), AttendancePerson.is_active.is_(True),
        exists().where(Team.id == AttendancePerson.team_id, Team.archived_at.is_(None)))


async def id_only_people(session: AsyncSession) -> list[AttendancePerson]:
    return list((await session.scalars(
        _id_only().order_by(func.lower(AttendancePerson.name)))).unique().all())


async def people(session: AsyncSession, to: Audience, today: date) -> list[Reached]:
    """Everybody it is for today, once each, by name."""
    users = await calendar_audience.recipients(
        session, office=to.office, team_ids=to.team_ids, user_ids=to.user_ids, today=today)
    found = [Reached(name=u.display_name, user_id=u.id, email=u.email) for u in users]

    query = _id_only()
    if to.office in (Office.UAE.value, Office.INDIA.value):
        query = query.where(exists().where(
            AttendanceSchedule.person_id == AttendancePerson.id,
            AttendanceSchedule.is_active.is_(True),
            AttendanceSchedule.site_id == AttendanceSite.id,
            AttendanceSite.office == to.office))
    elif to.office == Office.SELECTED.value:
        if not to.team_ids and not to.person_ids:
            return found
        query = query.where(or_(AttendancePerson.team_id.in_(to.team_ids),
                                AttendancePerson.id.in_(to.person_ids)))
    found += [Reached(name=p.display_name, person_id=p.id)
              for p in (await session.scalars(query)).unique().all()]
    return sorted(found, key=lambda r: r.name.lower())


async def phones(session: AsyncSession, *, alerts: bool = False
                 ) -> dict[uuid.UUID, list[PushPhone]]:
    """Every phone that may be sent to now, by whose it is.

    Only while its sign-in lives: signing out, a lost phone switched off, or a
    check-in link that was reset ends its notifications too, even if the phone
    never got to say so. ``alerts``: only phones signed in to all of Hamdaz.
    """
    signed_in = exists().where(
        AppSession.user_id == PushPhone.user_id, AppSession.device == PushPhone.device,
        AppSession.ended_at.is_(None),
        AppSession.created_at > datetime.now(UTC) - timedelta(days=TOKEN_DAYS))
    by_id = exists().where(
        AttendancePerson.id == PushPhone.person_id, AttendancePerson.is_active.is_(True),
        AttendancePerson.link_version == PushPhone.link_version)
    full = PushPhone.person_id.is_(None) & signed_in
    rows = await session.scalars(select(PushPhone).where(
        PushPhone.gone_at.is_(None),
        full if alerts else or_(full, PushPhone.person_id.is_not(None) & by_id)))
    out: dict[uuid.UUID, list[PushPhone]] = {}
    for phone in rows.all():
        out.setdefault(phone.user_id or phone.person_id, []).append(phone)
    return out


async def label(session: AsyncSession, to: Audience) -> str:
    """"UAE office", or "Presale, AI + 2 people"."""
    if to.office != Office.SELECTED.value:
        return OFFICE_LABELS.get(to.office, to.office)
    names = list((await session.scalars(
        select(Team.name).where(Team.id.in_(to.team_ids)).order_by(func.lower(Team.name))
    )).all()) if to.team_ids else []
    one = len(to.user_ids) + len(to.person_ids)
    if one == 1 and not names:
        name = await session.scalar(
            select(User.display_name).where(User.id == to.user_ids[0])) if to.user_ids else \
            await session.scalar(select(AttendancePerson.name).where(
                AttendancePerson.id == to.person_ids[0]))
        return name or "1 person"
    parts = [", ".join(names)] if names else []
    if one:
        parts.append(f"{one} {'person' if one == 1 else 'people'}")
    return " + ".join(parts) or "Nobody"
