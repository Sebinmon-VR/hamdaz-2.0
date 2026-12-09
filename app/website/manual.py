"""Enquiries that did not come through the website form: a call, a WhatsApp message, a walk-in.

Added by hand on the website enquiries page and kept with the others, so
nothing that comes in gets lost in someone's phone. Its "came from" says how
it came and who added it ("WhatsApp, added by Sebin"); ``attribution`` keeps
``source: manual``, the channel and the person. The people picked in
"Who's told" are told exactly as for a website enquiry (one rule).
"""

from __future__ import annotations

import logging
import re
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi import status as http_status
from pydantic import BaseModel, Field

from app.access.deps import module_guard
from app.auth.deps import CurrentUser
from app.models.website import WebsiteEnquiry, WebsiteEnquiryStatus
from app.website import MODULE_KEY, MODULE_NAME, service
from app.website.public import Config, Factory, Session
from app.website.router import _full, _load
from app.website.schemas import EnquiryOut

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/website-enquiries",
    tags=["website enquiries"],
    dependencies=[Depends(module_guard(MODULE_KEY, MODULE_NAME))],
)

Channel = Literal["Phone call", "WhatsApp", "Email", "Walk-in", "Other"]
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ManualEnquiryIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    company: str | None = Field(default=None, max_length=200)
    email: str | None = Field(default=None, max_length=320)
    phone: str | None = Field(default=None, max_length=40)
    #: What they asked about, like the website form's interests.
    topics: list[str] = Field(default_factory=list, max_length=service.MAX_TOPICS)
    message: str = Field(min_length=1, max_length=5000)
    #: How it came in.
    channel: Channel = "Phone call"


def _blank(v: str | None) -> str | None:
    return (v or "").strip() or None


@router.post(
    "/manual",
    response_model=EnquiryOut,
    status_code=http_status.HTTP_201_CREATED,
    summary="Add an enquiry by hand",
)
async def add_by_hand(
    payload: ManualEnquiryIn,
    request: Request,
    user: CurrentUser,
    session: Session,
    settings: Config,
    factory: Factory,
    background: BackgroundTasks,
) -> EnquiryOut:
    email = _blank(payload.email)
    if email and not _EMAIL.match(email):
        raise HTTPException(http_status.HTTP_400_BAD_REQUEST, f"{email!r} is not an email address.")
    who = getattr(user, "display_name", None) or user.email
    row = WebsiteEnquiry(
        name=payload.name.strip(),
        email=email,
        phone=_blank(payload.phone),
        company=_blank(payload.company),
        topics=[t.strip()[:80] for t in payload.topics if t.strip()],
        message=payload.message.strip(),
        page=None,
        landing=None,
        referrer=f"{payload.channel}, added by {who}",
        attribution={"source": "manual", "channel": payload.channel, "added_by": who},
        status=WebsiteEnquiryStatus.NEW.value,
    )
    session.add(row)
    await session.flush()
    enquiry_id = row.id
    # Committed before anyone is told: they open it from the link they get.
    await session.commit()
    logger.info(
        "website enquiry %s added by hand (%s) by %s", enquiry_id, payload.channel, user.email
    )
    state = request.app.state
    background.add_task(
        service.tell,
        service.Teller(
            settings=settings,
            factory=factory,
            http=getattr(state, "http", None),
            mailer=getattr(state, "website_mailer", None),
        ),
        enquiry_id,
    )
    return _full(await _load(session, enquiry_id))
