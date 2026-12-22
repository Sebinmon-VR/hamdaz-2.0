"""Each supplier quote found, in Teams, from IT Support.

Runs in the IT Support worker's background round (once a minute): that
worker holds the Teams sign-in and the one-machine lease, so only one process
anywhere sends.

* **Who gets it** is set on the page (``delivery.py``): the chosen people
  only (testing; the user, 2026-12-21: "as of now just send the result to my
  teams chat"), the person each quote is for, or both. Somebody who is not
  the person it is for is told whose it is, and whether that person got it.
* **One quote at a time, per person** (the user, 2026-12-22, after a look
  back sent sixteen at once: "it is showing many result at once … then only i
  can chat and create the quote"). A person's next quote goes only when the
  one they were shown is dealt with: its costing question answered, or
  "next". A notice with nothing to answer and nothing behind it holds nothing.
  Each message says how many wait.
* **Each quote once per person, ever** — the ``itsupport_sent`` ledger: a
  redeploy never repeats one.
* Only rows from the last ``FRESH``: nothing old is sent because a deploy
  found it unsent.
* **A quote for a found task, its prices read** (``offers``): the message
  also lists the quotes read for the same RFQ, checked and compared, and asks
  whether to make the costing (``asks``). It waits up to ``READ_WAIT`` for
  the reading. Anything else gets the plain notice.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import or_, select, update
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError

from app.itsupport import activity
from app.itsupport.graph import GraphError, NotConnectedError
from app.models.itsupport import ITSupportSent, ITSupportSettings
from app.models.quotewatch import QuoteAsk, QuoteMail, QuoteWatchSettings
from app.models.user import User
from app.quotewatch import asks, delivery, offers
from app.quotewatch.classify import QUOTE

if TYPE_CHECKING:
    from app.itsupport.worker import Chat, ITSupportWorker

logger = logging.getLogger("hamdaz.quotewatch.teams")

FRESH: Final = timedelta(days=2)
#: How long a found quote's message waits for its prices to be read, counted
#: from when it was last touched (a ticked check marks an older row too).
READ_WAIT: Final = timedelta(minutes=20)
#: A quote shown and not dealt with holds the next for this long at most.
HOLD: Final = timedelta(hours=24)
RETRY_SECONDS: Final = 600.0
KIND: Final = "quote_watch"
GULF: Final = ZoneInfo("Asia/Dubai")
CLOSED: Final = frozenset({"completed", "closed", "cancelled", "submitted"})

#: "next", "ok", "skip", "got it", "thanks", 👍: the notice was seen.
NEXT: Final = re.compile(
    r"^\s*(next(\s+(one|please|quote))?|show(\s+me)?(\s+the)?\s+next(\s+one)?|skip(\s+(it|this(\s+one)?))?"
    r"|ok(ay)?(\s+thanks?)?|done|seen|noted|got\s+it|thanks?(\s+you)?|👍)\s*[.!]*\s*$",
    re.I,
)

_chat_ids: dict[str, str] = {}
_failed_at: dict[str, float] = {}
_table_missing_logged = False
#: The round and a chat's "next" send through here, one at a time.
_sending = asyncio.Lock()


def _e(value: Any) -> str:
    return html.escape(str(value or ""))


def _first(name: str | None) -> str:
    """ "Haleema Sadiya" → "Haleema"; "nasrin@hamdaz.com" → "Nasrin"."""
    word = (name or "").split("@")[0].replace(".", " ").split()
    return word[0].capitalize() if word else ""


def supplier_name(row: QuoteMail) -> str:
    """The company: from their signature, Haiku, or else the bare domain."""
    return (row.supplier or "").strip() or (row.sender_email or "").rpartition("@")[2]


def supplier_person(row: QuoteMail) -> str:
    """The person who wrote, when the mail gives a real name ("Mohd Moin")."""
    person = (row.sender_name or "").strip()
    real = person and "@" not in person and " " in person
    return person if real and person.lower() not in supplier_name(row).lower() else ""


def _from_line(row: QuoteMail) -> str:
    """The first line: who the quote is from, as the mail itself shows it."""
    parts = [f"📄 <b>{_e(supplier_name(row))}</b>"]
    if supplier_person(row):
        parts.append(_e(supplier_person(row)))
    if row.sender_email:
        parts.append(_e(row.sender_email))
    return " · ".join(parts)


def _mail_line(row: QuoteMail, to: str | None) -> str:
    """When it came, its files, their reference, and the mail when it opens
    for the reader."""
    parts = []
    if row.received_at:
        parts.append(_e(row.received_at.astimezone(GULF).strftime("%d %b, %H:%M")))
    files = list(row.attachment_names or [])
    if files:
        more = f" +{len(files) - 3}" if len(files) > 3 else ""
        parts.append("📎 " + _e(", ".join(files[:3]) + more))
    if row.quote_ref:
        parts.append(f"their ref {_e(row.quote_ref)}")
    inboxes = {m.lower() for m in (row.mailboxes or [row.mailbox]) if m}
    if row.web_link and (to is None or to.lower() in inboxes):
        parts.append(f'<a href="{_e(row.web_link)}">open mail</a>')
    return " · ".join(parts)


def recipient(row: QuoteMail, *, names: dict[str, str]) -> tuple[str, str]:
    """Who the notice is for, as (email, name): the task's holder when the task
    was found, otherwise the person whose inbox it came to."""
    task = row.task or {}
    if row.matched_item_id and task.get("assignee_email"):
        email = str(task["assignee_email"]).lower()
        return email, str(task.get("assignee") or names.get(email) or _first(email))
    closest = next(iter(row.candidates or []), None) or {}
    email = (row.owner_email or (row.mailboxes or [row.mailbox or ""])[0] or "").lower()
    if not email and closest.get("assignee_email"):
        email = str(closest["assignee_email"]).lower()
    return email, names.get(email) or _first(email)


def _someone_else(row: QuoteMail, names: dict[str, str], to: str | None) -> bool:
    """The reader is not the person the quote is for (a chosen person)."""
    email, _ = recipient(row, names=names)
    return bool(to and email and to.lower() != email)


def no_costing(row: QuoteMail) -> str | None:
    """Why a quote for a found task comes without the costing question."""
    if not row.matched_item_id:
        return None
    state = getattr(row, "offer_state", None)
    if state == offers.UNREADABLE:
        error = row.offer_error or ""
        why = ("I couldn't open its files" if error.startswith("Graph") or not error
               else f"I couldn't read them: {_e(error[:120])}")
        return f"Prices: {why}, so there's no costing to offer."
    if state == offers.READ:
        return "Prices: none found in the mail or its files, so there's no costing to offer."
    if state == offers.PENDING:
        return "Prices: not read yet, so there's no costing to offer."
    return None


def message(row: QuoteMail, *, names: dict[str, str], to: str | None = None,
            prices: list[str] | None = None, waiting: int = 0, asking: bool = False,
            owner_told: bool = False, owner_left_out: bool = False,
            task_question: str | None = None, again: bool = False) -> str:
    """What the reader gets, in blocks: the supplier's mail (who, subject,
    when, files), the task, the prices and question when there are any, then
    the queue and whose quote it is. ``to`` is who actually gets it: somebody
    other than the person it is for gets no greeting, a note saying whether
    that person was sent it too (``owner_told``), and the mail link only when
    it opens for them."""
    task = row.task or {}
    email, name = recipient(row, names=names)
    testing = _someone_else(row, names, to)
    greet = _first(email) or _first(name)
    head = []
    if again:
        head.append("Here are its prices.")
    elif greet and not testing:
        head.append(f"Hi {_e(greet)}, a supplier quote has come in.")
    head += [_from_line(row), f"<b>{_e((row.subject or '(no subject)')[:200])}</b>"]
    if mail := _mail_line(row, to):
        head.append(mail)
    blocks: list[list[str]] = [head]
    if row.matched_item_id and task:
        title = _e((task.get("title") or "")[:160])
        whose = f"{_e(name)}'s task" if testing else "Your task"
        line = f"{whose}: <b>{title}</b>"
        status = str(task.get("status") or "")
        if status.lower() in CLOSED:
            line += f" · <i>marked {_e(status)}</i>"
        if task.get("url"):
            line += f' · <a href="{_e(task["url"])}">open task</a>'
        task_block = [line]
    else:
        closest = next(iter(row.candidates or []), None)
        if closest:
            whose = closest.get("assignee")
            mine = not whose or _first(whose) in {_first(name), greet}
            owner = ("your" if not testing else f"{_e(name)}'s") if mine else f"{_e(whose)}'s"
            title = _e((closest.get("title") or "")[:160])
            status = str(closest.get("status") or "")
            done = f" (marked {_e(status)})" if status.lower() in CLOSED else ""
            check = "." if task_question else ": please check."
            task_block = [f"Task: not sure. It may be {owner} task <b>{title}</b>{done}{check}"]
        else:
            task_block = ["Task: I couldn't tell which."]
        where = f"{_e(name)}'s inbox" if testing else "your inbox"
        task_block[0] += f" It came to {where}."
    if not prices and (why := no_costing(row)):
        task_block.append(why)
    blocks.append(task_block)
    if prices:
        blocks.append(prices)
    elif task_question:
        blocks.append([task_question])
    foot = []
    if waiting:
        more = f"{waiting} more quote{'s' if waiting != 1 else ''} waiting."
        foot.append(f"{more} Answer this one, or reply <b>next</b> to skip it." if asking
                    else f"{more} Reply <b>next</b> for the next one.")
    if testing:
        if owner_told:
            told = f"A copy: {_e(name)} gets this too."
        elif owner_left_out:
            told = f"{_e(name)} is not sent quotes: managers and super users aren't."
        else:
            told = f"Only the chosen people get this; {_e(name)} is not told."
        foot.append(told + (" A costing you make goes in your name." if asking else ""))
    if foot:
        blocks.append([f"<i>{line}</i>" for line in foot])
    return "<br><br>".join("<br>".join(block) for block in blocks if block)


async def _chat_id(w: ITSupportWorker, email: str) -> str:
    if email in _chat_ids:
        return _chat_ids[email]
    person = await w._graph.user(email)
    chat_id = await w._graph.chat_with(w.me_id or "", str(person["id"]))
    _chat_ids[email] = chat_id
    return chat_id


# ── one at a time, per person ───────────────────────────────────────

#: The ledger is read this far back: a quote's life (FRESH) and its hold.
LEDGER_SPAN: Final = FRESH + HOLD + timedelta(days=1)


def _ready(now: datetime) -> tuple[Any, ...]:
    """Found, to be told, recent, and not still being read."""
    return (
        QuoteMail.kind == QUOTE, QuoteMail.notify.is_(True),
        QuoteMail.created_at >= now - FRESH,
        # Its prices still being read: it waits for them (the costing
        # question needs them), but not for ever.
        or_(QuoteMail.offer_state.is_distinct_from(offers.PENDING),
            QuoteMail.updated_at < now - READ_WAIT),
    )


async def heard_by_it_support(session: Any) -> set[str]:
    """Whose chats IT Support reads (its people, on the IT Support agent page)."""
    row = await session.get(ITSupportSettings, 1)
    return {str(p.get("email") or "").lower() for p in (row.people or [])} if row else set()


async def _ledger(session: Any, now: datetime) -> delivery.Sent:
    """Who was sent which quote, and who dealt with it, from the ledger."""
    rows = (await session.execute(
        select(ITSupportSent.key, ITSupportSent.email, ITSupportSent.sent_at)
        .where(ITSupportSent.kind == KIND, ITSupportSent.sent_at >= now - LEDGER_SPAN)
    )).all()
    return delivery.Sent.of([(r[0], r[1], r[2]) for r in rows])


def _sent_key(row_id: Any, email: str) -> str:
    return f"{delivery.SENT}{row_id}:{email.lower()}"


def _done_key(row_id: Any, email: str) -> str:
    return f"{delivery.DONE}{row_id}:{email.lower()}"


async def _mark_dealt_with(w: ITSupportWorker, row_id: Any, email: str) -> None:
    await w._sent.mark(_done_key(row_id, email), email=email.lower(), kind=KIND,
                       detail={"mail": str(row_id)})


async def holding(w: ITSupportWorker, email: str) -> str | None:
    """The quote this person was shown and has not dealt with, if any."""
    assert w._factory is not None
    now = datetime.now(UTC)
    async with w._factory() as session:
        sent = await _ledger(session, now)
    return sent.holding(email.lower(), since=now - HOLD)


async def settle(w: ITSupportWorker, email: str) -> None:
    """The quote they were shown is dealt with: their next one may go."""
    if w._factory is None:
        return
    row_id = await holding(w, email)
    if row_id is not None:
        await _mark_dealt_with(w, row_id, email)


async def next_please(w: ITSupportWorker, chat: Chat, words: str) -> bool:
    """ "next" (or "ok", "got it") to a notice that holds their queue: their
    next quote goes. True when it was that; False leaves the words to the chat."""
    if w._factory is None or not NEXT.match(words or ""):
        return False
    try:
        row_id = await holding(w, chat.email)
    except SQLAlchemyError:
        return False
    if row_id is None:
        return False
    await _mark_dealt_with(w, row_id, chat.email)
    if not await send_pending(w, only=chat.email):
        await w._say(chat, "That was the last one. I'll message you when the next quote comes in.")
    return True


async def send_pending(w: ITSupportWorker, *, only: str | None = None) -> bool:
    """Each person's next quote, unless the one they were shown before is
    still waiting on them; ``only`` for just this person's. True when one was
    sent."""
    if w._factory is None or not w.me_id:
        return False
    async with _sending:
        try:
            # A task confirmed in Teams: its costing question, once read.
            await asks.follow_up(w)
        except (GraphError, httpx.HTTPError, SQLAlchemyError):
            logger.warning("quote watch: a confirmed quote's question could not go", exc_info=True)
        return await _send_round(w, only=(only or "").lower() or None)


async def _send_round(w: ITSupportWorker, *, only: str | None) -> bool:
    global _table_missing_logged
    assert w._factory is not None
    now = datetime.now(UTC)
    try:
        async with w._factory() as session:
            config = await session.get(QuoteWatchSettings, 1)
            if config is None:
                return False
            how = delivery.read(config)
            chosen = await delivery.chosen_emails(session, how) if how.to_chosen else []
            skip = await delivery.left_out(session, config.team_slug) if how.to_owner else set()
            rows = list((await session.scalars(
                select(QuoteMail).where(*_ready(now))
                .order_by(QuoteMail.received_at.asc().nulls_last()).limit(300)
            )).all())
            if not rows:
                return False
            sent = await _ledger(session, now)
            people = (await session.scalars(select(User).where(User.email.is_not(None)))).all()
            names = {u.email.lower(): (u.display_name or u.email) for u in people}
            heard = await heard_by_it_support(session)
    except ProgrammingError:
        # A table or column is not there yet: a migration has not been run.
        if not _table_missing_logged:
            logger.warning("quote watch: the database is behind the code (a migration not run)")
            _table_missing_logged = True
        return False
    # Each person's queue, oldest first: the quotes going to them not sent yet.
    queues: dict[str, list[tuple[QuoteMail, bool, bool]]] = {}
    for row in rows:
        owner, _ = recipient(row, names=names)
        to = delivery.recipients(row, how, chosen=chosen, owner=owner, skip=skip)
        owner_told = bool(owner) and owner in to
        left_out = bool(owner) and owner in skip
        for person in to:
            # Somebody IT Support doesn't read could never answer: they get
            # nothing until they are added on the IT Support agent page.
            if heard and person not in heard:
                continue
            if (str(row.id), person) not in sent.sent:
                queues.setdefault(person, []).append((row, owner_told, left_out))
    any_sent = False
    for person, queue in queues.items():
        if only is not None and person != only:
            continue
        if sent.holding(person, since=now - HOLD) is not None:
            continue
        if time.monotonic() - _failed_at.get(person, -RETRY_SECONDS) < RETRY_SECONDS:
            continue
        row, owner_told, left_out = queue[0]
        any_sent |= await _send(w, row, target=person, names=names, waiting=len(queue) - 1,
                                owner_told=owner_told, owner_left_out=left_out)
    return any_sent


async def _send(w: ITSupportWorker, row: QuoteMail, *, target: str, names: dict[str, str],
                waiting: int = 0, owner_told: bool = False, owner_left_out: bool = False) -> bool:
    """False when Teams refused: it waits for the retry."""
    assert w._factory is not None
    key = _sent_key(row.id, target)
    asked = False
    if not await w._sent.seen(key):
        try:
            # A found task with prices read: the message asks about the
            # costing too (asks.py). Otherwise the plain notice.
            if row.matched_item_id is None:
                # Not certain which task: asked for it, and whether to cost it.
                asked = await asks.ask_task(w, row, target=target, names=names, waiting=waiting,
                                            owner_told=owner_told, owner_left_out=owner_left_out)
            else:
                asked = (row.offer_state == offers.READ
                         and await asks.ask(w, row, target=target, names=names, waiting=waiting,
                                            owner_told=owner_told, owner_left_out=owner_left_out))
            if not asked:
                await w._graph.send(await _chat_id(w, target),
                                    message(row, names=names, to=target, waiting=waiting,
                                            owner_told=owner_told, owner_left_out=owner_left_out))
                # A question they left unanswered (the hold ran out) no
                # longer takes their "ok": it waits for its task's next quote.
                async with w._factory() as session:
                    await session.execute(
                        update(QuoteAsk)
                        .where(QuoteAsk.asked_to == target, QuoteAsk.state.in_(asks.OPEN))
                        .values(state=asks.WAITING))
                    await session.commit()
        except NotConnectedError:
            raise
        except (GraphError, httpx.HTTPError, KeyError, SQLAlchemyError) as exc:
            _failed_at[target] = time.monotonic()
            _chat_ids.pop(target, None)
            logger.warning("quote watch: Teams message for %s to %s could not be sent: %s",
                           row.id, target, exc)
            return False
        _failed_at.pop(target, None)
        detail = {"key": key, "mail": str(row.id), "supplier": row.supplier,
                  "task": row.matched_item_id, "owner": row.owner_email}
        await w._sent.mark(key, email=target, kind=KIND, detail=detail)
        await activity.record(w._factory, email=target, kind=activity.SENT,
                              summary=f"{KIND}: quote from {row.supplier}"[:200], detail=detail)
        logger.info("quote watch: quote %s sent to %s (%d waiting)", row.id, target, waiting)
    async with w._factory() as session:
        stored = await session.get(QuoteMail, row.id)
        if stored is not None:
            stored.teams_sent_at = stored.teams_sent_at or datetime.now(UTC)
            told = [p for p in (stored.teams_to or "").split(",") if p]
            if target not in told and len(",".join([*told, target])) <= 320:
                stored.teams_to = ",".join([*told, target])
            await session.commit()
    # A notice with no question and nothing behind it holds nothing: their
    # next quote goes when it comes.
    if not asked and waiting == 0:
        await _mark_dealt_with(w, row.id, target)
    return True
