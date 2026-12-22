"""Quote watch, for super admins: on or off, a look back, what was found.

The page is Admin > Quote watch; the results go to Teams, to whoever the
page says (``app.quotewatch.delivery``). Read only towards the mailboxes (see
``app.quotewatch.mailbox``).
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.db import get_session, get_session_factory
from app.mailwatch.router import SuperAdmin
from app.models.itsupport import ITSupportSent
from app.models.quotewatch import QuoteAsk, QuoteMail
from app.models.team import Team
from app.models.user import User
from app.quotewatch import delivery, offers, service, teams
from app.quotewatch.mailbox import ReadOnlyMailbox

logger = logging.getLogger("hamdaz.quotewatch")

router = APIRouter(prefix="/quote-watch", tags=["quote watch"])

Session = Annotated[AsyncSession, Depends(get_session)]
Factory = Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)]


class LookBackState(BaseModel):
    """The last look back on this server: running, or what it found."""

    running: bool
    days: int
    mailboxes: list[str]
    notify: bool
    started_at: datetime
    finished_at: datetime | None = None
    seen: int = 0
    stored: int = 0
    quotes: int = 0
    already: int = 0
    errors: list[str] = Field(default_factory=list)
    model_cost_usd: float = 0.0
    #: Quotes for a found task whose prices were read and checked after.
    priced: int = 0
    failed: str | None = None


#: One look back at a time, per server process.
_look_back_state: LookBackState | None = None


class PersonOut(BaseModel):
    email: str
    name: str


class TeamOut(BaseModel):
    slug: str
    name: str


class DeliveryOut(BaseModel):
    """Who gets each quote in Teams (app/quotewatch/delivery.py)."""

    mode: Literal["chosen", "owner", "both"]
    people: list[PersonOut] = Field(default_factory=list)
    teams: list[TeamOut] = Field(default_factory=list)
    #: Owners get only quotes found after this.
    owners_from: datetime | None = None
    #: The team's members who get the quotes for their own tasks ("Each
    #: person"), and the ones who don't: its manager, managers, super users.
    owners: list[PersonOut] = Field(default_factory=list)
    left_out: list[PersonOut] = Field(default_factory=list)
    #: Who would get quotes but whose chat IT Support doesn't read (not in its
    #: people, on the IT Support agent page): sent nothing until added.
    unheard: list[PersonOut] = Field(default_factory=list)


class SettingsOut(BaseModel):
    enabled: bool
    use_model: bool
    team_slug: str
    send_to: str
    watch_from: datetime | None
    last_read_at: datetime | None
    last_error: str | None
    #: Whose inboxes are read.
    mailboxes: list[str]
    #: The same people with their names, for the page.
    members: list[PersonOut] = Field(default_factory=list)
    #: Who gets the Teams messages now, by name.
    send_to_name: str | None = None
    #: Only the chosen people get the quotes (testing).
    test_only: bool = True
    delivery: DeliveryOut | None = None
    #: To choose from: every active person, and the teams.
    people_options: list[PersonOut] = Field(default_factory=list)
    team_options: list[TeamOut] = Field(default_factory=list)
    #: Whose IT Support chats the page shows: everybody sent a quote, and
    #: everybody the setting sends them to now.
    chat_people: list[PersonOut] = Field(default_factory=list)
    #: How many mails of each kind are kept.
    counts: dict[str, int]
    look_back: LookBackState | None
    max_look_back_days: int


class SettingsIn(BaseModel):
    enabled: bool | None = None
    use_model: bool | None = None
    #: Who gets each quote: the chosen people, the person it is for, or both.
    send_mode: Literal["chosen", "owner", "both"] | None = None
    #: The chosen people (emails) and teams (slugs); given, they replace the list.
    send_people: list[str] | None = Field(default=None, max_length=50)
    send_teams: list[str] | None = Field(default=None, max_length=20)


class LookBackIn(BaseModel):
    days: int = Field(ge=1, le=service.MAX_BACKFILL_DAYS)
    #: Only these inboxes; all the team's when empty.
    mailboxes: list[str] = Field(default_factory=list, max_length=20)
    #: Send the quotes found to Teams too. Off: kept and shown here only.
    notify: bool = False


class CandidateOut(BaseModel):
    title: str | None
    assignee: str | None
    status: str | None
    score: float | None
    why: str | None


class OfferRowOut(BaseModel):
    description: str | None
    part_number: str | None
    quantity: float | None
    unit_price: float | None
    line_total: float | None


class OfferOut(BaseModel):
    """One priced file read from a quote, and its check."""

    file_name: str | None
    supplier_name: str | None
    quote_number: str | None
    currency: str | None
    before_tax: str | None
    tax: float | None
    quoted_total: float | None
    rows: int
    #: ok (a second reading agrees), check (something differs), unchecked.
    verdict: str
    problems: list[str]
    second_reading: bool
    items: list[OfferRowOut]


class CostingOut(BaseModel):
    """The latest costing question asked in Teams for the mail's task."""

    state: str
    asked_to: str
    asked_at: datetime
    options: int
    choice: int | None
    supplier: str | None
    margin_percent: float | None
    reference: str | None
    quote_request_id: uuid.UUID | None
    error: str | None


class MailOut(BaseModel):
    id: uuid.UUID
    received_at: datetime | None
    mailboxes: list[str]
    sender_email: str | None
    sender_name: str | None
    supplier: str | None
    subject: str | None
    attachment_names: list[str]
    web_link: str | None
    kind: str
    decided_by: str
    reason: str | None
    confidence: float | None
    quote_ref: str | None
    refs: list[str]
    matched_item_id: str | None
    match_method: str | None
    match_score: float | None
    match_reason: str | None
    task_title: str | None
    task_url: str | None
    task_assignee: str | None
    task_status: str | None
    candidates: list[CandidateOut]
    owner_email: str | None
    model_cost_usd: float
    backfill: bool
    notify: bool
    teams_sent_at: datetime | None
    teams_to: str | None
    #: Its prices: pending, read or unreadable (empty when not read for them).
    offer_state: str | None = None
    offer_error: str | None = None
    offers: list[OfferOut] = Field(default_factory=list)
    costing: CostingOut | None = None


#: The page says this, not "server error", until the migration is run.
NOT_MIGRATED = (
    "The quote watch's tables are not up to date in the database: a migration has to be run "
    "(the newest is e8b3c6f1a2d4)."
)


async def _out(session: AsyncSession) -> SettingsOut:
    try:
        return await _settings_out(session)
    except ProgrammingError as exc:
        await session.rollback()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, NOT_MIGRATED) from exc


async def _settings_out(session: AsyncSession) -> SettingsOut:
    row = await service.get_settings(session)
    people = await service.members(session, row.team_slug)
    counts = dict((await session.execute(
        select(QuoteMail.kind, func.count()).group_by(QuoteMail.kind)
    )).all())
    everyone = (await session.scalars(
        select(User).where(User.is_active.is_(True), User.email.is_not(None))
        .order_by(User.display_name)
    )).all()
    name_of = {u.email.lower(): (u.display_name or u.email) for u in everyone}
    all_teams = (await session.scalars(
        select(Team).where(Team.archived_at.is_(None)).order_by(Team.name)
    )).all()
    team_name = {t.slug: t.name for t in all_teams}
    how = delivery.read(row)
    chosen = await delivery.chosen_emails(session, how) if how.to_chosen else []
    skip = await delivery.left_out(session, row.team_slug)
    team = [u.email.lower() for u in people]
    owners = [e for e in team if e not in skip]
    # Whose chats IT Support reads: anybody else is sent nothing (teams.py).
    heard = await teams.heard_by_it_support(session)
    told = [*chosen, *(owners if how.to_owner else [])]
    unheard = [e for e in dict.fromkeys(told) if heard and e not in heard]
    were_sent = (await session.scalars(
        select(ITSupportSent.email).where(ITSupportSent.kind == teams.KIND).distinct()
    )).all()
    chat_people = sorted(
        {str(e).lower() for e in were_sent if e} | {e for e in told if not heard or e in heard},
        key=lambda e: name_of.get(e, e).lower())
    first = how.people[0] if how.people else ""
    return SettingsOut(
        enabled=row.enabled, use_model=row.use_model, team_slug=row.team_slug,
        send_to=first or row.send_to, watch_from=row.watch_from, last_read_at=row.last_read_at,
        last_error=row.last_error, mailboxes=[u.email.lower() for u in people],
        members=[PersonOut(email=u.email.lower(), name=u.display_name or u.email) for u in people],
        send_to_name=name_of.get(first) if first else None,
        test_only=how.mode == delivery.CHOSEN,
        delivery=DeliveryOut(
            mode=how.mode,
            people=[PersonOut(email=e, name=name_of.get(e, e)) for e in how.people],
            teams=[TeamOut(slug=t, name=team_name.get(t, t)) for t in how.teams],
            owners_from=how.owners_from,
            owners=[PersonOut(email=e, name=name_of.get(e, e)) for e in owners],
            left_out=[PersonOut(email=e, name=name_of.get(e, e)) for e in team if e in skip],
            unheard=[PersonOut(email=e, name=name_of.get(e, e)) for e in unheard],
        ),
        people_options=[PersonOut(email=e, name=n) for e, n in name_of.items()],
        team_options=[TeamOut(slug=t.slug, name=t.name) for t in all_teams],
        chat_people=[PersonOut(email=e, name=name_of.get(e, e)) for e in chat_people],
        counts={str(k): int(v) for k, v in counts.items()},
        look_back=_look_back_state, max_look_back_days=service.MAX_BACKFILL_DAYS,
    )


@router.get("", response_model=SettingsOut, summary="The quote watch's settings")
async def read(admin: SuperAdmin, session: Session) -> SettingsOut:
    out = await _out(session)
    await session.commit()
    return out


@router.patch("", response_model=SettingsOut,
              summary="Switch it on or off; who gets the quotes")
async def change(body: SettingsIn, admin: SuperAdmin, session: Session) -> SettingsOut:
    people = teams_in = None
    if body.send_people is not None:
        people = [e.strip().lower() for e in body.send_people if e.strip()]
        known = set((await session.scalars(
            select(func.lower(User.email))
            .where(func.lower(User.email).in_(people), User.is_active.is_(True))
        )).all())
        if missing := [e for e in people if e not in known]:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                f"No active person with the address {', '.join(missing)}.")
    if body.send_teams is not None:
        teams_in = [t.strip() for t in body.send_teams if t.strip()]
        known = set((await session.scalars(
            select(Team.slug).where(Team.slug.in_(teams_in), Team.archived_at.is_(None))
        )).all())
        if missing := [t for t in teams_in if t not in known]:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                f"No team {', '.join(missing)}.")
    try:
        await service.update_settings(
            session, actor_id=admin.id, enabled=body.enabled, use_model=body.use_model,
            send_mode=body.send_mode, send_people=people, send_teams=teams_in,
        )
        await session.commit()
    except ProgrammingError as exc:
        await session.rollback()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, NOT_MIGRATED) from exc
    return await _out(session)


async def _look_back(
    request_state: Any, factory: async_sessionmaker[AsyncSession], sharepoint: Any,
    state: LookBackState,
) -> None:
    async with factory() as session:
        try:
            report = await service.backfill(
                session, box=ReadOnlyMailbox(request_state.mail_reader),
                model=getattr(request_state, "agent_model", None), sharepoint=sharepoint,
                days=state.days, mailboxes=state.mailboxes, notify=state.notify,
            )
            await session.commit()
            for name, value in report.as_dict().items():
                if name in LookBackState.model_fields and name != "mailboxes":
                    setattr(state, name, value)
            if state.notify:
                # Their prices read and checked now, so the Teams round that
                # sends them can ask about a costing (app/quotewatch/asks.py).
                state.priced = await offers.read_pending(
                    factory, box=ReadOnlyMailbox(request_state.mail_reader),
                    extractor=request_state.quote_extractor,
                    model=getattr(request_state, "text_model", None),
                    settings=get_settings(), limit=offers.LOOK_BACK_LIMIT,
                )
            logger.info("quote watch look back (%d days): %s", state.days, report.as_dict())
        except Exception as exc:  # noqa: BLE001 - after the response; logged and shown
            state.failed = str(exc)[:500] or type(exc).__name__
            logger.exception("quote watch look back failed")
        finally:
            state.running = False
            state.finished_at = datetime.now(UTC)


@router.post(
    "/look-back", status_code=status.HTTP_202_ACCEPTED,
    summary="Read the last few days of the team's mail, for testing",
)
async def look_back(
    body: LookBackIn, admin: SuperAdmin, request: Request, factory: Factory,
    background: BackgroundTasks,
) -> dict[str, str]:
    """Runs after the answer (a few minutes for a week); GET /quote-watch shows
    how it went. A mail already kept is not read again. Its quotes go to Teams
    only when ``notify``."""
    global _look_back_state
    if _look_back_state is not None and _look_back_state.running:
        raise HTTPException(status.HTTP_409_CONFLICT, "A look back is running already.")
    _look_back_state = LookBackState(
        running=True, days=body.days, mailboxes=[m.lower() for m in body.mailboxes],
        notify=body.notify, started_at=datetime.now(UTC),
    )
    background.add_task(
        _look_back, request.app.state, factory, getattr(request.app.state, "sharepoint", None),
        _look_back_state,
    )
    where = "kept here and sent to Teams" if body.notify else "kept here, not sent to Teams"
    return {"status": f"Reading the last {body.days} day(s); the quotes found are {where}."}


@router.get("/mails", response_model=list[MailOut], summary="What was found")
async def mails(
    admin: SuperAdmin, session: Session, kind: str | None = None, mailbox: str | None = None,
    limit: int = 100, offset: int = 0,
) -> list[MailOut]:
    if kind is not None and kind != service.OTHER and kind not in service.classify.KINDS:
        kinds = ", ".join(service.classify.KINDS)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Kind is one of {kinds}.")
    try:
        rows = await service.recent(
            session, kind=kind, mailbox=mailbox, limit=limit, offset=offset
        )
        items = {r.matched_item_id for r in rows if r.matched_item_id}
        latest: dict[str, QuoteAsk] = {}
        if items:
            for ask in (await session.scalars(
                select(QuoteAsk).where(QuoteAsk.item_id.in_(items))
                .order_by(QuoteAsk.created_at.asc())
            )).all():
                latest[ask.item_id] = ask
        # A quote whose task was not certain: asked which task, by the quote.
        unsure = [str(r.id) for r in rows if not r.matched_item_id]
        by_mail: dict[str, QuoteAsk] = {}
        if unsure:
            for ask in (await session.scalars(
                select(QuoteAsk).where(QuoteAsk.result["mail"].astext.in_(unsure))
                .order_by(QuoteAsk.created_at.asc())
            )).all():
                by_mail[str((ask.result or {}).get("mail"))] = ask
    except ProgrammingError as exc:
        await session.rollback()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, NOT_MIGRATED) from exc
    return [
        _mail_out(r, latest.get(r.matched_item_id) if r.matched_item_id else by_mail.get(str(r.id)))
        for r in rows
    ]


def _offer_out(offer: dict[str, Any]) -> OfferOut:
    check = offer.get("check") or {}
    total = offers.before_tax(offer)
    return OfferOut(
        file_name=offer.get("file_name"), supplier_name=offer.get("supplier_name") or None,
        quote_number=offer.get("quote_number") or None, currency=offer.get("currency") or None,
        before_tax=str(total) if total is not None else None,
        tax=offer.get("tax") or None, quoted_total=offer.get("quoted_total") or None,
        rows=len(offer.get("items") or []), verdict=check.get("verdict") or offers.UNCHECKED,
        problems=[*(check.get("sums") or []), *(check.get("differences") or [])],
        second_reading=bool(check.get("second_reading")),
        items=[OfferRowOut(
            description=i.get("description"), part_number=i.get("part_number") or None,
            quantity=i.get("quantity") or None, unit_price=i.get("unit_price") or None,
            line_total=i.get("line_total") or None,
        ) for i in (offer.get("items") or [])[:60]],
    )


def _costing_out(ask: QuoteAsk | None) -> CostingOut | None:
    if ask is None:
        return None
    options = ask.options or []
    picked = options[ask.choice - 1] if ask.choice and ask.choice <= len(options) else None
    result = ask.result or {}
    return CostingOut(
        state=ask.state, asked_to=ask.asked_to, asked_at=ask.created_at, options=len(options),
        choice=ask.choice, supplier=(picked or {}).get("supplier"),
        margin_percent=float(ask.margin_percent) if ask.margin_percent is not None else None,
        reference=result.get("reference"), quote_request_id=ask.quote_request_id,
        error=ask.error,
    )


def _mail_out(r: QuoteMail, ask: QuoteAsk | None = None) -> MailOut:
    task = r.task or {}
    return MailOut(
        id=r.id, received_at=r.received_at, mailboxes=list(r.mailboxes or []),
        sender_email=r.sender_email, sender_name=r.sender_name, supplier=r.supplier,
        subject=r.subject, attachment_names=list(r.attachment_names or []), web_link=r.web_link,
        kind=r.kind, decided_by=r.decided_by, reason=r.reason, confidence=r.confidence,
        quote_ref=r.quote_ref, refs=list(r.refs or []),
        matched_item_id=r.matched_item_id, match_method=r.match_method,
        match_score=r.match_score, match_reason=r.match_reason,
        task_title=task.get("title"), task_url=task.get("url"),
        task_assignee=task.get("assignee"), task_status=task.get("status"),
        candidates=[
            CandidateOut(
                title=c.get("title"), assignee=c.get("assignee"), status=c.get("status"),
                score=c.get("score"), why=c.get("why"),
            )
            for c in (r.candidates or [])[:3]
        ],
        owner_email=r.owner_email, model_cost_usd=float(r.model_cost_usd or 0),
        backfill=r.backfill, notify=r.notify, teams_sent_at=r.teams_sent_at, teams_to=r.teams_to,
        offer_state=r.offer_state, offer_error=r.offer_error,
        offers=[_offer_out(o) for o in (r.offer or {}).get("offers") or []],
        costing=_costing_out(ask),
    )
