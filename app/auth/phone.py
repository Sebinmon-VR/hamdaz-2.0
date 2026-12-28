"""Microsoft sign-in for the phone app.

The app opens ``/auth/login?app=…&challenge=…`` in the phone's own browser
sheet. The round trip to Microsoft is the web's, to the same registered
address; only the end differs. Instead of a cookie the app is handed a code,
at its own ``hamdazattendance://`` address, and swaps it here for a token.

**The code alone is worth nothing.** It is tied to a ``challenge``: the hash of
a secret the app made up and still holds. Another app that caught the address,
or a person who was sent somebody else's sign-in link, has no secret to match.

**The token is a row** (``AppSession``), sent as ``Authorization: Bearer``. It
opens exactly what the person's web sign-in opens, since every route asks
``current_user``; signing out, or switching the account off, ends it at once.

**A face gets the same token** (``app.attendance.faces_router``), with no
Microsoft before it, when it was set up from the person's own web photo or by
themselves. One a manager set up from any other photo is only the manager's
word for who it is, so it needs one Microsoft sign-in on that phone (``proof``).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Final
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.schemas import UserOut
from app.core.config import Settings, get_settings
from app.core.db import get_session
from app.core.security import InvalidTokenError, sign, verify
from app.models.app_session import AppSession
from app.models.user import User

router = APIRouter(prefix="/auth/app", tags=["auth"])

Session = Annotated[AsyncSession, Depends(get_session)]
Config = Annotated[Settings, Depends(get_settings)]

CODE_AUDIENCE: Final = "hamdaz:app-code"
TOKEN_AUDIENCE: Final = "hamdaz:app-session"
CODE_MINUTES: Final = 3
#: Long enough not to bother anyone, short enough that a forgotten phone stops.
TOKEN_DAYS: Final = 60
#: How stale "last used" may get before it is written again.
_SEEN_EVERY: Final = timedelta(hours=6)
#: How the app names its phone: an id it made up, kept in the phone's keychain.
DEVICE_HEADER: Final = "x-hamdaz-device"

#: The app's own address, and nothing else: whoever this redirects to is handed
#: a sign-in. Expo Go's ``exp://`` is any laptop's, so only off production. The
#: Safari version comes back to its own front page (``phone_web_origins``).
_APP: Final = re.compile(r"^hamdazattendance://[\w./-]{0,80}$")
_EXPO_GO: Final = re.compile(r"^exp://[\w.:-]{1,80}(/--/[\w/-]{0,60})?$")
_CHALLENGE: Final = re.compile(r"^[A-Za-z0-9_-]{43}$")


def return_address(value: str | None, settings: Settings) -> str | None:
    if not value:
        return None
    if _APP.match(value) or (settings.environment != "production" and _EXPO_GO.match(value)):
        return value
    if value in {f"{origin}/" for origin in settings.phone_web_origins}:
        return value
    return None


def valid_challenge(value: str | None) -> bool:
    return bool(value and _CHALLENGE.match(value))


def hand_over(user: User, *, back: str, challenge: str, settings: Settings) -> str:
    """Where the browser goes after Microsoft: the app, with its code."""
    code = sign({"sub": str(user.id), "challenge": challenge}, secret=settings.session_secret,
                ttl_minutes=CODE_MINUTES, audience=CODE_AUDIENCE)
    return f"{back}?{urlencode({'code': code})}"


def refuse(back: str, reason: str) -> str:
    return f"{back}?{urlencode({'error': reason})}"


def way_back(address: str) -> HTMLResponse:
    """The last page of a sign-in in the phone's browser. It opens the app by
    itself, and has a button for when it can't: Chrome won't leave for an app
    without a tap, and after a wait in Microsoft's Authenticator there was none.
    ``address`` comes from ``hand_over`` or ``refuse``, never from a request."""
    once = secrets.token_urlsafe(16)
    done = "?code=" in address
    title, label = ("You are signed in", "Open Hamdaz") if done else \
        ("You are not signed in", "Back to Hamdaz")
    return HTMLResponse(f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Hamdaz</title>
<style>:root{{color-scheme:light dark;--ink:#0b1c26;--soft:#4b6470;--ground:#fff}}
@media(prefers-color-scheme:dark){{:root{{--ink:#eef6fa;--soft:#a9bcc6;--ground:#08131a}}}}
body{{margin:0;min-height:100vh;display:flex;flex-direction:column;justify-content:center;
padding:0 24px;box-sizing:border-box;background:var(--ground);color:var(--ink);
font:16px/1.5 system-ui,sans-serif}}h1{{font-size:26px;margin:0 0 20px}}
a{{display:block;padding:15px;border-radius:8px;background:#46bbee;color:#0b1c26;text-align:center;
font-weight:700;font-size:18px;text-decoration:none}}p{{color:var(--soft)}}</style>
<h1>{title}</h1><a id="open" href="{html.escape(address)}">{label}</a>
<p>If the app doesn't open by itself, tap the button. Then you can close this page.</p>
<script nonce="{once}">location.replace(document.getElementById("open").href)</script></html>""",
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                 "Content-Security-Policy": "default-src 'none'; style-src "
                                 f"'unsafe-inline'; script-src 'nonce-{once}'"})


class CodeIn(BaseModel):
    code: str = Field(min_length=20, max_length=2000)
    verifier: str = Field(min_length=43, max_length=128)
    phone: str | None = Field(default=None, max_length=120)


class TokenOut(BaseModel):
    token: str
    user: UserOut


_AGAIN = HTTPException(status.HTTP_401_UNAUTHORIZED, "That sign-in ran out. Please try again.")


@router.post("/token", response_model=TokenOut, summary="The phone app: a sign-in for its code")
async def swap(payload: CodeIn, request: Request, session: Session,
               settings: Config) -> TokenOut:
    try:
        claims = verify(payload.code, secret=settings.session_secret, audience=CODE_AUDIENCE)
        user_id = uuid.UUID(claims["sub"])
    except (InvalidTokenError, KeyError, ValueError):
        raise _AGAIN from None
    held = base64.urlsafe_b64encode(hashlib.sha256(payload.verifier.encode()).digest())
    if not hmac.compare_digest(held.decode().rstrip("="), str(claims.get("challenge", ""))):
        raise _AGAIN
    user = await session.get(User, user_id)
    if user is None or not user.is_active:
        raise _AGAIN
    made = await start(session, user, settings, phone=payload.phone, device=device_of(request))
    # The answer goes out before ``get_session`` commits, and the app uses the
    # token at once: without this it is sometimes refused.
    await session.commit()
    return made


def device_of(request: Request) -> str | None:
    return (request.headers.get(DEVICE_HEADER) or "")[:64] or None


async def start(session: AsyncSession, user: User, settings: Settings, *, phone: str | None,
                device: str | None, by_face: bool = False,
                proved: AppSession | None = None) -> TokenOut:
    """``proved``: the Microsoft sign-in a face stands on, if it needs one. The
    new one ends when that would have, so face after face can't stretch it."""
    row = AppSession(user_id=user.id, phone=phone, device=device, by_face=by_face)
    session.add(row)
    await session.flush()
    life = timedelta(days=TOKEN_DAYS)
    if proved is not None:
        life -= datetime.now(UTC) - proved.created_at
    token = sign({"sub": str(user.id), "sid": str(row.id)}, secret=settings.session_secret,
                 ttl_minutes=max(int(life.total_seconds() // 60), 1), audience=TOKEN_AUDIENCE)
    return TokenOut(token=token, user=UserOut.model_validate(user))


async def proof(session: AsyncSession, user_id: uuid.UUID, device: str | None) -> AppSession | None:
    """Their latest Microsoft sign-in on this very phone, while it counts.
    Signing out doesn't undo it: signing back in is what the face is for."""
    if not device:
        return None
    return await session.scalar(
        select(AppSession)
        .where(AppSession.user_id == user_id, AppSession.device == device,
               AppSession.by_face.is_(False),
               AppSession.created_at > datetime.now(UTC) - timedelta(days=TOKEN_DAYS))
        .order_by(AppSession.created_at.desc()).limit(1))


def bearer(request: Request, settings: Settings) -> dict[str, Any] | None:
    """The phone sign-in a request carries, when it carries one of ours."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    try:
        return verify(token.strip(), secret=settings.session_secret, audience=TOKEN_AUDIENCE)
    except InvalidTokenError:
        return None


async def live(session: AsyncSession, claims: dict[str, Any]) -> AppSession | None:
    try:
        row = await session.get(AppSession, uuid.UUID(claims["sid"]))
    except (KeyError, ValueError):
        return None
    if row is None or row.ended_at is not None or str(row.user_id) != claims.get("sub"):
        return None
    now = datetime.now(UTC)
    if now - row.last_used_at > _SEEN_EVERY:
        row.last_used_at = now
    return row


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT,
             summary="The phone app: end this phone's sign-in")
async def end(request: Request, session: Session, settings: Config) -> Response:
    claims = bearer(request, settings)
    row = await live(session, claims) if claims else None
    if row is not None:
        row.ended_at = datetime.now(UTC)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
