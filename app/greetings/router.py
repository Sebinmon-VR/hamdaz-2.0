"""Greeting cards, for super admins: who gets one, how it looks, and when."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_session
from app.core.mail import MailError
from app.greetings import card, festive, service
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


class GreetingsOut(BaseModel):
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


@router.get("", response_model=GreetingsOut, summary="Who can get a card, and what is scheduled")
async def read(_: SuperAdmin, session: Session) -> GreetingsOut:
    settings = get_settings()
    return GreetingsOut(
        title=card.TITLE, subject=f"{card.TITLE}, {{name}}", from_email=settings.it_support_email,
        sends_here=settings.mailwatch_worker_on,
        people=[PersonOut(**p) for p in await service.people(session)],
        schedules=[_out(r) for r in await service.schedules(session)],
        decoration=DecorationOut(**await festive.read(session)),
    )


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
    name = service.first_name(admin.display_name or "", admin.email)
    try:
        await service.send_card(
            request.app.state.greeting_mailer, get_settings(), email=admin.email, name=name,
            look=body.look, subject="[Test] " + body.subject.strip(),
        )
    except MailError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    return {"sent_to": admin.email}
