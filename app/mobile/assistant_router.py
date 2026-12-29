"""The phone app's assistant: read the conversation, send, say yes or no, clear.

Each route is the signed-in person's own conversation and nobody else's.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

import httpx
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.deps import CurrentUser
from app.core.config import Settings, get_settings
from app.core.db import get_session, get_session_factory
from app.mobile import voice
from app.mobile.assistant import BusyError, PhoneAssistant, TooLateError
from app.models.app_assistant import AppAssistantMessage

logger = logging.getLogger("hamdaz.mobile")

router = APIRouter(prefix="/assistant", tags=["phone app"])
Session = Annotated[AsyncSession, Depends(get_session)]


def get_assistant(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> PhoneAssistant:
    state = request.app.state
    if getattr(state, "phone_assistant", None) is None:
        state.phone_assistant = PhoneAssistant(request.app, settings, factory,
                                               getattr(state, "http", None))
    return state.phone_assistant


async def switched_on(assistant: Annotated[PhoneAssistant, Depends(get_assistant)]
                      ) -> PhoneAssistant:
    if not await assistant.on():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The assistant is switched off just now.")
    return assistant


Assistant = Annotated[PhoneAssistant, Depends(switched_on)]


class RowOut(BaseModel):
    id: str
    title: str
    who: str
    away: bool
    when: str
    state: str
    section: str
    done: bool


class MessageOut(BaseModel):
    id: uuid.UUID
    n: int
    mine: bool
    text: str
    state: Literal["working", "done", "failed"]
    #: What it is doing now, while working.
    doing: str | None
    at: datetime
    rows: list[RowOut]
    #: The changes it asks about, in words; made only on a yes.
    asks: list[str]
    #: Their answer: yes, no, or old when it can't be answered any more.
    answer: str | None
    client_id: str | None


class TalkOut(BaseModel):
    messages: list[MessageOut]


def _out(m: AppAssistantMessage) -> MessageOut:
    plan: list[dict[str, Any]] = m.plan or []
    return MessageOut(
        id=m.id, n=m.n, mine=m.author == "person", text=m.text, state=m.state, doing=m.doing,
        at=m.created_at, rows=[RowOut(**r) for r in m.rows or []],
        asks=[str(s.get("what") or "") for s in plan], answer=m.answer, client_id=m.client_id)


async def _talk(assistant: PhoneAssistant, session: AsyncSession, user_id: uuid.UUID,
                after: int = 0) -> TalkOut:
    return TalkOut(messages=[_out(m) for m in
                             await assistant.messages(session, user_id, after=after)])


@router.get("", response_model=TalkOut, summary="The phone app: my conversation with the assistant")
async def read(user: CurrentUser, session: Session, assistant: Assistant,
               after: Annotated[int, Query(ge=0)] = 0) -> TalkOut:
    return await _talk(assistant, session, user.id, after)


class SendIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    #: Made up by the phone, so the same message sent twice is one.
    client_id: str | None = Field(default=None, max_length=40)
    after: int = Field(default=0, ge=0)


@router.post("", response_model=TalkOut, status_code=status.HTTP_202_ACCEPTED,
             summary="The phone app: ask the assistant")
async def send(payload: SendIn, user: CurrentUser, session: Session,
               assistant: Assistant) -> TalkOut:
    words = payload.text.strip()
    if not words:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Write something first.")
    user_id = user.id
    try:
        await assistant.send(session, user, words, payload.client_id)
    except BusyError:
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "It's still answering. Wait a moment.") from None
    return await _talk(assistant, session, user_id, payload.after)


class AnswerIn(BaseModel):
    yes: bool
    after: int = Field(default=0, ge=0)


@router.post("/{message_id}/answer", response_model=TalkOut, status_code=status.HTTP_202_ACCEPTED,
             summary="The phone app: yes or no to a change the assistant asked about")
async def answer(message_id: uuid.UUID, payload: AnswerIn, user: CurrentUser, session: Session,
                 assistant: Assistant) -> TalkOut:
    user_id = user.id
    try:
        await assistant.answer(session, user, message_id, payload.yes)
    except TooLateError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except BusyError:
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "It's still answering. Wait a moment.") from None
    return await _talk(assistant, session, user_id, payload.after)


@router.delete("", status_code=status.HTTP_204_NO_CONTENT,
               summary="The phone app: clear my conversation with the assistant")
async def clear(user: CurrentUser, session: Session, assistant: Assistant) -> Response:
    await assistant.clear(session, user.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── talked with (``mobile.voice``) ─────────────────────────────────────


async def with_voice(assistant: Assistant) -> PhoneAssistant:
    if not await assistant.talks():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Talking with it is switched off just now.")
    return assistant


Voice = Annotated[PhoneAssistant, Depends(with_voice)]
NOT_NOW = "The voice isn't working just now. You can type instead."


class HeardOut(TalkOut):
    #: What they said, in words; "" when nothing was made out.
    heard: str
    #: They said yes to a change: it is made on a tap only.
    tap: bool = False


@router.post("/voice", response_model=HeardOut, status_code=status.HTTP_202_ACCEPTED,
             summary="The phone app: say something to the assistant")
async def listen(
    user: CurrentUser, session: Session, assistant: Voice,
    sound: Annotated[UploadFile, File()],
    client_id: Annotated[str, Form(max_length=40)],
    after: Annotated[int, Form(ge=0)] = 0,
    #: The answer it was reading out while this was heard.
    over: Annotated[uuid.UUID | None, Form()] = None,
) -> HeardOut:
    """Heard, and sent as if it were typed. The sound isn't kept."""
    user_id = user.id
    raw = await sound.read(voice.MAX_BYTES + 1)
    if len(raw) > voice.MAX_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                            "That was too long. Say a little at a time.")
    try:
        heard = await assistant.hear(raw) if raw else ""
    except (RuntimeError, ValueError, httpx.HTTPError) as exc:
        logger.warning("phone assistant: couldn't hear: %s", exc)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, NOT_NOW) from None
    heard = heard[:2000]
    if heard and over is not None:
        own = await session.scalar(select(AppAssistantMessage.text).where(
            AppAssistantMessage.id == over, AppAssistantMessage.user_id == user_id))
        if own and voice.echo(heard, own):
            heard = ""
    if not heard:
        return HeardOut(messages=[], heard="")
    if await assistant.yes_to_tap(session, user_id, heard):
        return HeardOut(messages=[], heard=heard, tap=True)
    try:
        await assistant.send(session, user, heard, client_id, aloud=True)
    except BusyError:
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "It's still answering. Wait a moment.") from None
    talk = await _talk(assistant, session, user_id, after)
    return HeardOut(messages=talk.messages, heard=heard)


def _mp3(sound: bytes, keep: str) -> Response:
    return Response(sound, media_type="audio/mpeg", headers={"Cache-Control": keep})


@router.get("/{message_id}/voice", response_class=Response,
            summary="The phone app: a part of the assistant's answer, said")
async def say(message_id: uuid.UUID, user: CurrentUser, session: Session, assistant: Voice,
              part: Annotated[int, Query(ge=0, le=20)] = 0) -> Response:
    """Of their own conversation only. No content once all of it was said."""
    found = await session.scalar(select(AppAssistantMessage).where(
        AppAssistantMessage.id == message_id, AppAssistantMessage.user_id == user.id,
        AppAssistantMessage.author == "assistant", AppAssistantMessage.state != "working"))
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There's no such answer.")
    words = voice.parts(found.text, listed=bool(found.rows),
                        asks=bool(found.plan) and found.answer is None)
    if part >= len(words):
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    await session.rollback()  # the connection isn't held while the voice is made
    try:
        return _mp3(await assistant.say(words[part]), "no-store")
    except (RuntimeError, httpx.HTTPError) as exc:
        logger.warning("phone assistant: couldn't speak: %s", exc)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, NOT_NOW) from None


@router.get("/voice/lines/{name}", response_class=Response,
            summary="The phone app: a short line in the assistant's voice")
async def line(name: str, user: CurrentUser, assistant: Voice) -> Response:
    if name not in voice.LINES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There's no such line.")
    try:
        return _mp3(await assistant.line(name), "private, max-age=86400")
    except (RuntimeError, httpx.HTTPError) as exc:
        logger.warning("phone assistant: couldn't speak: %s", exc)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, NOT_NOW) from None
