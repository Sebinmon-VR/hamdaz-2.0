"""Greeting cards, for super admins: the one in Teams and when it goes, and the
ones by email (paused, ``service.MAIL_ON``)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_session
from app.core.mail import MailError
from app.directory.graph import GraphError
from app.greetings import card, festive, service, team_card
from app.mailwatch import teams
from app.mailwatch.router import SuperAdmin
from app.models.itsupport import ITSupportActivity

router = APIRouter(prefix="/greetings", tags=["greetings"])

Session = Annotated[AsyncSession, Depends(get_session)]
Look = Literal["green", "cream"]


class PersonOut(BaseModel):
    email: str
    name: str
    call: str
    teams: list[str]
    manager: bool
    ticked: bool
    #: Already got this year's card: they can't get another.
    sent: bool


class ScheduledOut(BaseModel):
    id: uuid.UUID
    state: str
    look: str
    subject: str
    send_at: datetime
    by: str
    made_at: datetime
    people: list[dict[str, Any]]


class DecorationOut(BaseModel):
    """The Christmas look of the Teams alert cards."""

    on: bool
    #: The first and last day it shows, UAE time; off by itself outside them.
    starts: date
    until: date
    active: bool


class DecorationIn(BaseModel):
    on: bool
    starts: date
    until: date


class ChatOut(BaseModel):
    id: str
    name: str


class TeamPlanOut(BaseModel):
    id: uuid.UUID
    state: str
    #: "chat", "channel" or "person", and what it is called.
    kind: str
    target: str
    send_at: datetime
    by: str
    error: str | None = None


class TeamCardOut(BaseModel):
    """The picture in Teams: who it greets, where it can go, what is scheduled."""

    look: str
    name: str
    first_day: date
    #: The group chat the other cards go to; None: no Teams account connected.
    chat: ChatOut | None
    #: What is scheduled, then what has gone; a cancelled one is left out.
    plans: list[TeamPlanOut]


class TeamCardIn(BaseModel):
    kind: Literal["chat", "channel", "person"]
    #: The group chat's or channel's id, or the person's directory id.
    id: str = Field(min_length=1, max_length=200)
    #: The channel's team.
    team_id: str | None = Field(default=None, max_length=200)
    send_at: AwareDatetime


class GreetingsOut(BaseModel):
    #: The cards by email: off, the page shows only the Teams card.
    mail_on: bool
    team_card: TeamCardOut
    title: str
    subject: str
    from_email: str
    #: Whether this server sends at the set time (the live one does).
    sends_here: bool
    people: list[PersonOut]
    schedules: list[ScheduledOut]
    decoration: DecorationOut


class ToIn(BaseModel):
    email: str = Field(max_length=320)
    name: str = Field(default="", max_length=60)


class ScheduleIn(BaseModel):
    look: Look
    subject: str = Field(min_length=1, max_length=150)
    send_at: AwareDatetime
    people: list[ToIn] = Field(min_length=1, max_length=200)


class TestIn(BaseModel):
    look: Look
    subject: str = Field(min_length=1, max_length=150)


def _out(row: ITSupportActivity) -> ScheduledOut:
    d = row.detail
    return ScheduledOut(id=row.id, state=d["state"], look=d["look"], subject=d["subject"],
                        send_at=d["send_at"], by=d["by"], made_at=row.at, people=d["people"])


def _plan(row: ITSupportActivity) -> TeamPlanOut:
    d = row.detail
    return TeamPlanOut(id=row.id, state=d["state"], kind=d["target"]["kind"],
                       target=d["target"]["name"],
                       send_at=d["send_at"], by=d["by"], error=d.get("error"))


async def _team_card(session: AsyncSession) -> TeamCardOut:
    row = await teams.get_connection(session)
    plans = [p for p in await team_card.schedules(session)
             if p.detail["state"] != team_card.CANCELLED]
    plans.sort(key=lambda p: p.detail["state"] not in team_card.OPEN)
    return TeamCardOut(
        look=team_card.LOOK, name=team_card.TEAM, first_day=service.FIRST_DAY,
        chat=ChatOut(id=row.chat_id, name=row.chat_name or "Group chat")
        if row.chat_id and teams.is_connected(row) else None,
        plans=[_plan(p) for p in plans],
    )


def _mail_paused() -> None:
    if not service.MAIL_ON:
        raise HTTPException(status.HTTP_409_CONFLICT, "The cards by email are paused.")


@router.get("", response_model=GreetingsOut, summary="Who can get a card, and what is scheduled")
async def read(_: SuperAdmin, session: Session) -> GreetingsOut:
    settings = get_settings()
    return GreetingsOut(
        mail_on=service.MAIL_ON, team_card=await _team_card(session),
        title=card.TITLE, subject=f"{card.TITLE}, {{name}}", from_email=settings.it_support_email,
        sends_here=settings.mailwatch_worker_on,
        people=[PersonOut(**p) for p in await service.people(session)] if service.MAIL_ON else [],
        schedules=[_out(r) for r in await service.schedules(session)],
        decoration=DecorationOut(**await festive.read(session)),
    )


async def _target(body: TeamCardIn, session: AsyncSession, request: Request) -> team_card.Target:
    """The chosen place, checked now: a wrong one must not be found out at the
    hour the card should go."""
    row, poster = await teams.get_connection(session), request.app.state.teams_poster
    if not teams.is_connected(row):
        raise team_card.TeamCardError("Connect a Teams account first, on the Mail watch page.")
    if body.kind == team_card.PERSON:
        person = await request.app.state.graph.get_user(body.id)
        return team_card.Target(body.kind, person.object_id, person.display_name)
    if body.kind == team_card.CHANNEL:
        reader = request.app.state.mail_reader
        team = next((t for t in await teams.list_teams(reader) if t["id"] == body.team_id), None)
        if team is None:
            raise team_card.TeamCardError("Choose the channel's team.")
        channel = next((c for c in await teams.list_channels(reader, team["id"])
                        if c["id"] == body.id), None)
        if channel is None:
            raise team_card.TeamCardError(f"No such channel in {team['name']}.")
        if poster.can_read(row) and await poster.in_team(row, team["id"]) is False:
            raise team_card.TeamCardError(
                f"IT Support is not a member of {team['name']}, so Teams won't let it post "
                "there. Add it to the team first.")
        return team_card.Target(body.kind, channel["id"], f"{team['name']} → {channel['name']}",
                                team["id"])
    if body.id == row.chat_id:
        return team_card.Target(body.kind, body.id, row.chat_name or "Group chat")
    if not poster.can_read(row):
        raise team_card.TeamCardError("The Teams account is connected on the live server only.")
    chat = next((c for c in await poster.chats(row) if c["id"] == body.id), None)
    if chat is None:
        raise team_card.TeamCardError("IT Support is not in that group chat.")
    return team_card.Target(body.kind, chat["id"], chat["name"])


@router.post("/team-card", response_model=TeamPlanOut, summary="Post the Teams card at a set time")
async def schedule_team_card(
    body: TeamCardIn, admin: SuperAdmin, session: Session, request: Request
) -> TeamPlanOut:
    try:
        planned = await team_card.schedule(
            session, by=admin, target=await _target(body, session, request), at=body.send_at,
            first_day=service.FIRST_DAY,
        )
    except (teams.TeamsError, GraphError, httpx.HTTPError) as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                            str(exc) or "Microsoft didn't answer.") from exc
    except team_card.TeamCardError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    await session.commit()
    return _plan(planned)


@router.post("/team-card/test", summary="The Teams card now, to whoever asks and nobody else")
async def test_team_card(admin: SuperAdmin, session: Session, request: Request) -> dict[str, str]:
    """In their own chat with IT Support. The scheduled one still goes."""
    poster = request.app.state.teams_poster
    row = await teams.get_connection(session)
    if not poster.can_read(row):
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "The Teams account is connected on the live server, not on this one.")
    try:
        me = team_card.Target(team_card.PERSON, admin.entra_object_id, admin.display_name)
        where = await team_card.place(poster, row, me)
        await poster.post_message(row, where, await asyncio.to_thread(team_card.message))
    except (teams.TeamsError, httpx.HTTPError) as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                            str(exc) or "Teams didn't answer.") from exc
    await session.commit()
    return {"sent_to": admin.display_name or admin.email}


@router.post("/team-card/{plan_id}/cancel", response_model=TeamPlanOut, summary="Don't post it")
async def cancel_team_card(plan_id: uuid.UUID, _: SuperAdmin, session: Session) -> TeamPlanOut:
    row = await session.get(ITSupportActivity, plan_id, with_for_update=True)
    if row is None or row.kind != team_card.KIND:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That schedule isn't there.")
    if row.detail["state"] != team_card.SCHEDULED:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "It is already being posted, or finished.")
    row.detail = {**row.detail, "state": team_card.CANCELLED}
    await session.commit()
    return _plan(row)


@router.put("/decoration", response_model=DecorationOut, summary="Decorated alert cards on or off")
async def decoration(body: DecorationIn, admin: SuperAdmin, session: Session) -> DecorationOut:
    if body.until < body.starts:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The last day is before the first.")
    state = await festive.change(session, by=admin.email.lower(), on=body.on,
                                 starts=body.starts, until=body.until)
    await session.commit()
    return DecorationOut(**state)


@router.get("/card", summary="The card with a name on it, as a picture")
async def preview(_: SuperAdmin, look: Look = "green",
                  name: Annotated[str, Query(max_length=60)] = "") -> Response:
    return Response(card.draw(look, name or "Name"), media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=300"})


@router.post("/schedule", response_model=ScheduledOut, summary="Send the cards at a set time")
async def schedule(body: ScheduleIn, admin: SuperAdmin, session: Session) -> ScheduledOut:
    _mail_paused()
    try:
        row = await service.schedule(
            session, by=admin, look=body.look, subject=body.subject.strip(), at=body.send_at,
            to=[(p.email, p.name) for p in body.people],
        )
    except service.GreetingError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    await session.commit()
    return _out(row)


@router.post("/{schedule_id}/cancel", response_model=ScheduledOut, summary="Don't send them")
async def cancel(schedule_id: uuid.UUID, _: SuperAdmin, session: Session) -> ScheduledOut:
    row = await session.get(ITSupportActivity, schedule_id, with_for_update=True)
    if row is None or row.kind != service.KIND:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That schedule isn't there.")
    if row.detail["state"] not in service.OPEN:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "It has already finished.")
    row.detail = {**row.detail, "state": service.CANCELLED}
    await session.commit()
    return _out(row)


@router.post("/test", summary="One card now, to whoever asks and nobody else")
async def test(body: TestIn, admin: SuperAdmin, request: Request) -> dict[str, str]:
    """Not counted as their card: the real one still comes."""
    _mail_paused()
    name = service.first_name(admin.display_name or "", admin.email)
    try:
        await service.send_card(
            request.app.state.greeting_mailer, get_settings(), email=admin.email, name=name,
            look=body.look, subject="[Test] " + body.subject.strip(),
        )
    except MailError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    return {"sent_to": admin.email}
