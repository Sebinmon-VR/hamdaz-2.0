"""The Christmas card for everybody at once: one Adaptive Card, "Dear Team",
posted in Teams (a group chat, a channel or one person) at the time a super
admin sets.

Posted as the Teams account the mail watch is connected with (IT Support). A
schedule is one ``itsupport_activity`` row (kind ``team-card``), and the place
is claimed in ``itsupport_sent`` before the post, so it never gets the card
twice: not after a restart, not from a second server.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from PIL import Image
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.greetings import card
from app.greetings.festive import UAE
from app.models.itsupport import ITSupportActivity, ITSupportSent
from app.models.user import User

if TYPE_CHECKING:
    from app.mailwatch.teams import TeamsPoster
    from app.models.mailwatch import MailWatchTeams

logger = logging.getLogger("hamdaz.greetings")

KIND: Final = "team-card"
SCHEDULED: Final = "scheduled"
SENDING: Final = "sending"
SENT: Final = "sent"
CANCELLED: Final = "cancelled"
MISSED: Final = "missed"
FAILED: Final = "failed"
#: Teams gave no answer: it may be there, so it is never posted again.
UNSURE: Final = "unsure"
ALREADY: Final = "already"
OPEN: Final = (SCHEDULED, SENDING)

CHAT: Final = "chat"
CHANNEL: Final = "channel"
PERSON: Final = "person"

TRIES: Final = 3
#: A card more than this late (the server was down) is not posted at all.
TOO_LATE: Final = timedelta(hours=10)
#: "Sending" for longer than this: the server stopped half way.
STUCK: Final = timedelta(minutes=5)

#: Who the picture says "Dear ..." to, and its look.
TEAM: Final = "Team"
LOOK: Final = "green"
#: Teams keeps a margin round a card's content (20 px of 560). The picture is
#: cut by as much, and its edge lies behind the card, so it has no frame.
MARGIN: Final = 40


class TeamCardError(ValueError):
    """Said to whoever is scheduling."""


@dataclass(frozen=True)
class Target:
    """Where a card goes: a group chat, a channel (with its team) or a person
    (their directory id: IT Support's own chat with them)."""

    kind: str
    id: str
    name: str
    team_id: str | None = None


# ── the message ──────────────────────────────────────────────────────


def _hosted(number: str, picture: bytes) -> dict[str, str]:
    return {"@microsoft.graph.temporaryId": number, "contentType": "image/jpeg",
            "contentBytes": base64.b64encode(picture).decode()}


def _jpeg(picture: Image.Image, quality: int, **more: Any) -> bytes:
    out = io.BytesIO()
    picture.save(out, "JPEG", quality=quality, optimize=True, progressive=True, **more)
    return out.getvalue()


def _edge(whole: Image.Image) -> str:
    """The picture's edge, for behind the card. It travels in the card itself,
    which Teams keeps under 28 KB: so half the size, and only a soft green in
    the middle, where the picture covers it."""
    edge = whole.resize((whole.width // 2, whole.height // 2), Image.Resampling.LANCZOS)
    keep = MARGIN - 3
    inside = (edge.width - 2 * keep, edge.height - 2 * keep)
    middle = edge.crop((keep, keep, edge.width - keep, edge.height - keep))
    edge.paste(middle.resize((4, 8), Image.Resampling.BOX).resize(inside, Image.Resampling.BICUBIC),
               (keep, keep))
    return "data:image/jpeg;base64," + base64.b64encode(_jpeg(edge, 60)).decode()


def adaptive_card(edge: str) -> dict[str, Any]:
    words = " ".join([f"{card.TITLE} and a Happy New Year.", f"Dear {TEAM},", *card.WORDS,
                      card.SIGNED])
    return {
        "type": "AdaptiveCard",
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "version": "1.5",
        "fallbackText": words,
        "backgroundImage": {"url": edge, "fillMode": "Cover",
                            "horizontalAlignment": "Center", "verticalAlignment": "Center"},
        "body": [{"type": "Image", "url": "../hostedContents/1/$value", "size": "Stretch",
                  "altText": words}],
    }


def message() -> dict[str, Any]:
    """The Teams message: the card, its picture travelling with it."""
    whole = Image.open(io.BytesIO(card.draw(LOOK, TEAM))).convert("RGB")
    front = whole.crop((MARGIN, MARGIN, whole.width - MARGIN, whole.height - MARGIN))
    ref = uuid.uuid4().hex
    return {
        "body": {"contentType": "html", "content": f'<attachment id="{ref}"></attachment>'},
        "attachments": [{"id": ref, "contentType": "application/vnd.microsoft.card.adaptive",
                         "content": json.dumps(adaptive_card(_edge(whole)))}],
        "hostedContents": [_hosted("1", _jpeg(front, 90, subsampling=0))],
    }


# ── schedules ────────────────────────────────────────────────────────


def claim_key(target_id: str) -> str:
    return f"{KIND}:{card.OCCASION}:{target_id}"


async def schedules(session: AsyncSession, limit: int = 20) -> list[ITSupportActivity]:
    return list((await session.scalars(
        select(ITSupportActivity).where(ITSupportActivity.kind == KIND)
        .order_by(ITSupportActivity.at.desc()).limit(limit)
    )).all())


async def open_ones(session: AsyncSession) -> list[ITSupportActivity]:
    return list((await session.scalars(
        select(ITSupportActivity).where(
            ITSupportActivity.kind == KIND,
            ITSupportActivity.detail["state"].astext.in_(OPEN),
        ).order_by(ITSupportActivity.at)
    )).all())


def check_time(at: datetime, first_day: Any) -> None:
    if at < datetime.now(UTC) - timedelta(minutes=5):
        raise TeamCardError("That time has passed. Pick a later one.")
    if at.astimezone(UAE).date() < first_day:
        raise TeamCardError(f"The card doesn't go out before {first_day:%d %B}.")


async def schedule(session: AsyncSession, *, by: User, target: Target, at: datetime,
                   first_day: Any) -> ITSupportActivity:
    check_time(at, first_day)
    if any(r.detail["target"]["id"] == target.id for r in await open_ones(session)):
        raise TeamCardError(f"A card for {target.name} is already scheduled. "
                            "Cancel that first to change it.")
    if await session.get(ITSupportSent, claim_key(target.id)) is not None:
        raise TeamCardError(f"{target.name} already has this year's card.")
    row = ITSupportActivity(
        email=by.email.lower(), kind=KIND, at=datetime.now(UTC),
        summary=f"{card.TITLE} card for {target.name}",
        detail={"occasion": card.OCCASION, "state": SCHEDULED, "target": asdict(target),
                "send_at": at.astimezone(UTC).isoformat(),
                "by": by.display_name or by.email},
    )
    session.add(row)
    await session.flush()
    return row


# ── posting ──────────────────────────────────────────────────────────


async def place(poster: TeamsPoster, row: MailWatchTeams, target: Target) -> str:
    """The target as Graph addresses it."""
    if target.kind == CHANNEL:
        return f"teams/{target.team_id}/channels/{target.id}"
    chat_id = await poster.chat_with(row, target.id) if target.kind == PERSON else target.id
    return f"chats/{chat_id}"


class TeamCardSender:
    """Posts a scheduled card when its time comes; the greetings loop calls it."""

    def __init__(self, *, factory: async_sessionmaker[AsyncSession],
                 poster: TeamsPoster) -> None:
        self._factory = factory
        self._poster = poster

    async def run_once(self) -> None:
        for row_id, detail in await self._due():
            await self._send(row_id, detail)

    async def _due(self) -> list[tuple[uuid.UUID, dict[str, Any]]]:
        async with self._factory() as session:
            return [(r.id, dict(r.detail)) for r in await open_ones(session)
                    if datetime.fromisoformat(r.detail["send_at"]) <= datetime.now(UTC)]

    async def _change(self, row_id: uuid.UUID, only_from: tuple[str, ...], **changes: Any) -> bool:
        """The schedule changed and saved, if it still stands where it is
        expected to: a Cancel in between isn't undone."""
        async with self._factory() as session:
            row = await session.get(ITSupportActivity, row_id, with_for_update=True)
            if row is None or row.detail["state"] not in only_from:
                return False
            row.detail = {**row.detail, **changes}
            await session.commit()
            return True

    async def _claim(self, target_id: str, by: str) -> bool:
        async with self._factory() as session:
            won = await session.scalar(
                insert(ITSupportSent).values(key=claim_key(target_id), email=by, kind=KIND,
                                             sent_at=datetime.now(UTC), detail={})
                .on_conflict_do_nothing(index_elements=["key"]).returning(ITSupportSent.key)
            )
            await session.commit()
            return won is not None

    async def _release(self, target_id: str) -> None:
        async with self._factory() as session:
            await session.execute(delete(ITSupportSent)
                                  .where(ITSupportSent.key == claim_key(target_id)))
            await session.commit()

    async def _post(self, target: Target) -> None:
        from app.mailwatch.teams import get_connection

        picture = await asyncio.to_thread(message)
        async with self._factory() as session:
            row = await get_connection(session)
            await self._poster.post_message(row, await place(self._poster, row, target), picture)
            await session.commit()  # a refreshed token is kept

    async def _send(self, row_id: uuid.UUID, detail: dict[str, Any]) -> None:
        from app.mailwatch.teams import TeamsError

        now = datetime.now(UTC)
        if detail["state"] == SENDING:
            if now - datetime.fromisoformat(detail["sending_at"]) > STUCK:
                await self._change(row_id, (SENDING,), state=UNSURE,
                                   error="The server stopped while posting it.")
            return
        if now - datetime.fromisoformat(detail["send_at"]) > TOO_LATE:
            await self._change(row_id, (SCHEDULED,), state=MISSED)
            return
        if not await self._change(row_id, (SCHEDULED,), state=SENDING, sending_at=now.isoformat()):
            return  # cancelled, or another server has it
        target = Target(**detail["target"])
        if not await self._claim(target.id, detail["by"]):
            await self._change(row_id, (SENDING,), state=ALREADY)
            return
        try:
            await self._post(target)
        except TeamsError as exc:  # nothing was posted, so it may be tried again
            await self._release(target.id)
            tries = detail.get("tries", 0) + 1
            await self._change(row_id, (SENDING,), tries=tries, error=str(exc)[:200],
                               state=FAILED if tries >= TRIES else SCHEDULED)
        except Exception as exc:  # noqa: BLE001 - it may have gone; never risk a second
            logger.exception("the team card may or may not have been posted")
            await self._change(row_id, (SENDING,), state=UNSURE, error=repr(exc)[:200])
        else:
            await self._change(row_id, (SENDING, UNSURE), state=SENT, error=None,
                               sent_at=datetime.now(UTC).isoformat())
