"""The agent on every page: its switches, read by everyone, and its reply."""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import assist as guide
from app.auth.deps import CurrentUser
from app.core import llm
from app.core.config import get_settings
from app.core.db import get_session
from app.models.quoting import QuoteAgentSettings
from app.page_agent import chat

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/page-agent", tags=["page agent"])
Session = Annotated[AsyncSession, Depends(get_session)]


def get_text_model(request: Request):
    return getattr(request.app.state, "text_model", None)


Model = Annotated[Any, Depends(get_text_model)]


class SwitchOut(BaseModel):
    """The agent's two switches, as set at Admin > Agent. No row yet: on, AI off."""

    enabled: bool
    ai_enabled: bool


class ControlIn(BaseModel):
    id: str = Field(max_length=12)
    kind: str = Field(max_length=12)
    label: str = Field(max_length=120)
    href: str | None = Field(default=None, max_length=300)


class PageIn(BaseModel):
    path: str = Field(max_length=300)
    label: str = Field(max_length=120)


class TurnIn(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    text: str = Field(max_length=4000)


class PageChatIn(BaseModel):
    path: str = Field(max_length=300)
    title: str = Field(default="", max_length=200)
    page_text: str = Field(default="", max_length=9000)
    controls: list[ControlIn] = Field(default_factory=list, max_length=200)
    #: The pages the person's own menu offers: the only ones it may open.
    pages: list[PageIn] = Field(default_factory=list, max_length=150)
    messages: list[TurnIn] = Field(min_length=1, max_length=40)
    notes: list[str] = Field(default_factory=list, max_length=30)


class PageActionOut(BaseModel):
    kind: str
    id: str | None = None
    value: str | None = None
    path: str | None = None
    say: str | None = None


class PageChatOut(BaseModel):
    reply: str
    actions: list[PageActionOut] = Field(default_factory=list)
    who: str | None = None


class GuideIn(BaseModel):
    """One step of a walk-through: what the person wants to do, and the screen as it is now."""

    goal: str = Field(min_length=1, max_length=300)
    path: str = Field(max_length=300)
    page: str = Field(default="", max_length=200)
    elements: list[ControlIn] = Field(default_factory=list, max_length=200)
    pages: list[PageIn] = Field(default_factory=list, max_length=150)
    done: list[str] = Field(default_factory=list, max_length=40)


class GuideStepOut(BaseModel):
    #: click (ring one control, wait for the person's press), navigate, done.
    action: str
    say: str
    target: str | None = None
    path: str | None = None
    #: system (the app's own recipe), free (a free model), busy (no answer).
    how: str = "system"


async def _switched_on(session: AsyncSession) -> None:
    row = await session.get(QuoteAgentSettings, 1)
    if row is not None and not row.enabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "The agent is switched off.")
    if row is None or not row.ai_enabled:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "AI for the agent is switched off. A super admin can switch it on at Admin > Agent.",
        )


@router.post("/guide/next", response_model=GuideStepOut, summary="The next step of a walk-through")
async def guide_next(
    payload: GuideIn, user: CurrentUser, session: Session, model: Model
) -> GuideStepOut:
    """The app's own recipes first, a free model only when none fits; it may only
    point at what is on the screen or open a page the person's menu offers. The
    person presses each step themselves. On pay and personal HR pages nothing
    on the screen is sent, so the only step from there is to another page."""
    await _switched_on(session)
    if model is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "No text model is configured.")
    private = chat.is_private(payload.path)
    elements = [] if private else [
        guide.Element(id=e.id, label=e.label, kind=e.kind) for e in payload.elements
    ]
    pages = [
        guide.Page(path=p.path, label=p.label) for p in payload.pages if p.path.startswith("/")
    ]
    step = await guide.next_step(
        model,
        person=getattr(user, "display_name", None) or user.email,
        goal=payload.goal,
        page_title=payload.page,
        path=payload.path,
        elements=elements,
        pages=pages,
        done=payload.done,
    )
    logger.info(
        "page guide %s for %s: %s via %s", payload.path, user.email, step.action, step.how
    )
    return GuideStepOut(
        action=step.action, say=step.say, target=step.target, path=step.path, how=step.how
    )


@router.get("/settings", response_model=SwitchOut, summary="Whether the agent is on, and its AI")
async def read_switch(_user: CurrentUser, session: Session) -> SwitchOut:
    row = await session.get(QuoteAgentSettings, 1)
    return SwitchOut(
        enabled=row.enabled if row is not None else True,
        ai_enabled=row.ai_enabled if row is not None else False,
    )


@router.post("/chat", response_model=PageChatOut, summary="The agent's reply on the page open")
async def page_chat(
    payload: PageChatIn, user: CurrentUser, session: Session, model: Model
) -> PageChatOut:
    """Only what the person can see is read, and only on pages without pay or
    personal records. Nothing here changes anything: the page does each action."""
    await _switched_on(session)
    if model is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "No text model is configured.")
    private = chat.is_private(payload.path)
    controls = [] if private else [c.model_dump() for c in payload.controls]
    pages = [p.model_dump() for p in payload.pages if p.path.startswith("/")]
    text = chat.prompt(
        path=payload.path,
        title=payload.title,
        page_text="" if private else payload.page_text,
        controls=controls,
        pages=pages,
        turns=[(t.role, t.text) for t in payload.messages],
        notes=[n for n in payload.notes if n.strip()],
    )
    with llm.capture() as calls:
        answer = await model.ask(
            system=chat.SYSTEM,
            user=text,
            max_tokens=1500,
            claude_model=get_settings().quote_check_model,
            check=chat.check,
            label=f"Page agent · {payload.path}",
            reasoning_effort="low",
        )
    for call in calls:
        logger.info(
            "page agent %s for %s: %s:%s in=%s out=%s $%s used=%s",
            payload.path, user.email, call.provider, call.model,
            call.input_tokens, call.output_tokens, call.cost_usd, call.used,
        )
    if answer is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "No model answered this time.")
    reply, actions = chat.clean(answer.payload, path=payload.path, controls=controls, pages=pages)
    return PageChatOut(reply=reply, actions=actions, who=answer.who)
