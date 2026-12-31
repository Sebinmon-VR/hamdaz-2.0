"""The ERP's "Phone notifications" page.

Writing one is HR's and the super admins' (whoever may post on the holiday
calendar, which reaches the same people). Which of the ERP's own alerts also go
to phones is a super admin's switch.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.hr import calendar_audience
from app.hr.access import HRUser
from app.hr.staff import office_today
from app.models.attendance import AttendancePerson
from app.models.hr_calendar import Office
from app.models.push import PushMessage, PushRule, PushSend, PushState, SendState
from app.models.user import User
from app.push import audience, carry, kinds, messages
from app.push.audience import Audience
from app.push.messages import PushError
from app.push.worker import PushWorker
from app.roles.catalogue import SUPER_ADMIN
from app.roles.deps import CurrentRoles

router = APIRouter(prefix="/phone-messages", tags=["phone notifications"])
Session = Annotated[AsyncSession, Depends(get_session)]
#: How many of the latest the page lists.
SHOWN = 60


def get_worker(request: Request) -> PushWorker:
    return request.app.state.push_worker


Worker = Annotated[PushWorker, Depends(get_worker)]


class ToIn(BaseModel):
    office: Office = Office.ALL
    team_ids: list[uuid.UUID] = Field(default_factory=list, max_length=100)
    user_ids: list[uuid.UUID] = Field(default_factory=list, max_length=500)
    #: People with only an employee ID.
    person_ids: list[uuid.UUID] = Field(default_factory=list, max_length=500)

    def to(self) -> Audience:
        return Audience(office=self.office.value, team_ids=self.team_ids, user_ids=self.user_ids,
                        person_ids=self.person_ids)


class MessageIn(ToIn):
    title: str = Field(min_length=1, max_length=80)
    body: str = Field(min_length=1, max_length=400)
    link: str | None = Field(default=None, max_length=300)
    #: Left out: now.
    send_at: datetime | None = None


class MessageOut(BaseModel):
    id: uuid.UUID
    title: str
    body: str
    link: str | None
    for_label: str
    state: PushState
    send_at: datetime
    sent_at: datetime | None
    trouble: str | None
    #: Made from the holiday calendar.
    holiday: bool
    by: str | None
    #: People: it was for, it reached, who opened it, who have no phone for it,
    #: and those it failed for.
    people: int = 0
    reached: int = 0
    opened: int = 0
    no_phone: int = 0
    failed: int = 0


class RuleOut(BaseModel):
    key: str
    group: str
    label: str
    who: str
    is_on: bool
    office: Office
    team_ids: list[str]
    user_ids: list[str]
    for_label: str


class PersonOut(BaseModel):
    key: uuid.UUID
    name: str
    #: Null for somebody with an employee ID and no account.
    email: str | None
    #: Phones that take notifications now; empty: none.
    phones: list[str]


class PageOut(BaseModel):
    messages: list[MessageOut]
    rules: list[RuleOut]
    people: list[PersonOut]
    may_switch: bool
    #: False: this server only keeps them, the live one sends.
    sends_here: bool
    only_to: list[str]


def _state(states: set[str]) -> str:
    """One person's outcome, over all their phones: the best of them."""
    for best in (SendState.DELIVERED, SendState.SENT, SendState.SENDING, SendState.FAILED):
        if best.value in states:
            return best.value
    return SendState.NO_PHONE.value


async def _out(session: AsyncSession, rows: list[PushMessage]) -> list[MessageOut]:
    sends: dict[uuid.UUID, dict[uuid.UUID, tuple[set[str], bool]]] = {}
    if rows:
        for message_id, user_id, person_id, state, opened in (await session.execute(
            select(PushSend.message_id, PushSend.user_id, PushSend.person_id, PushSend.state,
                   PushSend.opened_at.is_not(None))
            .where(PushSend.message_id.in_([r.id for r in rows])))).all():
            theirs = sends.setdefault(message_id, {})
            states, seen = theirs.get(user_id or person_id, (set(), False))
            theirs[user_id or person_id] = (states | {state}, seen or opened)
    out = []
    for r in rows:
        ends = [(_state(states), seen) for states, seen in sends.get(r.id, {}).values()]
        count = {s: sum(e == s for e, _ in ends) for s in SendState}
        out.append(MessageOut(
            id=r.id, title=r.title, body=r.body, link=r.link,
            for_label=await audience.label(session, Audience.of(r)), state=PushState(r.state),
            send_at=r.send_at, sent_at=r.sent_at, trouble=r.trouble,
            holiday=(r.source or "").startswith("holiday:"),
            by=r.created_by.display_name if r.created_by else None, people=len(ends),
            reached=count[SendState.DELIVERED] + count[SendState.SENT],
            opened=sum(seen for _, seen in ends), no_phone=count[SendState.NO_PHONE],
            failed=count[SendState.FAILED] + count[SendState.SENDING]))
    return out


async def _rules(session: AsyncSession) -> list[RuleOut]:
    kept = {r.key: r for r in (await session.scalars(select(PushRule))).all()}
    out = []
    for kind in kinds.KINDS:
        row = kept.get(kind.key)
        to = Audience.of(row) if row else Audience(office=Office.ALL.value)
        out.append(RuleOut(
            key=kind.key, group=kind.group, label=kind.label, who=kind.who,
            is_on=bool(row and row.is_on), office=Office(to.office),
            team_ids=[str(i) for i in to.team_ids], user_ids=[str(i) for i in to.user_ids],
            for_label=await audience.label(session, to)))
    return out


async def _people(session: AsyncSession, to: Audience) -> list[PersonOut]:
    phones = await audience.phones(session)
    return [PersonOut(key=p.key, name=p.name, email=p.email,
                      phones=[x.name or "Phone" for x in phones.get(p.key, [])])
            for p in await audience.people(session, to, office_today())]


@router.get("", response_model=PageOut, summary="What went to phones, and the switches")
async def page(_: HRUser, roles: CurrentRoles, session: Session, worker: Worker) -> PageOut:
    rows = list((await session.scalars(
        select(PushMessage).order_by(PushMessage.send_at.desc()).limit(SHOWN))).unique().all())
    return PageOut(messages=await _out(session, rows), rules=await _rules(session),
                   people=await _people(session, Audience(office=Office.ALL.value)),
                   may_switch=SUPER_ADMIN in roles, sends_here=worker.sends_here,
                   only_to=sorted(worker.sender.only))


class TeamOut(BaseModel):
    id: uuid.UUID
    name: str
    members: int


@router.get("/teams", response_model=list[TeamOut], summary="The active teams one can be for")
async def teams(_: HRUser, session: Session) -> list[TeamOut]:
    extra: dict[uuid.UUID, int] = {}
    for person in await audience.id_only_people(session):
        extra[person.team_id] = extra.get(person.team_id, 0) + 1
    return [TeamOut(id=t.id, name=t.name, members=t.members + extra.get(t.id, 0))
            for t in await calendar_audience.active_teams(session, office_today())]


@router.post("/reach", response_model=list[PersonOut], summary="Who it would reach, by name")
async def reach(payload: ToIn, _: HRUser, session: Session) -> list[PersonOut]:
    return await _people(session, payload.to())


@router.post("", response_model=MessageOut, status_code=status.HTTP_201_CREATED,
             summary="Send a notification to people's phones, now or at a time")
async def write(payload: MessageIn, user: HRUser, session: Session, worker: Worker) -> MessageOut:
    if payload.send_at is not None and payload.send_at.tzinfo is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The time needs its zone.")
    try:
        row = await messages.write(session, by=user, title=payload.title, body=payload.body,
                                   link=payload.link or None, to=payload.to(),
                                   send_at=payload.send_at)
    except PushError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    await session.commit()
    worker.kick()
    return (await _out(session, [row]))[0]


@router.post("/{message_id}/cancel", status_code=status.HTTP_204_NO_CONTENT,
             summary="Take back one that hasn't gone yet")
async def cancel(message_id: uuid.UUID, _: HRUser, session: Session) -> Response:
    if not await messages.cancel(session, message_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "It has gone already.")
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class WentTo(BaseModel):
    name: str
    state: SendState
    error: str | None
    opened_at: datetime | None


@router.get("/{message_id}/people", response_model=list[WentTo], summary="Who got it")
async def went_to(message_id: uuid.UUID, _: HRUser, session: Session) -> list[WentTo]:
    found: dict[uuid.UUID, WentTo] = {}
    for send, user_name, id_name in (await session.execute(
        select(PushSend, User.display_name, AttendancePerson.name)
        .outerjoin(User, User.id == PushSend.user_id)
        .outerjoin(AttendancePerson, AttendancePerson.id == PushSend.person_id)
        .where(PushSend.message_id == message_id))).all():
        key = send.user_id or send.person_id
        was = found.get(key)
        best = _state({send.state, *({was.state.value} if was else ())})
        found[key] = WentTo(
            name=user_name or id_name or "", state=SendState(best),
            error=send.error if best == send.state else was.error if was else None,
            opened_at=min(filter(None, (send.opened_at, was.opened_at if was else None)),
                          default=None))
    return sorted(found.values(), key=lambda w: w.name.lower())


class TestOut(BaseModel):
    phones: int


@router.post("/test", response_model=TestOut, summary="One to my own phone")
async def test(user: HRUser, session: Session, worker: Worker) -> TestOut:
    try:
        return TestOut(phones=await worker.sender.test(session, user))
    except (PushError, carry.NotYetError) as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc


class RuleIn(BaseModel):
    is_on: bool
    office: Office = Office.ALL
    team_ids: list[uuid.UUID] = Field(default_factory=list, max_length=100)
    user_ids: list[uuid.UUID] = Field(default_factory=list, max_length=500)


@router.put("/rules/{key}", response_model=RuleOut, summary="Send one sort of alert to phones")
async def switch(key: str, payload: RuleIn, user: HRUser, roles: CurrentRoles,
                 session: Session) -> RuleOut:
    if SUPER_ADMIN not in roles:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a super admin changes this.")
    if key not in kinds.BY_KEY:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such alert.")
    row = await session.get(PushRule, key)
    if row is None:
        row = PushRule(key=key, is_on=False)
        session.add(row)
    selected = payload.office == Office.SELECTED
    row.office = payload.office.value
    row.team_ids = [str(i) for i in await calendar_audience.usable_team_ids(
        session, payload.team_ids)] if selected else []
    row.user_ids = [str(i) for i in await calendar_audience.usable_user_ids(
        session, payload.user_ids, office_today())] if selected else []
    if payload.is_on and selected and not (row.team_ids or row.user_ids):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Pick at least one team or person.")
    if payload.is_on and not row.is_on:
        row.since = datetime.now(UTC)  # nothing raised before this moment goes
    row.is_on, row.updated_by_id = payload.is_on, user.id
    await session.commit()
    return next(r for r in await _rules(session) if r.key == key)
