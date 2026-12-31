"""Who a calendar entry is for: everybody, one office, or chosen teams and people.

The same answer drives the dashboard (who sees the card and the pop-up) and the
email (who is mailed). Two rules keep anybody extra out:

* **Active teams only.** An archived team cannot be picked, and if a picked team
  is archived later its members stop counting.
* **People who still work here.** A switched-off account, or anybody whose last
  working day has passed, is never shown it and never mailed, whichever way
  they were chosen.

A team's members are read when it matters — on the dashboard, and at the send —
not copied when the entry is saved, so somebody who joins Presale a day later
gets the Presale holiday too.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.employment import EmployeeExit
from app.models.hr_calendar import (
    OFFICE_LABELS,
    HrCalendarEntry,
    HrCalendarPerson,
    HrCalendarTeam,
    Office,
)
from app.models.payroll import PayrollEmployee
from app.models.team import Team, TeamMembership
from app.models.user import User


def still_here(today: date):
    """A user who works here today: switched on, and not past a last working day."""
    left = exists().where(
        EmployeeExit.user_id == User.id, EmployeeExit.last_working_day < today
    )
    return and_(User.is_active.is_(True), ~left)


def _active_team_member(user_id, team_ids_clause):
    return exists().where(
        TeamMembership.user_id == user_id,
        TeamMembership.team_id == Team.id,
        Team.archived_at.is_(None),
        team_ids_clause,
    )


def for_viewer(office: str | None, user_id: uuid.UUID):
    """The entries one person should see on their dashboard.

    Office entries work as before: everyone's, plus their own office's, or every
    office's when payroll does not know them. A "selected" entry only for those
    it names: a member of one of its active teams, or a person picked by name.
    """
    if office is None:
        office_clause = HrCalendarEntry.office != Office.SELECTED.value
    else:
        office_clause = HrCalendarEntry.office.in_([Office.ALL.value, office])
    by_team = exists().where(
        HrCalendarTeam.entry_id == HrCalendarEntry.id,
        HrCalendarTeam.team_id == Team.id,
        Team.archived_at.is_(None),
        TeamMembership.team_id == Team.id,
        TeamMembership.user_id == user_id,
    )
    by_name = exists().where(
        HrCalendarPerson.entry_id == HrCalendarEntry.id,
        HrCalendarPerson.user_id == user_id,
    )
    return or_(
        office_clause,
        and_(HrCalendarEntry.office == Office.SELECTED.value, or_(by_team, by_name)),
    )


# ── what HR can pick ───────────────────────────────────────────────────


@dataclass(slots=True)
class TeamChoice:
    id: uuid.UUID
    name: str
    #: Members who still work here: the people ticking it would reach.
    members: int


async def active_teams(session: AsyncSession, today: date) -> list[TeamChoice]:
    """Teams that are not archived, with how many current staff are in each."""
    counted = (
        select(TeamMembership.team_id, func.count(func.distinct(TeamMembership.user_id)))
        .join(User, User.id == TeamMembership.user_id)
        .where(still_here(today))
        .group_by(TeamMembership.team_id)
        .subquery()
    )
    rows = await session.execute(
        select(Team.id, Team.name, func.coalesce(counted.c.count, 0))
        .outerjoin(counted, counted.c.team_id == Team.id)
        .where(Team.archived_at.is_(None))
        .order_by(func.lower(Team.name))
    )
    return [TeamChoice(id=i, name=n, members=int(c)) for i, n, c in rows.all()]


async def active_people(session: AsyncSession, today: date) -> list[User]:
    """Everybody who still works here, by name."""
    return list(
        (
            await session.scalars(
                select(User).where(still_here(today)).order_by(func.lower(User.display_name))
            )
        ).all()
    )


async def usable_team_ids(session: AsyncSession, ids: Iterable[uuid.UUID]) -> list[uuid.UUID]:
    """The ids that are real, active teams, in the order given."""
    ids = list(dict.fromkeys(ids))
    if not ids:
        return []
    found = set(
        (
            await session.scalars(
                select(Team.id).where(Team.id.in_(ids), Team.archived_at.is_(None))
            )
        ).all()
    )
    return [i for i in ids if i in found]


async def usable_user_ids(
    session: AsyncSession, ids: Iterable[uuid.UUID], today: date
) -> list[uuid.UUID]:
    """The ids that are people who still work here, in the order given."""
    ids = list(dict.fromkeys(ids))
    if not ids:
        return []
    found = set(
        (
            await session.scalars(select(User.id).where(User.id.in_(ids), still_here(today)))
        ).all()
    )
    return [i for i in ids if i in found]


# ── who it reaches ─────────────────────────────────────────────────────


async def recipients(
    session: AsyncSession,
    *,
    office: str,
    team_ids: Iterable[uuid.UUID],
    user_ids: Iterable[uuid.UUID],
    today: date,
) -> list[User]:
    """Everybody one audience reaches today, once each, by name.

    For an office that means the people payroll puts in it. Somebody payroll
    does not know sees every office's entries on the dashboard (better than
    missing one), but is not *mailed* an office's holiday: an email is a claim
    that it applies to them.
    """
    query = select(User).where(still_here(today))
    if office == Office.ALL.value:
        pass
    elif office in (Office.UAE.value, Office.INDIA.value):
        query = query.where(
            exists().where(
                PayrollEmployee.user_id == User.id,
                PayrollEmployee.country == office,
                or_(PayrollEmployee.left_on.is_(None), PayrollEmployee.left_on >= today),
            )
        )
    else:
        teams = list(team_ids)
        people = list(user_ids)
        if not teams and not people:
            return []
        clauses = []
        if teams:
            clauses.append(_active_team_member(User.id, TeamMembership.team_id.in_(teams)))
        if people:
            clauses.append(User.id.in_(people))
        query = query.where(or_(*clauses))
    return list(
        (await session.scalars(query.order_by(func.lower(User.display_name)))).unique().all()
    )


async def entry_recipients(
    session: AsyncSession, entry: HrCalendarEntry, today: date
) -> list[User]:
    return await recipients(
        session,
        office=entry.office,
        team_ids=[link.team_id for link in entry.team_links],
        user_ids=[link.user_id for link in entry.person_links],
        today=today,
    )


def audience_label(entry: HrCalendarEntry) -> str:
    """"UAE office", or "Presale, AI + 2 people" for a selected entry."""
    if entry.office != Office.SELECTED.value:
        return OFFICE_LABELS.get(entry.office, entry.office)
    names = sorted((link.team.name for link in entry.team_links), key=str.lower)
    people = len(entry.person_links)
    parts = [", ".join(names)] if names else []
    if people:
        parts.append(f"{people} {'person' if people == 1 else 'people'}")
    return " + ".join(parts) or "Nobody chosen"
