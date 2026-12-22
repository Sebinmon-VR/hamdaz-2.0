"""In Teams: send a draft costing made from a quote for approval, when asked.

The user, 2026-12-22: "add send for approval in teams only if they say". A
costing made on a yes in Teams stays a draft (costing.py). Only when its
person writes "send for approval" (or "submit it for approval") is it sent,
through the same code as the Send for approval button: in their name, with
their roles, checked first, the approvers told.

What the button asks of the sender stays on the page: when the check finds
mistakes (send anyway?) or a margin gap (say why), nothing is sent and they
are pointed to the costing.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from fastapi import HTTPException
from sqlalchemy import select

from app.models.quotewatch import QuoteAsk
from app.models.user import User
from app.quotewatch import asks

if TYPE_CHECKING:
    from app.itsupport.worker import Chat, ITSupportWorker

logger = logging.getLogger("hamdaz.quotewatch.approval")

#: Set on the ask once its costing went for approval.
SUBMITTED: Final = "submitted"
#: A costing made from Teams this recently can be sent from Teams.
WITHIN: Final = timedelta(days=14)
#: Still the requester's to send.
SENDABLE: Final = ("draft", "changes_requested")

#: "send for approval", "send it for approval", "submit this to the approvers".
ASKED: Final = re.compile(
    r"\b(send|submit|put)\b[\w\s',.-]{0,30}?\b(for|to)\s+(the\s+)?approv(al|er|ers)\b", re.I
)
#: "don't send it for approval", "no need to send for approval": not a request.
_NOT: Final = re.compile(r"\b(don'?t|do\s+not|no\s+need|not\s+yet|never|shouldn'?t)\b", re.I)


def asked_for(words: str) -> bool:
    """They asked for a costing to go for approval, in so many words."""
    return bool(ASKED.search(words or "")) and not _NOT.search(words or "")


def _e(value: Any) -> str:
    return asks._e(value)


async def drafts(session: Any, email: str) -> list[tuple[QuoteAsk, Any]]:
    """Their costings made from Teams that are still theirs to send, newest
    first, each with its quote request."""
    from app.quoting import service as quote_service

    since = datetime.now(UTC) - WITHIN
    rows = (await session.scalars(
        select(QuoteAsk)
        .where(
            QuoteAsk.asked_to == email.lower(),
            QuoteAsk.state == asks.BUILT,
            QuoteAsk.quote_request_id.is_not(None),
            QuoteAsk.created_at >= since,
        )
        .order_by(QuoteAsk.built_at.desc().nulls_last())
    )).all()
    out: list[tuple[QuoteAsk, Any]] = []
    for row in rows:
        try:
            request = await quote_service.get(session, row.quote_request_id)
        except Exception:  # noqa: BLE001 - deleted since: not offered
            continue
        if request is not None and request.status.value in SENDABLE:
            out.append((row, request))
    return out


def pick(
    found: list[tuple[QuoteAsk, Any]], words: str, replied: set[str]
) -> tuple[QuoteAsk, Any] | None:
    """The costing meant: the one whose message they replied to, the one
    whose reference they wrote, or the only one."""
    for row, request in found:
        ids = {row.teams_message_id, (row.result or {}).get("done_message")}
        if replied & {i for i in ids if i}:
            return row, request
    low = (words or "").lower()
    named = [
        (row, request) for row, request in found
        if (request.reference or "") and request.reference.lower() in low
    ]
    if len(named) == 1:
        return named[0]
    return found[0] if len(found) == 1 else None


def _title(row: QuoteAsk) -> str:
    return ((row.task or {}).get("title") or row.item_id or "")[:120]


async def answer(
    w: ITSupportWorker, chat: Chat, user_id: Any, words: str, batch: list[dict[str, Any]]
) -> bool:
    """Their "send for approval": which costing, then send it (in the
    background: the check can take a minute). True when it was handled."""
    if w._factory is None or not asked_for(words):
        return False
    try:
        async with w._factory() as session:
            found = await drafts(session, chat.email)
    except Exception:  # noqa: BLE001 - the tables may not be there yet
        logger.debug("quote watch: no costings read for approval", exc_info=True)
        return False
    if not found:
        await w._say(
            chat,
            "I have no draft costing of yours from a quote here to send. Open it in Quote "
            "requests and send it from there.",
        )
        return True
    chosen = pick(found, words, asks.referenced(batch))
    if chosen is None:
        listing = "; ".join(
            f"<b>{_e(r.reference or '?')}</b> {_e(_title(a))}" for a, r in found[:6]
        )
        await w._say(
            chat,
            f"Which one? Reply <b>send</b> and its reference <b>for approval</b>: {listing}.",
        )
        return True
    row, request = chosen
    await w._say(
        chat,
        f"Sending <b>{_e(request.reference or _title(row))}</b> for approval. It's checked "
        "first, as on the page; I'll tell you when it's gone.",
    )
    w._spawn(send(w, chat, user_id, row.id, request.id), "quote-watch-approval")
    return True


async def send(
    w: ITSupportWorker, chat: Chat, user_id: Any, ask_id: uuid.UUID, request_id: uuid.UUID
) -> None:
    """Send it as the Send for approval button does, in their name; say how
    it went."""
    from app.itsupport import lookups as lookups_mod
    from app.quoting import router as quote_router
    from app.roles.service import global_role_keys

    assert w._factory is not None
    state = w._app.state
    link = f"{lookups_mod.link_base(w._settings)}/quote-requests/{request_id}"
    open_it = f'<a href="{_e(link)}">open costing</a>'
    try:
        async with w._factory() as session:
            user = await session.get(User, user_id)
            if user is None:
                await w._say(chat, "I can't find your account in the ERP, so it didn't go.")
                return
            roles = await global_role_keys(session, user.id)
            try:
                out = await quote_router.submit(
                    request_id,
                    user,
                    roles,
                    session,
                    state.quote_mailer,
                    state.zoho,
                    state.quote_drive,
                    getattr(state, "mail_reader", None),
                    getattr(state, "text_model", None),
                    state.win_rates,
                    payload=None,
                )
            except HTTPException as exc:
                await session.rollback()
                await w._say(
                    chat,
                    f"It didn't go: {_e(exc.detail)} Do that on the costing: {open_it}.",
                )
                return
            row = await session.get(QuoteAsk, ask_id)
            if row is not None:
                row.state = SUBMITTED
                row.result = {**(row.result or {}), "submitted_at": datetime.now(UTC).isoformat()}
            await session.commit()
    except Exception:  # noqa: BLE001 - told, never silent
        logger.exception("quote watch: sending costing %s for approval failed", request_id)
        await w._say(
            chat,
            "Something went wrong on my side, so it didn't go. Send it from the costing: "
            f"{open_it}.",
        )
        return
    reference = getattr(out, "reference", None) or ""
    await w._say(
        chat,
        f"Sent for approval: <b>{_e(reference)}</b>. The approvers have been told. {open_it}",
    )
    logger.info(
        "quote watch: costing %s sent for approval from Teams by %s", request_id, chat.email
    )
