"""Faces over HTTP: signing in to the phone app, and a manager setting them up.

* ``POST /attendance/app/face/look``: where the face is in one photo, so the
  app can say what to do next while it scans. Not who it is.
* ``POST /attendance/app/face/sign-in``: a scan for the personal link the
  app then keeps, and a sign-in to everything they have on the web
  (``app.auth.phone``). A face a manager set up from some other photo than
  their web one opens attendance only (``_opens_all``).
* ``GET /attendance/app/link``: the same link, for someone signed in with
  Microsoft.
* ``POST /attendance/app/face/mine``: signed in with Microsoft, someone sets up
  their own face. The scan has to match their Organisation page photo, which
  itself is never changed.
* ``/attendance/faces``: a team's manager sees who has a face set up, and adds
  one from an Organisation page photo or a new picture.

The check before a check-in is in ``links``, beside the check-in itself.
"""

from __future__ import annotations

import io
import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

import numpy as np
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import Response
from PIL import Image
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.attendance import faces, links, rules, service
from app.attendance.router import ManagerScope, Session, _team
from app.auth import phone
from app.auth.deps import CurrentUser
from app.core.config import Settings, get_settings
from app.models.attendance import AttendanceFace, AttendanceLogin, AttendancePerson
from app.models.org import OrgPerson
from app.models.team import Team
from app.models.user import User
from app.teams import service as teams_service

router = APIRouter(prefix="/attendance", tags=["attendance"])
Config = Annotated[Settings, Depends(get_settings)]


async def photo_bytes(upload: UploadFile) -> bytes:
    raw = await upload.read(faces.MAX_BYTES + 1)
    if len(raw) > faces.MAX_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "That photo is too big.")
    return raw


# ── the phone app ──────────────────────────────────────────────────────


class LinkOut(BaseModel):
    name: str
    #: The personal link's path on this server, for the app to keep.
    path: str
    #: The rest of Hamdaz as well, for someone with an account.
    token: str | None = None


def _link(person: AttendancePerson, settings: Settings) -> LinkOut:
    return LinkOut(name=person.display_name, path=links.path_for(person, settings))


async def read_scan(photos: list[UploadFile]) -> np.ndarray:
    raw = [await photo_bytes(p) for p in photos[:faces.MAX_PHOTOS]]
    try:
        return await faces.scan(raw)
    except faces.FaceError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc


def address_of(request: Request) -> str:
    return rules.client_ip(request.headers.get("x-forwarded-for"),
                           request.client.host if request.client else None) or ""


class LookOut(BaseModel):
    #: Good enough for a scan. If not, ``say`` is what to do about it.
    ok: bool
    say: str | None = None
    #: Degrees to one side; which side is minus doesn't matter to the app.
    turn: float = 0
    #: Height of the photo, for a width of 1000: what ``dots`` are placed on.
    high: int = 0
    #: ``faces.dots``. Empty when no face was seen.
    dots: list[int] = []


@router.post("/app/face/look", response_model=LookOut, include_in_schema=False)
async def face_look(request: Request, photo: Annotated[UploadFile, File()]) -> LookOut:
    device, ip = phone.device_of(request) or "", address_of(request)
    if (faces.looks.failed(device or ip) > faces.LOOKS_ALLOWED
            or faces.looks.failed("at " + ip) > faces.LOOKS_ADDRESS):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            "Too many tries. Wait ten minutes, then try again.")
    try:
        look = await faces.read_one(await photo_bytes(photo), code=False)
    except faces.FaceError as exc:
        return LookOut(ok=False, say=str(exc))
    wrong = faces.fault(look)
    return LookOut(ok=wrong is None, say=wrong, turn=round(look.turn, 1),
                   high=round(look.size[1] * 1000 / look.size[0]), dots=faces.dots(look))


@router.post("/app/face/sign-in", response_model=LinkOut, include_in_schema=False)
async def face_sign_in(request: Request, session: Session, settings: Config,
                       photos: Annotated[list[UploadFile], File()],
                       phone_name: Annotated[str | None, Form(max_length=120)] = None,
                       ) -> LinkOut:
    ip = address_of(request)
    device = phone.device_of(request) or ""
    if (faces.phone_tries.count(device or ip) >= faces.PHONE_ALLOWED
            or faces.address_tries.count(ip) >= faces.ADDRESS_ALLOWED):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            "Too many tries. Wait ten minutes, then try again.")
    code = await read_scan(photos)
    found = await faces.find(session, code)
    person = await session.get(AttendancePerson, found) if found else None
    if person is None:
        faces.phone_tries.failed(device or ip)
        faces.address_tries.failed(ip)
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "We couldn't tell who you are. Try again in good light, without "
                            "a cap or sunglasses. If it still fails, ask your manager to set "
                            "up your face.")
    faces.phone_tries.clear(device or ip)
    kept = await faces.for_person(session, person.id)
    faces.learn(kept, code)
    if device:  # their own face on this phone: this is the phone they use now
        person.link_device, person.link_device_at = device, datetime.now(UTC)
        kept.phone = device
    link = _link(person, settings)
    user = await session.get(User, person.user_id) if person.user_id else None
    if user is not None and user.is_active:
        proved = None
        if await _opens_all(session, kept, user) or (
                proved := await phone.proof(session, user.id, device)):
            link.token = (await phone.start(session, user, settings, phone=phone_name,
                                            device=device, by_face=True, proved=proved)).token
    await session.commit()  # the app uses the link and the token at once
    return link


async def _opens_all(session: AsyncSession, row: AttendanceFace, user: User) -> bool:
    """Whether this face is surely theirs: set up by themselves, or from their
    own web photo. A manager may choose any photo for anyone on the team, which
    would do for a check-in but not for somebody's whole account."""
    if row.added_by_id == user.id:
        return True
    web = await session.get(OrgPerson, row.org_person_id) if row.org_person_id else None
    return web is not None and (
        web.user_id == user.id
        or (web.user_id is None and _plain(web.name) == _plain(user.display_name)))


@router.get("/app/link", response_model=LinkOut,
            summary="The phone app: my own attendance, signed in with Microsoft")
async def my_link(user: CurrentUser, session: Session, settings: Config) -> LinkOut:
    person = await service.person_row(session, user)
    if not person.is_active:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Attendance is switched off for you.")
    return _link(person, settings)


@router.post("/app/face/mine", status_code=status.HTTP_204_NO_CONTENT,
             summary="The phone app: set up my own face, against my photo on the web")
async def my_face(request: Request, user: CurrentUser, session: Session,
                  photos: Annotated[list[UploadFile], File()],
                  agreed: Annotated[bool, Form()] = False) -> Response:
    if not agreed:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Tick that you agree first.")
    person = await service.person_row(session, user)
    web = await web_photo(session, person)
    if web is None:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "There is no photo of you on the web app yet. Ask your manager to "
                            "set up your face.")
    code, look = await read_scan(photos), await photo_look(web.photo_original)
    if faces.alike(look.code, code) < faces.SIGN_IN:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "This doesn't look like your photo on the web app. Try again in "
                            "good light. If it still fails, ask your manager to set it up.")
    row = await set_code(session, person, look.code, photo_id=web.id, by=user)
    faces.learn(row, code)
    row.phone = phone.device_of(request)
    await session.commit()  # the app reads "set up" at once
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def web_photo(session: AsyncSession, person: AttendancePerson) -> OrgPerson | None:
    """Theirs by account; else the one with their name, which the face then has to prove."""
    named = OrgPerson.user_id.is_(None) & (
        func.lower(OrgPerson.name) == person.display_name.strip().lower())
    return await session.scalar(
        select(OrgPerson).options(undefer(OrgPerson.photo_original))
        .where(OrgPerson.photo_original.is_not(None),
               (OrgPerson.user_id == person.user_id) | named if person.user_id else named)
        .order_by(OrgPerson.user_id.is_(None)).limit(1))


async def photo_look(raw: bytes) -> faces.Look:
    try:
        return await faces.read_one(raw)
    except faces.FaceError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc


async def set_code(session: AsyncSession, person: AttendancePerson, code: np.ndarray, *,
                   photo_id: uuid.UUID | None, by: User | None) -> AttendanceFace:
    """Their face from now on, unless it is already somebody else's."""
    for other_id, score in await faces.ranked(session, code):
        if other_id != person.id and score >= faces.SIGN_IN:
            other = await session.get(AttendancePerson, other_id)
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"This face is already set up for {other.display_name}. Check the photo.")
    row = await faces.for_person(session, person.id)
    if row is None:
        row = AttendanceFace(person_id=person.id)
        session.add(row)
    row.code, row.org_person_id = faces.pack(code), photo_id
    row.scan = row.scanned_at = row.phone = None
    row.agreed_at, row.added_by_id = datetime.now(UTC), by.id if by else None
    await session.flush()
    return row


# ── setting faces up ───────────────────────────────────────────────────


class FaceOut(BaseModel):
    #: The user's id for an account holder, else the attendance person's.
    id: uuid.UUID
    kind: Literal["person", "user"]
    name: str
    #: Their face is set up.
    ready: bool
    source: Literal["web_photo", "taken"] | None = None
    #: Their own phone's scan was kept too, so poor light matters less.
    scanned_at: datetime | None = None
    agreed_at: datetime | None = None
    added_by_name: str | None = None
    #: The Organisation photo that is theirs, or looks to be by name.
    photo_id: uuid.UUID | None = None
    #: The page says it is theirs (linked to the account), not only the name.
    photo_sure: bool = False
    #: Their employee ID for the app, and its PIN: "starting" (the manager's),
    #: "old" (that one lapsed), "own" or "locked" (``ids``).
    uid: str | None = None
    pin: Literal["starting", "old", "own", "locked"] | None = None


class PhotoOut(BaseModel):
    id: uuid.UUID
    name: str
    title: str
    #: Whose face was already made from it.
    used_by: str | None = None


class FacesOut(BaseModel):
    people: list[FaceOut]
    photos: list[PhotoOut]


def _plain(name: str) -> str:
    return " ".join(name.casefold().split())


@router.get("/faces", response_model=FacesOut, summary="Who can use their face, team by team")
async def list_faces(team_id: Annotated[uuid.UUID, Query()], scope: ManagerScope,
                     session: Session) -> FacesOut:
    team = await _team(session, scope, team_id)
    members = {u.id: u for u, _ in await teams_service.list_members(session, team.id)
               if u.is_active}
    rows = (await session.scalars(select(AttendancePerson).where(
        AttendancePerson.is_active,
        AttendancePerson.user_id.in_(members)
        | ((AttendancePerson.team_id == team.id) & AttendancePerson.user_id.is_(None))
    ))).unique().all()
    photos = (await session.execute(
        select(OrgPerson.id, OrgPerson.name, OrgPerson.title, OrgPerson.user_id)
        .where(OrgPerson.photo_original.is_not(None)).order_by(OrgPerson.name))).all()
    kept = {f.person_id: (f, by) for f, by in await session.execute(
        select(AttendanceFace, User.display_name)
        .outerjoin(User, User.id == AttendanceFace.added_by_id))}
    now = datetime.now(UTC)
    logins = {r.person_id: r for r in await session.scalars(
        select(AttendanceLogin).where(AttendanceLogin.person_id.in_([p.id for p in rows])))}
    owner = {f.org_person_id: f.person_id for f, _ in kept.values() if f.org_person_id}
    by_user = {p.user_id: p for p in photos if p.user_id}
    by_name = {_plain(p.name): p for p in photos if not p.user_id}

    def out(key: uuid.UUID, kind: Literal["person", "user"], name: str,
            row: AttendancePerson | None) -> FaceOut:
        face, by = kept.get(row.id, (None, None)) if row else (None, None)
        login = logins.get(row.id) if row else None
        sure = by_user.get(key)
        photo = sure or by_name.get(_plain(name))
        return FaceOut(
            id=key, kind=kind, name=name, ready=face is not None,
            source=("web_photo" if face.org_person_id else "taken") if face else None,
            scanned_at=face.scanned_at if face else None,
            agreed_at=face.agreed_at if face else None, added_by_name=by,
            photo_id=photo.id if photo else None, photo_sure=sure is not None,
            uid=login.uid if login else None,
            pin=rules.pin_state(starting=login.starting, failed=login.failed,
                                set_at=login.pin_set_at, now=now) if login else None)

    row_of = {r.user_id: r for r in rows if r.user_id}
    people = [out(u.id, "user", u.display_name, row_of.get(u.id)) for u in members.values()]
    people += [out(r.id, "person", r.display_name, r) for r in rows if r.user_id is None]
    names = dict((await session.execute(
        select(AttendancePerson.id,
               AttendancePerson.name).where(AttendancePerson.id.in_(owner.values())))).all())
    names |= dict((await session.execute(
        select(AttendancePerson.id, User.display_name)
        .join(User, User.id == AttendancePerson.user_id)
        .where(AttendancePerson.id.in_(owner.values())))).all())
    return FacesOut(
        people=sorted(people, key=lambda p: (p.ready, p.name.casefold())),
        photos=[PhotoOut(id=p.id, name=p.name, title=p.title,
                         used_by=names.get(owner[p.id]) if p.id in owner else None)
                for p in photos])


@router.get("/faces/photos/{photo_id}", summary="An Organisation photo, small")
async def org_photo(photo_id: uuid.UUID, scope: ManagerScope, session: Session) -> Response:
    if not scope.manages_any:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only a team's manager can see these.")
    raw = await session.scalar(select(OrgPerson.photo_original).where(OrgPerson.id == photo_id))
    if raw is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No photo.")
    image = Image.open(io.BytesIO(raw)).convert("RGBA")
    image.thumbnail((240, 240))
    flat = Image.new("RGB", image.size, "white")
    flat.paste(image, mask=image.getchannel("A"))
    small = io.BytesIO()
    flat.save(small, "JPEG", quality=82)
    return Response(small.getvalue(), media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})


async def on_team(session: AsyncSession, team: Team, key: uuid.UUID) -> AttendancePerson:
    if await service.is_member(session, team.id, key):
        user = await session.get(User, key)
        return await service.person_row(session, user)
    person = await session.get(AttendancePerson, key)
    if person is None or person.team_id != team.id or person.user_id is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such person on this team.")
    return person


@router.put("/faces/{key}", response_model=FaceOut, summary="Set up someone's face")
async def set_face(key: uuid.UUID, team_id: Annotated[uuid.UUID, Query()], user: CurrentUser,
                   scope: ManagerScope, session: Session,
                   agreed: Annotated[bool, Form()] = False,
                   photo_id: Annotated[uuid.UUID | None, Form()] = None,
                   photo: Annotated[UploadFile | None, File()] = None) -> FaceOut:
    """From an Organisation photo (``photo_id``) or a new picture (``photo``)."""
    team = await _team(session, scope, team_id)
    person = await on_team(session, team, key)
    if not agreed:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "Ask them first, then tick that they agreed.")
    if (photo is None) == (photo_id is None):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Choose one photo.")
    if photo is not None:
        raw = await photo_bytes(photo)
    else:
        raw = await session.scalar(
            select(OrgPerson.photo_original).where(OrgPerson.id == photo_id)) or b""
    row = await set_code(session, person, (await photo_look(raw)).code, photo_id=photo_id, by=user)
    await session.commit()  # the list is read again at once
    return FaceOut(id=key, kind="user" if person.user_id else "person",
                   name=person.display_name, ready=True,
                   source="web_photo" if photo_id else "taken", agreed_at=row.agreed_at,
                   added_by_name=user.display_name, photo_id=photo_id,
                   photo_sure=photo_id is not None)


@router.delete("/faces/{key}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Delete someone's face code")
async def drop_face(key: uuid.UUID, team_id: Annotated[uuid.UUID, Query()],
                    scope: ManagerScope, session: Session) -> Response:
    team = await _team(session, scope, team_id)
    row = await faces.for_person(session, (await on_team(session, team, key)).id)
    if row is not None:
        await session.delete(row)
        await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
