"""Personal check-in links: no Microsoft sign-in, one link per person.

For staff without a Microsoft account (and anyone with a WhatsApp number,
decided 2026-12-01), the check-in link is theirs alone:
``/attendance/p/<token>``. Opening it shows their own day and the Check in
button, nothing else of the ERP.

**The token is worked out, not stored.** It is the person's id, a version
number and an HMAC of both with the server's secret. Nothing secret sits in
the database, a token can't be guessed or edited into someone else's, and
"reset the link" is a version bump that kills the old one. A link made with
one server's secret works only on that server.

**The phone app uses the same link** (2026-12-23, ``hamdaz-attendance-app``):
the app gets it for the person's own face (``faces_router``). The app names its
phone in a header instead of the cookie, asks for the face again at each
check-in, and may send one later when it was tapped with no signal; that one is
kept at the phone's time and flagged ``sent_late``.

**A face that doesn't match never costs a day.** After three tries the check-in
is taken and flagged for the manager, as is one made without the check by
someone whose face is set up (this page can't do it).

**One phone, flagged not refused.** The first phone (its ``hamdaz_device``
cookie) to use a link is kept on the person. A mark from another phone still
counts — the user chose that — but carries ``other_phone`` for the manager.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import secrets
import uuid
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance import faces, rules, service
from app.attendance.page import DEVICE_DAYS, PAGE
from app.attendance.router import (
    DEVICE_COOKIE,
    MarkIn,
    MarkResult,
    MyOut,
    _fail,
    _row_out,
    mark_reply,
)
from app.attendance.service import AttendanceError
from app.auth.phone import DEVICE_HEADER
from app.core.config import Settings, get_settings
from app.core.db import get_session
from app.models.attendance import AttendanceFace, AttendanceLogin, AttendancePerson
from app.models.org import OrgPerson

router = APIRouter(tags=["attendance"])

#: The personal page and its calls, under the API prefix.
LINK_PATH = "/attendance/p"


def _signature(person_id: uuid.UUID, version: int, secret: str) -> str:
    digest = hmac.new(secret.encode(), f"attendance-link:{person_id}:{version}".encode(),
                      hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")[:24]


def token_for(person: AttendancePerson, settings: Settings) -> str:
    return f"{person.id.hex}.{person.link_version}.{_signature(person.id, person.link_version, settings.session_secret)}"  # noqa: E501


def path_for(person: AttendancePerson, settings: Settings) -> str:
    return f"{settings.api_prefix}{LINK_PATH}/{token_for(person, settings)}"


def url_for(person: AttendancePerson, settings: Settings) -> str:
    return (settings.public_base_url or "").rstrip("/") + path_for(person, settings)


async def person_for(session: AsyncSession, token: str, settings: Settings
                     ) -> AttendancePerson | None:
    """The person a token is for, when it is a live one; else None."""
    try:
        raw_id, raw_version, signature = token.split(".", 2)
        person_id, version = uuid.UUID(hex=raw_id), int(raw_version)
    except (ValueError, AttributeError):
        return None
    expected = _signature(person_id, version, settings.session_secret)
    if not hmac.compare_digest(expected, signature):
        return None
    person = await session.get(AttendancePerson, person_id)
    if person is None or not person.is_active or person.link_version != version:
        return None
    if person.user is not None and not person.user.is_active:
        return None
    return person


Session = Annotated[AsyncSession, Depends(get_session)]
Config = Annotated[Settings, Depends(get_settings)]

_GONE = ("This check-in link has been replaced or switched off. Ask your manager for the "
         "new one.")


async def live_person(session: AsyncSession, token: str, settings: Settings) -> AttendancePerson:
    person = await person_for(session, token, settings)
    if person is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _GONE)
    return person


@router.get(LINK_PATH + "/{token}", response_class=HTMLResponse, include_in_schema=False)
async def personal_page(token: str, request: Request, session: Session,
                        settings: Config) -> Response:
    person = await person_for(session, token, settings)
    if person is None:
        return HTMLResponse(f"<!doctype html><meta name=viewport content='width=device-width'>"
                            f"<p style='font:16px sans-serif;padding:24px'>{_GONE}</p>",
                            status_code=404)
    first = (person.display_name or "").split(" ")[0] or "there"
    body = (PAGE.replace("{{API}}", f"{settings.api_prefix}{LINK_PATH}/{token}")
            .replace('"/attendance/my', '"/my')
            .replace("{{NAME}}", html.escape(first))
            # Nothing to sign out of: the link itself is the pass.
            .replace("This phone stays signed in for attendance for {{DAYS}} days after each "
                     "use.\n<a href=\"\" id=\"forget\">Sign this phone out</a>",
                     "This link is yours alone: don't forward it.<a href=\"\" id=\"forget\" "
                     "hidden></a>"))
    response = HTMLResponse(body, headers={"Cache-Control": "no-store",
                                           "Referrer-Policy": "no-referrer",
                                           "X-Robots-Tag": "noindex"})
    if not request.cookies.get(DEVICE_COOKIE):
        response.set_cookie(DEVICE_COOKIE, secrets.token_urlsafe(18),
                            max_age=DEVICE_DAYS * 86400, httponly=True,
                            secure=settings.cookie_secure, samesite="lax", path="/")
    return response


@router.get(LINK_PATH + "/{token}/my", response_model=MyOut, include_in_schema=False)
async def personal_day(token: str, request: Request, session: Session,
                       settings: Config) -> MyOut:
    person = await live_person(session, token, settings)
    kept = await faces.for_person(session, person.id)
    uid = await session.scalar(select(AttendanceLogin.uid).where(
        AttendanceLogin.person_id == person.id))
    who = service.Who.of_person(person)
    now = service.utcnow()
    today = await service.my_today(session, who, now)
    end = rules.local_today("AE", now) - timedelta(days=1)
    recent = await service.rows_between(session, team_ids=[], start=end - timedelta(days=13),
                                        end=end, now=now, who=who)
    recent = [r for r in recent if r.status != rules.Status.UPCOMING]
    recent.sort(key=lambda r: (r.day, r.start_at), reverse=True)
    return MyOut(name=who.name, today=[_row_out(r) for r in today],
                 recent=[_row_out(r) for r in recent],
                 face=kept is not None, ask_face=faces.asks(kept, _device(request)),
                 account=person.user_id is not None, uid=uid,
                 colour=await _colour(session, person, kept))


async def _colour(session: AsyncSession, person: AttendancePerson,
                  kept: AttendanceFace | None) -> str | None:
    """Theirs by account or by the photo their face was set up from, else by name."""
    name = OrgPerson.user_id.is_(None) & (
        func.lower(OrgPerson.name) == person.display_name.strip().lower())
    sure = [OrgPerson.user_id == person.user_id] if person.user_id else []
    if kept is not None and kept.org_person_id:
        sure.append(OrgPerson.id == kept.org_person_id)
    return await session.scalar(
        select(OrgPerson.colour).where(or_(name, *sure))
        .order_by(OrgPerson.user_id.is_(None)).limit(1))


def _device(request: Request) -> str | None:
    return (request.headers.get(DEVICE_HEADER) or request.cookies.get(DEVICE_COOKIE)
            or "")[:64] or None


class FaceCheck(BaseModel):
    matched: bool
    #: Sent back with the check-in. None: try again first.
    face: str | None
    tries_left: int
    message: str


@router.post(LINK_PATH + "/{token}/my/face", response_model=FaceCheck, include_in_schema=False)
async def personal_face(token: str, request: Request, session: Session, settings: Config,
                        photos: Annotated[list[UploadFile], File()],
                        last: Annotated[bool, Form()] = False) -> FaceCheck:
    """Is it them? ``last``: photos taken earlier with no signal, so there is
    no trying again; the check-in is taken either way, and flagged if not."""
    person = await live_person(session, token, settings)
    kept = await faces.for_person(session, person.id)
    if kept is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Your face isn't set up yet.")
    key, why = str(person.id), "That didn't look like you."
    try:
        code = await faces.scan([await p.read(faces.MAX_BYTES + 1)
                                 for p in photos[:faces.MAX_PHOTOS]])
        matched = faces.closest(kept, code) >= faces.SAME
    except faces.FaceError as exc:
        matched, why = False, str(exc)
    if matched:
        faces.person_tries.clear(key)
        kept.phone = _device(request) or kept.phone
        faces.learn(kept, code)
        return FaceCheck(matched=True, tries_left=faces.TRIES, message="It's you.",
                         face=faces.ticket(person.id, True, settings.session_secret))
    left = max(faces.TRIES - faces.person_tries.failed(key), 0)
    if left and not last:
        return FaceCheck(matched=False, face=None, tries_left=left, message=why)
    faces.person_tries.clear(key)
    return FaceCheck(matched=False, tries_left=0, message=why,
                     face=faces.ticket(person.id, False, settings.session_secret))


@router.post(LINK_PATH + "/{token}/my/marks", response_model=MarkResult,
             status_code=status.HTTP_201_CREATED, include_in_schema=False)
async def personal_mark(token: str, payload: MarkIn, request: Request, session: Session,
                        settings: Config) -> MarkResult:
    person = await live_person(session, token, settings)
    who = service.Who.of_person(person)
    now = service.utcnow()
    device = _device(request)
    # The first phone to use the link is kept; another is allowed, and flagged.
    other_phone = False
    if device and person.link_device is None:
        person.link_device, person.link_device_at = device, now
    elif device != person.link_device:
        other_phone = True
    asked = faces.asks(await faces.for_person(session, person.id), device)
    extra = (["other_phone"] if other_phone else []) + faces.flags(
        person.id, asked, payload.face, settings.session_secret)
    client = service.Client(
        ip=rules.client_ip(request.headers.get("x-forwarded-for"),
                           request.client.host if request.client else None),
        user_agent=request.headers.get("user-agent"), device=device,
    )
    try:
        made = await service.make_mark(
            session, who=who, client=client, now=now,
            extra_flags=extra,
            data=service.MarkInput(schedule_id=payload.schedule_id, kind=payload.kind,
                                   latitude=payload.latitude, longitude=payload.longitude,
                                   accuracy_m=payload.accuracy_m, note=payload.note,
                                   tapped_at=payload.tapped_at, mocked=payload.mocked),
        )
    except AttendanceError as exc:
        raise _fail(exc) from exc
    return await mark_reply(session, who, made, now)
