"""Who gets a greeting card, when, and the sending itself.

No table of its own: a schedule is one ``itsupport_activity`` row (kind
``greeting``, everything in its ``detail``), and every person's card is
claimed in ``itsupport_sent`` before it is sent. That claim is the rule that
nobody gets two: its key is the occasion and the address, so a restart, a
second server or a second schedule finds the claim and leaves the person out.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

import httpx
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.mail import Attachment, GraphMailer, MailError
from app.greetings import card
from app.greetings.festive import UAE
from app.greetings.team_card import TeamCardSender
from app.models.itsupport import ITSupportActivity, ITSupportSent
from app.models.role import Role, UserRole
from app.models.team import Team, TeamMembership
from app.models.user import User
from app.proposals.oversight import GLOBAL_OVERSIGHT, TEAM_OVERSIGHT

logger = logging.getLogger("hamdaz.greetings")

#: The cards by email are paused (24 December 2026): one card in Teams takes
#: their place. True brings the page's mail part and the sending back.
MAIL_ON: Final = False

KIND: Final = "greeting"
SCHEDULED: Final = "scheduled"
SENDING: Final = "sending"
SENT: Final = "sent"
CANCELLED: Final = "cancelled"
MISSED: Final = "missed"
OPEN: Final = (SCHEDULED, SENDING)

#: The teams whose members are ticked to begin with, by slug or name.
TEAMS: Final = frozenset({"presale", "presales", "ai", "hr", "accounts"})

#: No card goes out before this day (UAE), whatever is asked.
FIRST_DAY: date = date(2026, 12, 25)

EVERY_SECONDS: Final = 20
#: A card more than this late (the server was down) is not sent at all.
TOO_LATE: Final = timedelta(hours=10)
TRIES: Final = 3

EMAIL: Final = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[a-z]{2,}$", re.IGNORECASE)


def claim_key(email: str) -> str:
    return f"{KIND}:{card.OCCASION}:{email.lower()}"


def first_name(display: str, email: str) -> str:
    """What to call them: the part of their name their address uses
    ("Sri Vishnu", vishnu@ → Vishnu), else the first word."""
    words = display.split()
    local = email.split("@")[0].lower()
    return next((w for w in words if w.lower() == local), words[0] if words else local.title())


async def people(session: AsyncSession) -> list[dict[str, Any]]:
    """Everybody active in the app: their teams, whether they manage, and
    whether they are ticked to begin with (a member of one of the four teams,
    or a manager)."""
    users = (await session.execute(
        select(User.id, User.display_name, User.email).where(User.is_active.is_(True))
    )).all()
    teams: dict[Any, dict[str, set[str]]] = {}
    for user_id, slug, name, role in (await session.execute(
        select(TeamMembership.user_id, Team.slug, Team.name, Role.key)
        .join(Team, Team.id == TeamMembership.team_id)
        .outerjoin(Role, Role.id == TeamMembership.role_id)
        .where(Team.archived_at.is_(None))
    )).all():
        held = teams.setdefault(user_id, {}).setdefault(name, set())
        held.add(role or "")
        if {slug.lower(), name.lower()} & TEAMS:
            held.add("@ticked")
    managers = set((await session.scalars(
        select(UserRole.user_id).join(Role, Role.id == UserRole.role_id)
        .where(Role.key.in_(GLOBAL_OVERSIGHT))
    )).all())
    got = set((await session.scalars(
        select(ITSupportSent.key).where(ITSupportSent.key.like(f"{KIND}:{card.OCCASION}:%"))
    )).all())
    out = []
    for user_id, display, email in users:
        if not email:
            continue
        mine = teams.get(user_id, {})
        manages = user_id in managers or any(r & TEAM_OVERSIGHT for r in mine.values())
        out.append({
            "email": email.lower(),
            "name": display or email,
            "call": first_name(display or "", email),
            "teams": sorted(mine),
            "manager": manages,
            "ticked": manages or any("@ticked" in r for r in mine.values()),
            "sent": claim_key(email) in got,
        })
    return sorted(out, key=lambda p: (not p["ticked"], p["name"].lower()))


async def schedules(session: AsyncSession, limit: int = 10) -> list[ITSupportActivity]:
    return list((await session.scalars(
        select(ITSupportActivity).where(ITSupportActivity.kind == KIND)
        .order_by(ITSupportActivity.at.desc()).limit(limit)
    )).all())


async def _open(session: AsyncSession) -> list[ITSupportActivity]:
    return list((await session.scalars(
        select(ITSupportActivity).where(
            ITSupportActivity.kind == KIND,
            ITSupportActivity.detail["state"].astext.in_(OPEN),
        ).order_by(ITSupportActivity.at)
    )).all())


class GreetingError(ValueError):
    """Said to whoever is scheduling."""


async def schedule(session: AsyncSession, *, by: User, look: str, subject: str, at: datetime,
                   to: list[tuple[str, str]]) -> ITSupportActivity:
    """Keep a schedule: one card per address, whatever the list repeats."""
    if look not in card.LOOKS:
        raise GreetingError("That card colour isn't there.")
    if at < datetime.now(UTC) - timedelta(minutes=5):
        raise GreetingError("That time has passed. Pick a later one.")
    if at.astimezone(UAE).date() < FIRST_DAY:
        raise GreetingError(f"The cards don't go out before {FIRST_DAY:%d %B}.")
    if await _open(session):
        raise GreetingError("Cards are already scheduled. Cancel that first to change it.")
    once: dict[str, str] = {}
    for email, name in to:
        email = email.strip().lower()
        if not EMAIL.match(email):
            raise GreetingError(f"“{email}” is not an email address.")
        once.setdefault(email, " ".join(name.split()) or first_name("", email))
    if not once:
        raise GreetingError("Nobody is chosen.")
    row = ITSupportActivity(
        email=by.email.lower(), kind=KIND, at=datetime.now(UTC),
        summary=f"{card.TITLE} cards for {len(once)} people",
        detail={
            "occasion": card.OCCASION, "state": SCHEDULED, "look": look, "subject": subject,
            "send_at": at.astimezone(UTC).isoformat(), "by": by.display_name or by.email,
            "people": [{"email": e, "name": n, "state": "waiting"} for e, n in once.items()],
        },
    )
    session.add(row)
    await session.flush()
    return row


async def send_card(mailer: GraphMailer, settings: Settings, *, email: str, name: str, look: str,
                    subject: str) -> None:
    picture = await asyncio.to_thread(card.draw, look, name)
    await mailer.send(
        sender=settings.it_support_email, recipients=[email],
        subject=subject.replace("{name}", name), html=card.mail_html(name),
        attachments=[Attachment(name="merry-christmas.jpg", content=picture,
                                content_type="image/jpeg", content_id="card")],
    )


class GreetingWorker:
    """Sends a schedule's cards when their time comes, the Teams one and (while
    they are on) the mails. One server does it (production), and the claims
    hold even if two ever tried."""

    def __init__(self, *, factory: async_sessionmaker[AsyncSession], mailer: GraphMailer,
                 settings: Settings, team_card: TeamCardSender | None = None) -> None:
        self._factory = factory
        self._mailer = mailer
        self._team_card = team_card
        self._settings = settings
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="greetings")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        await asyncio.sleep(10)
        while True:
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001 - a loop must not die
                logger.exception("greetings pass failed")
            await asyncio.sleep(EVERY_SECONDS)

    async def run_once(self) -> None:
        if self._team_card is not None:
            try:
                await self._team_card.run_once()
            except Exception:  # noqa: BLE001 - the mails don't wait for it
                logger.exception("team card pass failed")
        if not MAIL_ON:
            return
        async with self._factory() as session:
            due = [r.id for r in await _open(session)
                   if datetime.fromisoformat(r.detail["send_at"]) <= datetime.now(UTC)]
        for row_id in due:
            await self._send(row_id)

    async def _change(self, row_id: Any, email: str | None = None, *, untold: bool = False,
                      **changes: Any) -> dict[str, Any]:
        """The schedule, or one person on it, changed and saved; the locked
        row is read afresh each time so a Cancel in between isn't undone.
        ``untold``: only a person whose card has no outcome yet."""
        async with self._factory() as session:
            row = await session.get(ITSupportActivity, row_id, with_for_update=True)
            assert row is not None
            detail = dict(row.detail)
            if email is None:
                if detail["state"] in OPEN:
                    detail.update(changes)
            else:
                detail["people"] = [
                    {**p, **changes} if p["email"] == email
                    and not (untold and p["state"] not in ("waiting", "failed")) else p
                    for p in detail["people"]
                ]
            row.detail = detail
            await session.commit()
            return detail

    async def _claim(self, email: str) -> bool:
        async with self._factory() as session:
            won = await session.scalar(
                insert(ITSupportSent).values(key=claim_key(email), email=email, kind=KIND,
                                             sent_at=datetime.now(UTC), detail={})
                .on_conflict_do_nothing(index_elements=["key"]).returning(ITSupportSent.key)
            )
            await session.commit()
            return won is not None

    async def _release(self, email: str) -> None:
        async with self._factory() as session:
            await session.execute(delete(ITSupportSent)
                                  .where(ITSupportSent.key == claim_key(email)))
            await session.commit()

    async def _send(self, row_id: Any) -> None:
        detail = await self._change(row_id)
        if datetime.now(UTC) - datetime.fromisoformat(detail["send_at"]) > TOO_LATE:
            await self._change(row_id, state=MISSED)
            return
        detail = await self._change(row_id, state=SENDING)
        for person in detail["people"]:
            if person["state"] not in ("waiting", "failed") or person.get("tries", 0) >= TRIES:
                continue
            if (await self._change(row_id))["state"] != SENDING:
                return  # cancelled part way
            email = person["email"]
            if not await self._claim(email):
                await self._change(row_id, email, untold=True, state="already")
                continue
            try:
                await send_card(self._mailer, self._settings, email=email, name=person["name"],
                                look=detail["look"], subject=detail["subject"])
            except MailError as exc:  # Microsoft said no: nothing went, so try again
                await self._release(email)
                await self._change(row_id, email, state="failed", error=str(exc)[:200],
                                   tries=person.get("tries", 0) + 1)
            except (httpx.HTTPError, OSError) as exc:
                # No answer: it may have gone. Never risk a second one.
                await self._change(row_id, email, state="unsure", error=repr(exc)[:200])
            else:
                await self._change(row_id, email, state="sent",
                                   at=datetime.now(UTC).isoformat())
            await asyncio.sleep(0.5)
        detail = await self._change(row_id)
        if all(p["state"] in ("sent", "already", "unsure") or p.get("tries", 0) >= TRIES
               for p in detail["people"]):
            await self._change(row_id, state=SENT, finished_at=datetime.now(UTC).isoformat())
