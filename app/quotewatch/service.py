"""Quote watch: read the team's inboxes, sort each supplier mail, find the task.

**Read only.** Mailboxes are reached only through ``ReadOnlyMailbox``: no
mail is marked read, moved, flagged, answered or sent (the user,
2026-12-21: "no mails should have write option"). What is written is this
module's own rows.

**From now on, and looking back on request.** The loop reads each inbox from
its delta bookmark, starting when the watch was switched on. A look back
(:func:`backfill`) reads an earlier window for testing; its rows are marked
``backfill``. A trial (:func:`trial`) does the same and stores nothing.

**One mail, one row.** A supplier answering everybody on the RFQ lands in
several inboxes; the row is keyed by the internet message id and lists every
inbox it was found in. Mail from our own domains is not looked at, and a mail
that is not about an RFQ keeps no subject or file names.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.model import AgentModel
from app.core.mail import MailError
from app.intake.graph_mail import summarise_message
from app.models.quotewatch import QuoteMail, QuoteWatchSettings
from app.models.team import Team, TeamMembership
from app.models.user import User
from app.proposals.sharepoint import SharePointProposals
from app.quotewatch import classify, matching, offers
from app.quotewatch.mailbox import ReadOnlyMailbox

logger = logging.getLogger("hamdaz.quotewatch")

#: Kinds whose subject and file names are kept: answers about an RFQ.
ABOUT_RFQ: Final = (classify.QUOTE, classify.REGRET, classify.QUESTION, classify.REPLY)
#: Every kind but a quote, for the page's "Other mail".
OTHER: Final = "other"
#: How far back a look back may go.
MAX_BACKFILL_DAYS: Final = 14


class QuoteWatchError(Exception):
    """Something a super admin can be shown as it is."""


# ── settings and people ─────────────────────────────────────────────


async def get_settings(session: AsyncSession) -> QuoteWatchSettings:
    row = await session.get(QuoteWatchSettings, 1)
    if row is None:
        row = QuoteWatchSettings(id=1, watch_from=datetime.now(UTC), cursors={})
        session.add(row)
        await session.flush()
    return row


async def members(session: AsyncSession, team_slug: str) -> list[User]:
    """The team's active members with a mailbox: whose inboxes are read."""
    team = await session.scalar(select(Team).where(Team.slug == team_slug))
    if team is None:
        return []
    rows = await session.scalars(
        select(User)
        .join(TeamMembership, TeamMembership.user_id == User.id)
        .where(TeamMembership.team_id == team.id, User.is_active.is_(True))
        .order_by(User.display_name)
    )
    return [u for u in rows.unique().all() if u.email]


async def update_settings(
    session: AsyncSession, *, actor_id: Any, enabled: bool | None, use_model: bool | None,
    send_mode: str | None = None, send_people: list[str] | None = None,
    send_teams: list[str] | None = None,
) -> QuoteWatchSettings:
    """Switching on starts from now: the loop does not read what came before.
    Sending to the people quotes are for starts from now too: they are sent
    only quotes found after it (``owners_from``), never the backlog."""
    from app.quotewatch import delivery

    row = await get_settings(session)
    if enabled is not None and enabled != row.enabled:
        row.enabled = enabled
        if enabled:
            row.watch_from = datetime.now(UTC)
            row.cursors = {}
    if use_model is not None:
        row.use_model = use_model
    if send_mode is not None or send_people is not None or send_teams is not None:
        was = delivery.read(row)
        mode = send_mode if send_mode in delivery.MODES else was.mode
        owners_from = was.owners_from
        if mode in (delivery.OWNER, delivery.BOTH) and not was.to_owner:
            owners_from = datetime.now(UTC)
        row.delivery = {
            "mode": mode,
            "people": list(dict.fromkeys(send_people if send_people is not None else was.people)),
            "teams": list(dict.fromkeys(send_teams if send_teams is not None else was.teams)),
            "owners_from": owners_from.isoformat() if owners_from else None,
        }
    row.updated_by_id = actor_id
    return row


# ── one mail ────────────────────────────────────────────────────────


def message_key(summary: dict[str, Any], mailbox: str) -> str:
    return (summary.get("internet_message_id") or f"{mailbox}:{summary['graph_message_id']}")[:500]


async def _whole(
    box: ReadOnlyMailbox, mailbox: str, raw: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """The mail with its body, and its files' names. A delta entry has no
    body; a failure keeps what was given (the subject says a lot)."""
    full = raw
    if not (raw.get("body") or {}).get("content"):
        try:
            full = await box.message(mailbox, raw["id"])
        except MailError as exc:
            logger.warning("quote watch: could not read a mail in %s: %s", mailbox, exc)
    names: list[str] = []
    if full.get("hasAttachments"):
        try:
            names = await box.attachment_names(mailbox, raw["id"])
        except MailError as exc:
            logger.warning("quote watch: could not list a mail's files in %s: %s", mailbox, exc)
    return full, names


async def examine(
    session: AsyncSession,
    box: ReadOnlyMailbox,
    mailbox: str,
    raw: dict[str, Any],
    *,
    model: AgentModel | None,
    use_model: bool,
    sharepoint: SharePointProposals | None,
    threads: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Sort one mail and, for a quote, find its task: the row's columns, or
    None for a mail not looked at (ours, a draft, a deletion). ``threads``
    only in a trial (see ``matching.match``)."""
    if "@removed" in raw or raw.get("isDraft"):
        return None
    first = summarise_message(raw)
    if not first["sender_email"] or classify.is_own(first["sender_email"]):
        return None
    full, names = await _whole(box, mailbox, raw)
    summary = summarise_message(full)
    reading = await classify.classify(
        subject=summary["subject"], body=summary["body"], attachments=names,
        sender_email=summary["sender_email"], sender_name=summary["sender_name"],
        model=model, use_model=use_model,
    )
    about = reading.kind in ABOUT_RFQ
    key = message_key(summary, mailbox)
    columns: dict[str, Any] = {
        "message_key": key,
        "mailbox": mailbox,
        "graph_message_id": summary["graph_message_id"],
        "mailboxes": [mailbox],
        "conversation_id": summary["conversation_id"],
        "received_at": summary["received_at"],
        "sender_email": summary["sender_email"],
        "sender_name": summary["sender_name"],
        "subject": summary["subject"] if about else None,
        "attachment_names": names if about else [],
        "web_link": summary["web_link"] if about else None,
        "kind": reading.kind,
        "decided_by": reading.decided_by,
        "reason": (reading.reason + (f" [{reading.error}]" if reading.error else ""))[:1000],
        "confidence": reading.confidence,
        "supplier": (reading.supplier or "")[:200] or None,
        "quote_ref": (reading.quote_ref or "")[:120] or None,
        "refs": [],
        "candidates": [],
        "model_cost_usd": reading.model_cost_usd,
    }
    if reading.is_quote:
        try:
            found, refs = await matching.match(
                session, subject=summary["subject"], body=summary["body"], attachments=names,
                owners={mailbox.lower()}, conversation_id=summary["conversation_id"],
                received_at=summary["received_at"], message_key=key,
                sharepoint=sharepoint, model=model, use_model=use_model, threads=threads,
            )
        except Exception as exc:  # noqa: BLE001 - a quote is kept even when matching fails
            logger.exception("quote watch: matching failed")
            found, refs = matching.Match(verdict=matching.NOT_FOUND, error=f"{exc}"[:500]), []
        if threads is not None and found.item_id and summary["conversation_id"]:
            threads.setdefault(summary["conversation_id"], found.item_id)
        columns.update(
            refs=refs,
            matched_item_id=found.item_id,
            # How it was found; with no task, "unsure" or "not_found".
            match_method=found.method if found.item_id else found.verdict,
            match_score=found.score,
            match_reason=(found.reason + (f" [{found.error}]" if found.error else ""))[:1000],
            candidates=[c.as_dict() for c in found.candidates],
            task=found.task,
            owner_email=((found.task or {}).get("assignee_email") or None),
            model_cost_usd=reading.model_cost_usd + Decimal(str(found.model_cost_usd)),
        )
    return columns


async def _store(
    session: AsyncSession, columns: dict[str, Any], *, backfill: bool, notify: bool = True
) -> bool:
    # A quote for a found task, that somebody is told about, has its prices
    # read and checked next (app/quotewatch/offers.py).
    state = offers.PENDING if offers.should_read(columns, notify=notify) else None
    result = await session.execute(
        insert(QuoteMail).values(**columns, backfill=backfill, notify=notify, offer_state=state)
        .on_conflict_do_nothing(constraint="uq_quote_watch_mails_message")
    )
    return bool(result.rowcount)


async def _seen_in(
    session: AsyncSession, key: str, mailbox: str, *, notify: bool = False
) -> QuoteMail | None:
    """The mail, when it is stored already; this inbox is added to it.
    With ``notify``, a mail an earlier look back kept without telling anybody
    is now to be told about, and a quote for a found task gets its prices read."""
    row = await session.scalar(select(QuoteMail).where(QuoteMail.message_key == key))
    if row is None:
        return None
    if mailbox not in (row.mailboxes or []):
        row.mailboxes = [*(row.mailboxes or []), mailbox]
    if notify and not row.notify and row.teams_sent_at is None:
        row.notify = True
        wanted = {"kind": row.kind, "matched_item_id": row.matched_item_id}
        if row.offer_state is None and offers.should_read(wanted, notify=True):
            row.offer_state = offers.PENDING
    return row


# ── reading ─────────────────────────────────────────────────────────


@dataclass
class ReadReport:
    mailboxes: list[str] = field(default_factory=list)
    seen: int = 0
    stored: int = 0
    quotes: int = 0
    already: int = 0
    errors: list[str] = field(default_factory=list)
    model_cost_usd: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


async def _take(
    session: AsyncSession, box: ReadOnlyMailbox, mailbox: str, raw: dict[str, Any],
    report: ReadReport, *, model: AgentModel | None, use_model: bool,
    sharepoint: SharePointProposals | None, backfill: bool, notify: bool = True,
) -> None:
    report.seen += 1
    first = summarise_message(raw)
    outside = bool(first["sender_email"]) and not classify.is_own(first["sender_email"])
    kept = (await _seen_in(session, message_key(first, mailbox), mailbox, notify=notify)
            if outside else None)
    if kept is not None:
        report.already += 1
        # Counted as found: "found 5 quotes" means in the window looked at.
        report.quotes += kept.kind == classify.QUOTE
        return
    columns = await examine(
        session, box, mailbox, raw, model=model, use_model=use_model, sharepoint=sharepoint
    )
    if columns is None:
        return
    report.model_cost_usd += float(columns["model_cost_usd"])
    if await _store(session, columns, backfill=backfill, notify=notify):
        report.stored += 1
        report.quotes += columns["kind"] == classify.QUOTE
    else:
        report.already += 1


async def read_new(
    session: AsyncSession, *, box: ReadOnlyMailbox, model: AgentModel | None,
    sharepoint: SharePointProposals | None,
) -> ReadReport:
    """Each member's new inbox mail since their bookmark. The bookmark moves
    only after that inbox's rows are added (same transaction)."""
    row = await get_settings(session)
    people = await members(session, row.team_slug)
    report = ReadReport(mailboxes=[u.email.lower() for u in people])
    if row.watch_from is None:
        row.watch_from = datetime.now(UTC)
    cursors = dict(row.cursors or {})
    for mailbox in report.mailboxes:
        try:
            messages, cursor = await box.delta(
                mailbox, delta_link=cursors.get(mailbox), since=row.watch_from
            )
        except MailError as exc:
            report.errors.append(f"{mailbox}: {exc}")
            continue
        for raw in messages:
            await _take(session, box, mailbox, raw, report, model=model,
                        use_model=row.use_model, sharepoint=sharepoint, backfill=False)
        if cursor:
            cursors[mailbox] = cursor
        await session.flush()
    row.cursors = cursors
    row.last_read_at = datetime.now(UTC)
    row.last_error = "; ".join(report.errors)[:2000] or None
    if report.stored:
        logger.info("quote watch: %d new mail(s), %d quote(s)", report.stored, report.quotes)
    return report


async def backfill(
    session: AsyncSession, *, box: ReadOnlyMailbox, model: AgentModel | None,
    sharepoint: SharePointProposals | None, days: int, mailboxes: list[str] | None = None,
    notify: bool = False,
) -> ReadReport:
    """Look back ``days`` days in each member's inbox, for testing. The rows
    are kept (marked backfill); their quotes go to Teams only when ``notify``."""
    if not 1 <= days <= MAX_BACKFILL_DAYS:
        raise QuoteWatchError(f"Look back between 1 and {MAX_BACKFILL_DAYS} days.")
    row = await get_settings(session)
    people = [u.email.lower() for u in await members(session, row.team_slug)]
    wanted = [m for m in people if not mailboxes or m in {x.lower() for x in mailboxes}]
    report = ReadReport(mailboxes=wanted)
    since = datetime.now(UTC) - timedelta(days=days)
    for mailbox in wanted:
        try:
            messages = await box.since(mailbox, since=since)
        except MailError as exc:
            report.errors.append(f"{mailbox}: {exc}")
            continue
        # Oldest first: a thread's first quote is matched before its follow-ups.
        for raw in reversed(messages):
            await _take(session, box, mailbox, raw, report, model=model,
                        use_model=row.use_model, sharepoint=sharepoint, backfill=True,
                        notify=notify)
        await session.commit()
    return report


async def trial(
    session: AsyncSession, *, box: ReadOnlyMailbox, model: AgentModel | None,
    sharepoint: SharePointProposals | None, days: int, team_slug: str = "presales",
    use_model: bool = True, mailboxes: list[str] | None = None,
) -> list[dict[str, Any]]:
    """What a look back would find, stored nowhere: one dict per mail."""
    people = [u.email.lower() for u in await members(session, team_slug)]
    wanted = [m for m in people if not mailboxes or m in {x.lower() for x in mailboxes}]
    since = datetime.now(UTC) - timedelta(days=days)
    seen: dict[str, dict[str, Any]] = {}
    threads: dict[str, str] = {}
    for mailbox in wanted:
        for raw in reversed(await box.since(mailbox, since=since)):
            first = summarise_message(raw)
            key = message_key(first, mailbox)
            if key in seen:
                if mailbox not in seen[key]["mailboxes"]:
                    seen[key]["mailboxes"].append(mailbox)
                continue
            columns = await examine(
                session, box, mailbox, raw, model=model, use_model=use_model,
                sharepoint=sharepoint, threads=threads,
            )
            if columns is not None:
                seen[key] = columns
    return sorted(seen.values(), key=lambda c: c["received_at"] or datetime.min.replace(tzinfo=UTC))


async def recent(
    session: AsyncSession, *, kind: str | None = None, mailbox: str | None = None,
    limit: int = 100, offset: int = 0,
) -> list[QuoteMail]:
    query = select(QuoteMail)
    if kind == OTHER:
        query = query.where(QuoteMail.kind != classify.QUOTE)
    elif kind:
        query = query.where(QuoteMail.kind == kind)
    if mailbox:
        query = query.where(QuoteMail.mailboxes.any(mailbox.lower()))
    rows = await session.scalars(
        query.order_by(QuoteMail.received_at.desc().nulls_last())
        .limit(max(1, min(limit, 500))).offset(max(0, offset))
    )
    return list(rows.all())
