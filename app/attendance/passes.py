"""A phone remembered for attendance.

The ERP's sign-in lasts a working day (``session_ttl_minutes``), so the next
morning's Teams link would send everyone through Microsoft again. Instead,
the first time somebody signs in on the check-in page, that phone gets a pass:
a random secret in an HttpOnly cookie, scoped to the attendance paths, whose
SHA-256 is an ``AttendancePass`` row.

The pass answers only the check-in page and the person's own day and marks
(``AttendanceUser``). It lapses after ``attendance_remember_days`` without a
visit (each visit renews it), when the person's sign-in is switched off (a
leaver), or when it is forgotten: by a manager from People, or by the person
from the page.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Annotated, Final

from fastapi import Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.service import utcnow
from app.auth.deps import current_user
from app.core.config import Settings, get_settings
from app.core.db import get_session
from app.models.attendance import AttendancePass
from app.models.user import User

PASS_COOKIE: Final = "hamdaz_attendance"
#: A visit within this long of the last one doesn't write the row again.
RENEW_EVERY: Final = timedelta(hours=1)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def cookie_path(settings: Settings) -> str:
    """Sent only to the attendance paths, never to the rest of the API."""
    return f"{settings.api_prefix}/attendance"


def set_cookie(response: Response, token: str, settings: Settings) -> None:
    response.set_cookie(
        PASS_COOKIE, token, max_age=settings.attendance_remember_days * 86400, httponly=True,
        # Lax: the page and the API share an address, and a cross-site POST
        # (someone else's page marking for them) never carries it.
        secure=settings.cookie_secure, samesite="lax", path=cookie_path(settings),
    )


def clear_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(PASS_COOKIE, httponly=True, secure=settings.cookie_secure,
                           samesite="lax", path=cookie_path(settings))


def live(now: datetime, days: int):
    """The condition for a pass that still works."""
    return (AttendancePass.forgotten_at.is_(None),
            AttendancePass.last_used_at >= now - timedelta(days=days))


async def issue(session: AsyncSession, *, user: User, device: str | None,
                user_agent: str | None, now: datetime) -> str:
    """A new pass for this phone; the secret goes back to be set as the cookie."""
    token = secrets.token_urlsafe(32)
    session.add(AttendancePass(
        user_id=user.id, token_hash=_hash(token), device=(device or "")[:64] or None,
        user_agent=(user_agent or "")[:400] or None, created_at=now, last_used_at=now,
    ))
    await session.flush()
    return token


async def check(session: AsyncSession, token: str | None, *, now: datetime, days: int
                ) -> tuple[User, AttendancePass] | None:
    """The person a pass belongs to, renewing it; None when it doesn't work."""
    if not token:
        return None
    row = await session.scalar(
        select(AttendancePass).where(AttendancePass.token_hash == _hash(token), *live(now, days))
    )
    if row is None:
        return None
    user = await session.get(User, row.user_id)
    if user is None or not user.is_active:
        return None
    if now - row.last_used_at >= RENEW_EVERY:
        row.last_used_at = now
    return user, row


async def forget(session: AsyncSession, row: AttendancePass, *, by: uuid.UUID | None,
                 now: datetime) -> None:
    row.forgotten_at = now
    row.forgotten_by_id = by


async def attendance_user(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> User:
    """The signed-in person, or the person whose phone this is."""
    try:
        return await current_user(request, session, settings)
    except HTTPException:
        pass
    found = await check(session, request.cookies.get(PASS_COOKIE), now=utcnow(),
                        days=settings.attendance_remember_days)
    if found is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
    return found[0]


AttendanceUser = Annotated[User, Depends(attendance_user)]


def phone_label(user_agent: str | None) -> str:
    """``iPhone · Safari``, ``Android · Chrome``, ``iPhone · Teams``."""
    ua = user_agent or ""
    device = ("iPad" if "iPad" in ua else "iPhone" if "iPhone" in ua
              else "Android" if "Android" in ua else "Windows" if "Windows" in ua
              else "Mac" if "Macintosh" in ua else "Phone")
    browser = next((name for key, name in (
        ("Teams", "Teams"), ("EdgiOS", "Edge"), ("EdgA", "Edge"), ("Edg/", "Edge"),
        ("CriOS", "Chrome"), ("FxiOS", "Firefox"), ("Firefox", "Firefox"),
        ("SamsungBrowser", "Samsung"), ("Chrome", "Chrome"), ("Safari", "Safari"),
    ) if key in ua), "browser")
    return f"{device} · {browser}"
