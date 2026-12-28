"""The phone app's assistant: read the conversation, send, say yes or no, clear.

Each route is the signed-in person's own conversation and nobody else's.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.deps import CurrentUser
from app.core.config import Settings, get_settings
from app.core.db import get_session, get_session_factory
from app.mobile.assistant import BusyError, PhoneAssistant, TooLateError
from app.models.app_assistant import AppAssistantMessage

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
