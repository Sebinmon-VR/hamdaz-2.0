"""Each supplier quote found, in Teams, from IT Support.

Runs in the IT Support worker's background round (once a minute): that
worker holds the Teams sign-in and the one-machine lease, so only one process
anywhere sends.

* **To one person while testing** (the user, 2026-12-21: "as of now just send
  the result to my teams chat"): ``QuoteWatchSettings.send_to``. The message
  says whose task it is and who it would go to; that person is not told.
  ``TEST_ONLY`` is the switch, in code.
* **Each quote once, ever** — the ``itsupport_sent`` ledger and the row's own
  ``teams_sent_at``: a redeploy never repeats one.
* Only rows from the last ``FRESH``: nothing old is sent because a deploy
  found it unsent. A few per round, oldest first, so a look back does not
  arrive as one burst.
* **A quote for a found task, its prices read** (``offers``): the notice also
  lists every quote read for the task, checked and compared, and asks whether
  to make the costing (``asks``); it waits up to ``READ_WAIT`` for the
  reading. Anything else gets the plain notice.
"""

from __future__ import annotations

import html
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import or_, select
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError

from app.itsupport import activity
from app.itsupport.graph import GraphError, NotConnectedError
from app.models.quotewatch import QuoteMail, QuoteWatchSettings
from app.models.user import User
from app.quotewatch import asks, offers
from app.quotewatch.classify import QUOTE

if TYPE_CHECKING:
    from app.itsupport.worker import ITSupportWorker

logger = logging.getLogger("hamdaz.quotewatch.teams")

#: While True, every message goes to ``send_to`` and nobody else.
TEST_ONLY: Final = True
FRESH: Final = timedelta(days=2)
#: How long a found quote's notice waits for its prices to be read.
READ_WAIT: Final = timedelta(minutes=20)
PER_ROUND: Final = 8
RETRY_SECONDS: Final = 600.0
KIND: Final = "quote_watch"
GULF: Final = ZoneInfo("Asia/Dubai")

_chat_ids: dict[str, str] = {}
_failed_at: dict[str, float] = {}
_table_missing_logged = False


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


def message(row: QuoteMail, *, names: dict[str, str], to: str | None = None,
            test_line: bool = True) -> str:
    """The notice the team member reads: a quote from this supplier has come,
    for this task. ``to`` is who actually gets it (the tester while
    ``TEST_ONLY``): the mail link is left out when it would not open for them.
    ``test_line`` False leaves the test note to the caller (the costing ask)."""
    task = row.task or {}
    email, name = recipient(row, names=names)
    # The name in their address is the one they go by ("vishnu@", not "Sri Vishnu").
    greet = _first(email) or _first(name)
    hi = f"Hi {_e(greet)}, their" if greet else "Their"
    # The supplier's mail first, as it came in: who sent it, the subject.
    lines: list[str] = [_from_line(row), f"Subject: {_e((row.subject or '')[:200])}"]
    if row.matched_item_id and task:
        title = _e((task.get("title") or "")[:160])
        link = f' · <a href="{_e(task["url"])}">open task</a>' if task.get("url") else ""
        lines.append(f"{hi} quote has come in for your task <b>{title}</b>{link}")
        status = str(task.get("status") or "")
        if status.lower() in {"completed", "closed", "cancelled", "submitted"}:
            lines.append(f"<i>The task is marked {_e(status)}.</i>")
        if getattr(row, "offer_state", None) == offers.UNREADABLE:
            why = _e((row.offer_error or "")[:160])
            lines.append(f"I couldn't read prices from it{': ' + why if why else ''}, "
                         "so there's no costing to offer.")
    else:
        closest = next(iter(row.candidates or []), None)
        lines.append(f"{hi} quote has come in, "
                     + ("but I'm not sure which task it's for." if closest
                        else "but I couldn't tell which task it's for."))
        if closest:
            whose = closest.get("assignee")
            mine = not whose or _first(whose) in {_first(name), greet}
            owner = "your task" if mine else f"{_e(whose)}'s task"
            title = _e((closest.get("title") or "")[:160])
            lines.append(f"It may be for {owner} <b>{title}</b>: please check.")
    extra = []
    files = list(row.attachment_names or [])
    if files:
        more = f" +{len(files) - 4}" if len(files) > 4 else ""
        extra.append("📎 " + _e(", ".join(files[:4]) + more))
    if row.quote_ref:
        extra.append(f"their ref {_e(row.quote_ref)}")
    if row.received_at:
        extra.append(_e(row.received_at.astimezone(GULF).strftime("%d %b, %H:%M")))
    inboxes = {m.lower() for m in (row.mailboxes or [row.mailbox]) if m}
    if row.web_link and (to is None or to.lower() in inboxes):
        extra.append(f'<a href="{_e(row.web_link)}">open mail</a>')
    if extra:
        lines.append(" · ".join(extra))
    if test_line and TEST_ONLY and to and email and to.lower() != email:
        lines.append(f"<i>Test: only you get this for now; it would go to {_e(name)}.</i>")
    return "<br>".join(lines)


async def _chat_id(w: ITSupportWorker, email: str) -> str:
    if email in _chat_ids:
        return _chat_ids[email]
    person = await w._graph.user(email)
    chat_id = await w._graph.chat_with(w.me_id or "", str(person["id"]))
    _chat_ids[email] = chat_id
    return chat_id


async def send_pending(w: ITSupportWorker) -> None:
    """The quotes found and not yet sent, a few at a time, to ``send_to``."""
    global _table_missing_logged
    if w._factory is None or not w.me_id:
        return
    now = datetime.now(UTC)
    try:
        async with w._factory() as session:
            config = await session.get(QuoteWatchSettings, 1)
            target = (config.send_to if config else "").strip().lower()
            if not target:
                return
            rows = list((await session.scalars(
                select(QuoteMail)
                .where(QuoteMail.kind == QUOTE, QuoteMail.notify.is_(True),
                       QuoteMail.teams_sent_at.is_(None),
                       QuoteMail.created_at >= now - FRESH,
                       # Its prices still being read: it waits for them (the
                       # costing question needs them), but not for ever.
                       or_(QuoteMail.offer_state.is_distinct_from(offers.PENDING),
                           QuoteMail.created_at < now - READ_WAIT))
                .order_by(QuoteMail.received_at.asc().nulls_last())
                .limit(PER_ROUND)
            )).all())
            if not rows:
                return
            people = (await session.scalars(select(User).where(User.email.is_not(None)))).all()
            names = {u.email.lower(): (u.display_name or u.email) for u in people}
    except ProgrammingError:
        # The tables are not there yet: the migration has not been run.
        if not _table_missing_logged:
            logger.warning("quote watch: its tables are missing (migration b5d8e2f4a1c7 not run)")
            _table_missing_logged = True
        return
    if time.monotonic() - _failed_at.get(target, -RETRY_SECONDS) < RETRY_SECONDS:
        return
    for row in rows:
        if not await _send(w, row, target=target, names=names):
            break


async def _send(w: ITSupportWorker, row: QuoteMail, *, target: str, names: dict[str, str]) -> bool:
    """False when Teams refused: the rest wait for the retry."""
    key = f"quote-watch:{row.id}"
    if not await w._sent.seen(key):
        try:
            # A found task with prices read: the notice asks about the
            # costing too (asks.py). Otherwise the plain notice.
            offered = (row.matched_item_id is not None and row.offer_state == offers.READ
                       and await asks.ask(w, row, target=target, names=names))
            if not offered:
                await w._graph.send(await _chat_id(w, target), message(row, names=names, to=target))
        except NotConnectedError:
            raise
        except (GraphError, httpx.HTTPError, KeyError, SQLAlchemyError) as exc:
            _failed_at[target] = time.monotonic()
            _chat_ids.pop(target, None)
            logger.warning("quote watch: Teams message for %s could not be sent: %s", row.id, exc)
            return False
        _failed_at.pop(target, None)
        detail = {"key": key, "mail": str(row.id), "supplier": row.supplier,
                  "task": row.matched_item_id, "owner": row.owner_email}
        await w._sent.mark(key, email=target, kind=KIND, detail=detail)
        await activity.record(w._factory, email=target, kind=activity.SENT,
                              summary=f"{KIND}: quote from {row.supplier}"[:200], detail=detail)
        logger.info("quote watch: quote %s sent to %s", row.id, target)
    async with w._factory() as session:
        stored = await session.get(QuoteMail, row.id)
        if stored is not None and stored.teams_sent_at is None:
            stored.teams_sent_at = datetime.now(UTC)
            stored.teams_to = target
            await session.commit()
    return True
