"""An employee ID and a PIN for the phone app: attendance, and nothing else.

Asked for on 2026-12-24: "we need both uid pin entering option and ms login, ms
login needs the full web app services and uid unlock only the attendance, and
after one time logined with the uid let them set a face id or pin for the app".

* ``POST /attendance/app/id/sign-in``: the ID and PIN for the person's own
  check-in link, which the app keeps. Never a sign-in to the rest, whoever
  they are; that is Microsoft, or a face that is surely theirs.
* ``POST /attendance/p/{token}/my/pin`` and ``.../my/face/new``: what they open
  the app with from then on. The link alone isn't enough for either (it is
  sent on WhatsApp): they have just signed in, or just shown their face, or
  know the PIN they have now.
* ``/attendance/ids/{key}``: a team's manager gives an ID with a starting PIN,
  shown to them once. It lapses, and the person's own replaces it.

**An ID can be known to anyone**, so what counts is the PIN: five wrong ones in a
row and the ID waits a quarter of an hour, ten and it needs a new PIN from the
manager. Four digits are enough at that rate. Only a salted hash is kept, made
with the server's secret, so the table alone can't be worked back to PINs.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Final, Literal

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import Integer, cast, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance import faces, links, rules
from app.attendance.faces_router import (
    Config,
    address_of,
    on_team,
    photo_look,
    read_scan,
    set_code,
    web_photo,
)
from app.attendance.router import ManagerScope, Session, _team
from app.auth import phone
from app.auth.deps import CurrentUser
from app.core.config import Settings
from app.core.security import InvalidTokenError, sign, verify
from app.models.attendance import AttendanceLogin, AttendancePerson
from app.models.payroll import PayrollEmployee

router = APIRouter(prefix="/attendance", tags=["attendance"])

SETUP_AUDIENCE: Final = "hamdaz:attendance-setup"
#: Long enough to choose a PIN or scan a face after signing in.
SETUP_MINUTES: Final = 30
WAIT_AFTER: Final = 5
WAIT: Final = timedelta(minutes=15)
FIRST_NUMBER: Final = 1001

Pin = Annotated[str, Field(pattern=r"^\d{4}$")]
PinState = Literal["starting", "old", "own", "locked"]


# ── the PIN ────────────────────────────────────────────────────────────


def key_of(uid: str) -> str:
    """"hz in 001", "HZ-IN-001" and "HZIN001" are one ID."""
    return re.sub(r"[^A-Z0-9]", "", uid.upper())


def too_easy(pin: str) -> bool:
    """1111, 1234, 4321: the first ones anybody tries."""
    steps = {int(b) - int(a) for a, b in zip(pin, pin[1:], strict=False)}
    return steps in ({0}, {1}, {-1})


def new_pin() -> str:
    while too_easy(pin := f"{secrets.randbelow(10_000):04d}"):
        pass
    return pin


def _hash(pin: str, salt: bytes, secret: str) -> bytes:
    keyed = hmac.new(secret.encode(), f"attendance-pin:{pin}".encode(), hashlib.sha256).digest()
    return hashlib.scrypt(keyed, salt=salt, n=2**14, r=8, p=1)


async def pack(pin: str, secret: str) -> bytes:
    salt = secrets.token_bytes(16)
    return salt + await asyncio.to_thread(_hash, pin, salt, secret)


async def is_pin(kept: bytes, pin: str, secret: str) -> bool:
    made = await asyncio.to_thread(_hash, pin, kept[:16], secret)
    return hmac.compare_digest(kept[16:], made)


def state(row: AttendanceLogin, now: datetime) -> PinState:
    return rules.pin_state(starting=row.starting, failed=row.failed, set_at=row.pin_set_at,
                           now=now)


async def _try(session: AsyncSession, row: AttendanceLogin, pin: str, settings: Settings) -> bool:
    """One go at a PIN, counted. The row is held, so many at once count too."""
    now = datetime.now(UTC)
    if row.failed >= rules.PIN_LOCKS_AFTER:
        raise HTTPException(status.HTTP_423_LOCKED,
                            "Too many wrong PINs for this ID. Ask your manager for a new PIN.")
    if row.wait_until and row.wait_until > now:
        left = max(1, round((row.wait_until - now).total_seconds() / 60))
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            f"Too many wrong PINs. Wait {left} min, then try again.")
    if await is_pin(row.pin, pin, settings.session_secret):
        row.failed, row.wait_until = 0, None
        return True
    row.failed += 1
    row.wait_until = now + WAIT if row.failed % WAIT_AFTER == 0 else None
    await session.commit()  # kept, though the answer is a refusal
    return False


# ── the phone app ──────────────────────────────────────────────────────


class IdSignIn(BaseModel):
    uid: str = Field(min_length=1, max_length=40)
    pin: str = Field(min_length=1, max_length=12)


class IdSignInOut(BaseModel):
    name: str
    #: Their own check-in link's path, for the app to keep.
    path: str
    #: Shows they have just signed in, for choosing a PIN or setting up a face.
    proof: str
    #: It was the manager's PIN, so they choose their own way in now.
    starting: bool


#: Over ten minutes, whichever IDs were tried. An office shares one address.
PHONE_ALLOWED: Final = 10
_id_phone = faces.Tries(window=600)
_id_address = faces.Tries(window=600)
_NO_MATCH = HTTPException(status.HTTP_401_UNAUTHORIZED,
                          "That ID and PIN don't go together. Check both and try again.")


@router.post("/app/id/sign-in", response_model=IdSignInOut, include_in_schema=False)
async def id_sign_in(payload: IdSignIn, request: Request, session: Session,
                     settings: Config) -> IdSignInOut:
    ip, device = address_of(request), phone.device_of(request) or ""
    if (_id_phone.count(device or ip) >= PHONE_ALLOWED
            or _id_address.count(ip) >= faces.ADDRESS_ALLOWED):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            "Too many tries. Wait ten minutes, then try again.")

    def wrong() -> HTTPException:
        _id_phone.failed(device or ip)
        _id_address.failed(ip)
        return _NO_MATCH

    row = await session.scalar(select(AttendanceLogin).where(
        AttendanceLogin.uid_key == key_of(payload.uid)).with_for_update())
    if row is None:  # takes as long as a wrong PIN, so it doesn't say which IDs exist
        await is_pin(bytes(80), payload.pin, settings.session_secret)
        raise wrong()
    if not await _try(session, row, payload.pin.strip(), settings):
        raise wrong()
    person = await session.get(AttendancePerson, row.person_id)
    if person is None or not person.is_active or (
            person.user is not None and not person.user.is_active):
        raise wrong()
    now = datetime.now(UTC)
    if state(row, now) == "old":
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "That starting PIN is too old. Ask your manager for a new one.")
    _id_phone.clear(device or ip)
    row.last_used_at = now
    if row.starting and device:  # the phone the manager gave it for
        person.link_device, person.link_device_at = device, now
    out = IdSignInOut(
        name=person.display_name, path=links.path_for(person, settings), starting=row.starting,
        proof=sign({"sub": str(person.id)}, secret=settings.session_secret,
                   ttl_minutes=SETUP_MINUTES, audience=SETUP_AUDIENCE))
    await session.commit()  # the app uses the link at once
    return out


async def _login(session: AsyncSession, person: AttendancePerson) -> AttendanceLogin | None:
    return await session.scalar(select(AttendanceLogin).where(
        AttendanceLogin.person_id == person.id).with_for_update())


async def _prove(session: AsyncSession, person: AttendancePerson, row: AttendanceLogin | None,
                 proof: str | None, current: str | None, settings: Settings) -> None:
    """That it is them, not only somebody with their link."""
    for audience in (SETUP_AUDIENCE, faces.CHECK_AUDIENCE) if proof else ():
        try:
            claims = verify(proof, secret=settings.session_secret, audience=audience)
        except InvalidTokenError:
            continue
        if claims.get("sub") == str(person.id) and claims.get("matched", True) is True:
            return
    if current and row is not None:
        if await _try(session, row, current, settings):
            return
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "That isn't your PIN now.")
    raise HTTPException(status.HTTP_401_UNAUTHORIZED,
                        "That took too long. Sign in again with your ID and PIN.")


class PinIn(BaseModel):
    pin: Pin
    proof: str | None = Field(default=None, max_length=1000)
    current: Pin | None = None


@router.post(links.LINK_PATH.removeprefix("/attendance") + "/{token}/my/pin",
             status_code=status.HTTP_204_NO_CONTENT, include_in_schema=False)
async def my_pin(token: str, payload: PinIn, session: Session, settings: Config) -> Response:
    """Their own PIN from now on, on any phone, with their ID."""
    person = await links.live_person(session, token, settings)
    row = await _login(session, person)
    if row is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "You have no employee ID for the app yet.")
    await _prove(session, person, row, payload.proof, payload.current, settings)
    if too_easy(payload.pin):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "That PIN is too easy to guess. Choose another.")
    row.pin = await pack(payload.pin, settings.session_secret)
    row.starting, row.pin_set_at = False, datetime.now(UTC)
    row.failed, row.wait_until = 0, None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(links.LINK_PATH.removeprefix("/attendance") + "/{token}/my/face/new",
             status_code=status.HTTP_204_NO_CONTENT, include_in_schema=False)
async def my_new_face(token: str, request: Request, session: Session, settings: Config,
                      photos: Annotated[list[UploadFile], File()],
                      agreed: Annotated[bool, Form()] = False,
                      proof: Annotated[str | None, Form(max_length=1000)] = None,
                      current: Annotated[str | None, Form(pattern=r"^\d{4}$")] = None,
                      ) -> Response:
    """Their face from now on. Held against the face already set up for them, or
    their photo on the web, so nobody puts their own on somebody else's ID; with
    neither there is only their word, and the manager's list says so."""
    person = await links.live_person(session, token, settings)
    await _prove(session, person, await _login(session, person), proof, current, settings)
    if not agreed:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Tick that you agree first.")
    code = await read_scan(photos)
    row = await faces.for_person(session, person.id)
    if row is not None:
        if faces.closest(row, code) < faces.SAME:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                "This doesn't look like the face set up for you. Try again in "
                                "good light. If it still fails, ask your manager.")
    elif (web := await web_photo(session, person)) is not None:
        look = await photo_look(web.photo_original)
        if faces.alike(look.code, code) < faces.SIGN_IN:
            raise HTTPException(status.HTTP_404_NOT_FOUND,
                                "This doesn't look like your photo on the web app. Try again in "
                                "good light. If it still fails, use a PIN, or ask your manager.")
        row = await set_code(session, person, look.code, photo_id=web.id, by=None)
    else:
        row = await set_code(session, person, code, photo_id=None, by=None)
    faces.learn(row, code)
    if device := phone.device_of(request):
        row.phone = device
        person.link_device, person.link_device_at = device, datetime.now(UTC)
    await session.commit()  # the app reads "set up" at once
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── a manager giving them ──────────────────────────────────────────────


class IdIn(BaseModel):
    #: Left out: their payroll code, or the next free number.
    uid: str | None = Field(default=None, max_length=24)
    #: A new starting PIN, for one who forgot theirs or was locked out.
    new_pin: bool = False


class IdOut(BaseModel):
    uid: str
    state: PinState
    #: The starting PIN, this once: it can't be read again.
    pin: str | None = None


async def _next_uid(session: AsyncSession, person: AttendancePerson) -> str:
    if person.user_id is not None:
        code = await session.scalar(select(PayrollEmployee.code).where(
            PayrollEmployee.user_id == person.user_id))
        if code and len(key_of(code)) >= 3 and len(code) <= 24 and await session.scalar(
                select(AttendanceLogin.id).where(AttendanceLogin.uid_key == key_of(code))) is None:
            return code
    # CASE, not only WHERE: Postgres may cast before it filters.
    number = func.substring(AttendanceLogin.uid_key, r"^[0-9]{3,8}$")
    last = await session.scalar(select(func.max(cast(number, Integer))))
    return str(max(FIRST_NUMBER, (last or 0) + 1))


@router.put("/ids/{key}", response_model=IdOut,
            summary="Give someone an employee ID and a starting PIN for the phone app")
async def give_id(key: uuid.UUID, team_id: Annotated[uuid.UUID, Query()], payload: IdIn,
                  user: CurrentUser, scope: ManagerScope, session: Session,
                  settings: Config) -> IdOut:
    team = await _team(session, scope, team_id)
    person = await on_team(session, team, key)
    uid = re.sub(r"\s+", " ", payload.uid or "").strip().upper()
    if uid and len(key_of(uid)) < 3:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "An ID needs at least three letters or digits.")
    row = await _login(session, person)
    if row is None or uid:
        uid = uid or await _next_uid(session, person)
        other = await session.scalar(select(AttendanceLogin).where(
            AttendanceLogin.uid_key == key_of(uid), AttendanceLogin.person_id != person.id))
        if other is not None:
            whose = await session.get(AttendancePerson, other.person_id)
            raise HTTPException(status.HTTP_409_CONFLICT,
                                f"{uid} is already {whose.display_name}'s ID.")
    pin = None
    if row is None or payload.new_pin:
        pin = new_pin()
        packed = await pack(pin, settings.session_secret)
        if row is None:
            row = AttendanceLogin(person_id=person.id, uid=uid, uid_key=key_of(uid))
            session.add(row)
        row.pin, row.starting, row.pin_set_at = packed, True, datetime.now(UTC)
        row.failed, row.wait_until, row.added_by_id = 0, None, user.id
    if uid:
        row.uid, row.uid_key = uid, key_of(uid)
    try:
        await session.commit()  # the list is read again at once
    except IntegrityError as exc:  # given to somebody else this very moment
        raise HTTPException(status.HTTP_409_CONFLICT, "That ID was just taken. Try again.") from exc
    return IdOut(uid=row.uid, state=state(row, datetime.now(UTC)), pin=pin)


@router.delete("/ids/{key}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Take someone's employee ID for the phone app away")
async def drop_id(key: uuid.UUID, team_id: Annotated[uuid.UUID, Query()], scope: ManagerScope,
                  session: Session) -> Response:
    """No new phone can sign in with it. A phone already signed in stays so
    until their link is reset."""
    team = await _team(session, scope, team_id)
    row = await _login(session, await on_team(session, team, key))
    if row is not None:
        await session.delete(row)
        await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
