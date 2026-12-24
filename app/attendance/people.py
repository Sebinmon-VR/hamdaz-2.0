"""The team page's people beyond their accounts: staff without one, and
everyone's WhatsApp number and personal link.

Decided 2026-12-01: a manager adds staff with no Microsoft account here (name,
WhatsApp number), then puts them on the schedule like anyone else; account
holders' WhatsApp numbers are typed in their drawer. Anyone with a number is
sent their check-in link on WhatsApp, with their personal link in it.

"Remove" switches someone off rather than deleting them: their marks are the
record, and stay.
"""

from __future__ import annotations

import re
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance import links, service
from app.attendance.router import ManagerScope, Session, _team
from app.auth.deps import CurrentUser
from app.core.config import Settings, get_settings
from app.models.attendance import (
    AttendanceFace,
    AttendanceLogin,
    AttendancePerson,
    AttendanceSchedule,
    AttendanceSite,
)
from app.models.user import User
from app.teams import service as teams_service

router = APIRouter(prefix="/attendance/people", tags=["attendance"])
Config = Annotated[Settings, Depends(get_settings)]

#: Local mobile numbers as people type them, by their country's prefix.
_LOCAL: dict[str, tuple[str, re.Pattern[str]]] = {
    "AE": ("+971", re.compile(r"^0?(5\d{8})$")),
    "IN": ("+91", re.compile(r"^0?([6-9]\d{9})$")),
}


def whatsapp_number(raw: str | None, office: str = "AE") -> str | None:
    """A WhatsApp number in E.164 ("+971501234567"), from how people type it:
    spaces, dashes, brackets, "00" for "+", or a local mobile (050 123 4567)
    in the team's own country. None for blank. ``ValueError`` otherwise."""
    text = re.sub(r"[\s\-().]", "", raw or "")
    if not text:
        return None
    if text.startswith("00"):
        text = "+" + text[2:]
    if not text.startswith("+"):
        prefix, local = _LOCAL.get(office, _LOCAL["AE"])
        found = local.match(text)
        if found is None:
            raise ValueError("include the country code, e.g. +971 50 123 4567")
        text = prefix + found.group(1)
    if not re.fullmatch(r"\+[1-9]\d{7,14}", text):
        raise ValueError("that isn't a phone number: use +, the country code and the number")
    return text


class PersonOut(BaseModel):
    id: uuid.UUID
    #: ``person``: no account, added here. ``user``: an account holder's number.
    kind: Literal["person", "user"]
    user_id: uuid.UUID | None
    team_id: uuid.UUID | None
    name: str
    whatsapp: str | None
    is_active: bool
    #: Their personal check-in link, to copy and send by hand if needed.
    link_url: str
    #: When a phone first used the link; later phones are flagged.
    first_phone_at: str | None
    schedules: int


def _out(p: AttendancePerson, settings: Settings, schedules: int = 0) -> PersonOut:
    return PersonOut(
        id=p.id, kind="user" if p.user_id else "person", user_id=p.user_id, team_id=p.team_id,
        name=p.display_name, whatsapp=p.whatsapp, is_active=p.is_active,
        link_url=links.url_for(p, settings),
        first_phone_at=p.link_device_at.isoformat() if p.link_device_at else None,
        schedules=schedules,
    )


class PersonIn(BaseModel):
    team_id: uuid.UUID
    name: str = Field(min_length=2, max_length=200)
    whatsapp: str | None = Field(default=None, max_length=40)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return re.sub(r"\s+", " ", value).strip()


class PersonPatch(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=200)
    whatsapp: str | None = Field(default=None, max_length=40)
    is_active: bool | None = None


class NumberIn(BaseModel):
    whatsapp: str | None = Field(default=None, max_length=40)


async def _office(session: AsyncSession, team_id: uuid.UUID) -> str:
    """The team's country, from the workplaces its people are scheduled at."""
    office = await session.scalar(
        select(AttendanceSchedule.site_id).where(AttendanceSchedule.team_id == team_id).limit(1)
    )
    if office is None:
        return "AE"
    site = await session.get(AttendanceSite, office)
    return site.office if site else "AE"


def _number(raw: str | None, office: str) -> str | None:
    try:
        return whatsapp_number(raw, office)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"WhatsApp number: {exc}.") from exc


async def _counts(session: AsyncSession, team_id: uuid.UUID) -> dict[uuid.UUID, int]:
    rows = await session.execute(
        select(func.coalesce(AttendanceSchedule.person_id, AttendanceSchedule.user_id),
               func.count())
        .where(AttendanceSchedule.team_id == team_id)
        .group_by(func.coalesce(AttendanceSchedule.person_id, AttendanceSchedule.user_id))
    )
    return dict(rows.all())  # type: ignore[arg-type]


@router.get("", response_model=list[PersonOut], summary="People without an account, and numbers")
async def list_people(team_id: Annotated[uuid.UUID, Query()], scope: ManagerScope,
                      session: Session, settings: Config) -> list[PersonOut]:
    """This team's people without an account, and the WhatsApp rows of its
    members who have one."""
    team = await _team(session, scope, team_id)
    members = {u.id for u, _ in await teams_service.list_members(session, team.id)}
    rows = (await session.scalars(
        select(AttendancePerson).where(
            (AttendancePerson.team_id == team.id) | AttendancePerson.user_id.in_(members)
        )
    )).unique().all()
    counts = await _counts(session, team.id)
    out = [_out(p, settings, counts.get(p.user_id or p.id, 0)) for p in rows]
    out.sort(key=lambda p: (p.kind, not p.is_active, p.name.casefold()))
    return out


@router.post("", response_model=PersonOut, status_code=status.HTTP_201_CREATED,
             summary="Add someone without a Microsoft account")
async def add_person(payload: PersonIn, user: CurrentUser, scope: ManagerScope,
                     session: Session, settings: Config) -> PersonOut:
    team = await _team(session, scope, payload.team_id)
    person = AttendancePerson(
        team_id=team.id, name=payload.name,
        whatsapp=_number(payload.whatsapp, await _office(session, team.id)),
        created_by_id=user.id, updated_by_id=user.id,
    )
    person.user = None
    session.add(person)
    await session.flush()
    return _out(person, settings)


async def _manageable(session: AsyncSession, scope, person_id: uuid.UUID) -> AttendancePerson:
    person = await session.get(AttendancePerson, person_id)
    if person is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such person.")
    if person.team_id is not None:
        await _team(session, scope, person.team_id)
    elif not scope.every_team:
        # An account holder's row: their manager reaches it through a team
        # they are in, which the member route checks; here only admins.
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "Change this from the person's drawer on their team page.")
    return person


@router.patch("/{person_id}", response_model=PersonOut, summary="Change someone's name or number")
async def update_person(person_id: uuid.UUID, payload: PersonPatch, user: CurrentUser,
                        scope: ManagerScope, session: Session, settings: Config) -> PersonOut:
    person = await _manageable(session, scope, person_id)
    fields = payload.model_fields_set
    if "name" in fields and payload.name and person.user_id is None:
        person.name = re.sub(r"\s+", " ", payload.name).strip()
    if "whatsapp" in fields:
        office = await _office(session, person.team_id) if person.team_id else "AE"
        person.whatsapp = _number(payload.whatsapp, office)
    if "is_active" in fields and payload.is_active is not None:
        person.is_active = payload.is_active
        if not person.is_active:  # nor are their face and ID for the phone app kept
            for kept in (AttendanceFace, AttendanceLogin):
                await session.execute(delete(kept).where(kept.person_id == person.id))
    person.updated_by_id = user.id
    await session.flush()
    return _out(person, settings)


@router.put("/members/{member_id}", response_model=PersonOut,
            summary="An account holder's WhatsApp number, from their drawer")
async def set_member_number(member_id: uuid.UUID, payload: NumberIn,
                            team_id: Annotated[uuid.UUID, Query()], user: CurrentUser,
                            scope: ManagerScope, session: Session,
                            settings: Config) -> PersonOut:
    team = await _team(session, scope, team_id)
    if not await service.is_member(session, team.id, member_id):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"Pick someone in {team.name}.")
    number = _number(payload.whatsapp, await _office(session, team.id))
    person = await session.scalar(
        select(AttendancePerson).where(AttendancePerson.user_id == member_id))
    if person is None:
        member = await session.get(User, member_id)
        person = AttendancePerson(user_id=member_id, created_by_id=user.id)
        person.user = member
        session.add(person)
    person.whatsapp = number
    person.updated_by_id = user.id
    await session.flush()
    return _out(person, settings)


@router.post("/{person_id}/reset-link", response_model=PersonOut,
             summary="Replace someone's personal link (the old one stops working)")
async def reset_link(person_id: uuid.UUID, team_id: Annotated[uuid.UUID, Query()],
                     user: CurrentUser, scope: ManagerScope, session: Session,
                     settings: Config) -> PersonOut:
    team = await _team(session, scope, team_id)
    person = await session.get(AttendancePerson, person_id)
    if person is None or (person.team_id != team.id and not (
            person.user_id and await service.is_member(session, team.id, person.user_id))):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such person on this team.")
    person.link_version += 1
    person.link_device, person.link_device_at = None, None
    person.updated_by_id = user.id
    await session.flush()
    return _out(person, settings)
