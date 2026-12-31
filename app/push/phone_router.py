"""The phone's side: put me on the list, take me off, and "I was opened".

Twice the same three calls, for the two ways in: signed in to all of Hamdaz
(``/app/push``), and with an employee ID (``/attendance/p/{token}/my/push``).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance import links
from app.auth import phone
from app.auth.deps import CurrentUser
from app.core.config import Settings, get_settings
from app.core.db import get_session
from app.models.push import PushChannel, PushPhone, PushSend
from app.push import carry

router = APIRouter(tags=["phone app"])
Session = Annotated[AsyncSession, Depends(get_session)]
Config = Annotated[Settings, Depends(get_settings)]
BY_ID = links.LINK_PATH + "/{token}/my/push"


class PushMine(BaseModel):
    #: This phone is on the list.
    on: bool
    #: What a browser ties its push address to.
    key: str


class PushIn(BaseModel):
    channel: Literal["expo", "web"]
    address: str = Field(min_length=10, max_length=1000)
    #: A browser's: ``p256dh`` and ``auth``.
    keys: dict[str, str] = Field(default_factory=dict, max_length=4)
    name: str | None = Field(default=None, max_length=60)


def _device(request: Request) -> str:
    device = phone.device_of(request)
    if not device:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The app didn't say which phone it is.")
    return device


async def _mine(session: AsyncSession, settings: Settings, request: Request, *,
                user_id: uuid.UUID | None, person_id: uuid.UUID | None) -> PushMine:
    row = await session.scalar(select(PushPhone).where(PushPhone.device == _device(request),
                                                       PushPhone.gone_at.is_(None)))
    on = row is not None and row.person_id == person_id and (
        person_id is not None or row.user_id == user_id)
    return PushMine(on=on, key=carry.web_key(settings.session_secret))


async def _put(session: AsyncSession, request: Request, payload: PushIn, **whose: Any) -> Response:
    device = _device(request)
    good = (bool(carry.EXPO_TOKEN.match(payload.address)) if payload.channel == "expo"
            else carry.web_address_ok(payload.address, payload.keys))
    if not good:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            "This phone's notifications can't be reached from here.")
    # One phone, one row, whoever is signed in on it now.
    await session.execute(delete(PushPhone).where(PushPhone.address == payload.address,
                                                  PushPhone.device != device))
    values = {"channel": PushChannel(payload.channel).value, "address": payload.address,
              "keys": {k: payload.keys[k] for k in ("p256dh", "auth") if k in payload.keys},
              "name": payload.name, "gone_at": None, "updated_at": datetime.now(UTC), **whose}
    await session.execute(insert(PushPhone).values(device=device, **values)
                          .on_conflict_do_update(index_elements=["device"], set_=values))
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _drop(session: AsyncSession, request: Request, whose) -> Response:
    await session.execute(delete(PushPhone).where(PushPhone.device == _device(request), whose))
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/app/push", response_model=PushMine, summary="The phone app: notifications here?")
async def mine(user: CurrentUser, request: Request, session: Session, settings: Config
               ) -> PushMine:
    return await _mine(session, settings, request, user_id=user.id, person_id=None)


@router.post("/app/push", status_code=status.HTTP_204_NO_CONTENT,
             summary="The phone app: send this phone notifications")
async def put(payload: PushIn, user: CurrentUser, request: Request, session: Session) -> Response:
    return await _put(session, request, payload, user_id=user.id, person_id=None,
                      link_version=None)


@router.delete("/app/push", status_code=status.HTTP_204_NO_CONTENT,
               summary="The phone app: no more notifications on this phone")
async def drop(user: CurrentUser, request: Request, session: Session) -> Response:
    return await _drop(session, request, PushPhone.user_id == user.id)


@router.get(BY_ID, response_model=PushMine, include_in_schema=False)
async def mine_by_id(token: str, request: Request, session: Session, settings: Config
                     ) -> PushMine:
    person = await links.live_person(session, token, settings)
    return await _mine(session, settings, request, user_id=person.user_id, person_id=person.id)


@router.post(BY_ID, status_code=status.HTTP_204_NO_CONTENT, include_in_schema=False)
async def put_by_id(token: str, payload: PushIn, request: Request, session: Session,
                    settings: Config) -> Response:
    person = await links.live_person(session, token, settings)
    return await _put(session, request, payload, user_id=person.user_id, person_id=person.id,
                      link_version=person.link_version)


@router.delete(BY_ID, status_code=status.HTTP_204_NO_CONTENT, include_in_schema=False)
async def drop_by_id(token: str, request: Request, session: Session, settings: Config
                     ) -> Response:
    person = await links.live_person(session, token, settings)
    return await _drop(session, request, PushPhone.person_id == person.id)


class OpenedIn(BaseModel):
    id: uuid.UUID


@router.post("/attendance/app/push/opened", status_code=status.HTTP_204_NO_CONTENT,
             include_in_schema=False)
async def opened(payload: OpenedIn, session: Session) -> Response:
    """No sign-in: the id went to that one phone and can't be guessed, and all
    it does is mark that notification opened."""
    await session.execute(update(PushSend).where(PushSend.id == payload.id,
                                                 PushSend.opened_at.is_(None))
                          .values(opened_at=datetime.now(UTC)))
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
