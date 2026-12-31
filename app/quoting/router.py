"""Quote requests: raise one, get it approved, join the queue.

The flow, in the order presales actually works:

1. ``POST /quote-requests`` — the form. Zoho-shaped fields, so the integration
   later is a mapping rather than a rewrite.
2. ``POST /{id}/supplier-quotes`` — upload what the suppliers sent. Read,
   compared and attached, reusing the comparison module rather than a second
   implementation of the same thing.
3. ``POST /{id}/select-supplier`` — take one of them as the quote's own priced
   lines. Their unit price is the cost, the selling rate is that plus a margin,
   and the lines are editable afterwards like any others. **Until this happens
   the quote has nothing of its own to approve**, which is why it is also what
   turns ``may_submit`` on.
4. ``POST /{id}/submit`` — to the approvers. The request locks: editing it while
   they are looking would mean they approved something that no longer exists.
5. ``POST /{id}/reviews`` — approve, reject, send back for rework, or just
   comment. Approving may name a different supplier, which reprices the lines.
   Rework returns it to the requester and the loop goes round again.
6. ``GET /queue`` — approved and waiting to be created in Zoho.

Beside the flow, the **selling & costing report**: ``GET /{id}/report`` is
what an approver reads — price, landed cost, margin, walk-away and the
discount ladder — computed on read from the quote, and ``GET /{id}/report.pdf``
is the same thing as a page to attach or print. Submitting mails it to the
approvers. See ``app/quoting/report.py``.

**Nothing here touches Zoho.** The list is live; the push is a later piece of
work and the queue is deliberately where this stops. The only Zoho traffic is a
read of past estimates to work out a win probability.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

import httpx
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.access import service as access_service
from app.auth.deps import CurrentUser
from app.comparison import service as comparison_service
from app.comparison import supplier_details
from app.comparison.documents import DocumentError, prepare
from app.comparison.extraction import ExtractionError, NoPricesError, QuoteExtractor
from app.comparison.router import _dec, _txt
from app.comparison.schemas import ChargeIn, ComparisonIn
from app.comparison.schemas import ItemIn as SupplierItemIn
from app.comparison.schemas import QuoteIn as SupplierQuoteIn
from app.core import llm
from app.core.config import get_settings
from app.core.db import get_session
from app.core.mail import MailError
from app.intake.graph_mail import MailReader
from app.models.comparison import QuoteSource, SupplierQuoteItem
from app.models.quoting import (
    DocumentKind,
    QuoteAgentSettings,
    QuoteAICall,
    QuoteRequest,
    QuoteStatus,
    QuoteVerification,
)
from app.models.team import Team
from app.models.user import User
from app.proposals import mirror
from app.proposals.router import get_sharepoint
from app.proposals.sharepoint import SharePointError, SharePointProposals
from app.push import kinds as push_kinds
from app.quoting import (
    agent_chat,
    bidpack,
    costing,
    details_reader,
    filing,
    report_pdf,
    service,
    supplier_mail,
    verification,
    verification_pdf,
)
from app.quoting import calculation as calc
from app.quoting import history as history_mod
from app.quoting import report as report_mod
from app.quoting import workbook as workbook_mod
from app.quoting.fx import FxUnavailableError, zoho_rate
from app.quoting.mailer import QuoteMailer
from app.quoting.probability import WinRates
from app.quoting.schemas import (
    AgentChatIn,
    AgentChatOut,
    AgentSettingsIn,
    AgentSettingsOut,
    AICallOut,
    AIModelTotalOut,
    AIUsageOut,
    ApplySuggestionsIn,
    ApprovalRecipientsOut,
    ApprovalSettingsIn,
    ApprovalSettingsOut,
    BidPackOut,
    CalcStepOut,
    CommentIn,
    CommentOut,
    CostingReportOut,
    CurrencyIn,
    DocumentEditIn,
    FiledReportOut,
    FxQuoteOut,
    ItemOut,
    LineChoiceIn,
    MailboxMessageOut,
    NamedApproverOut,
    NegotiationIn,
    QuotableTaskOut,
    QuotableTasksOut,
    QuoteChangesIn,
    QuoteDocumentOut,
    QuoteRequestIn,
    QuoteRequestOut,
    QuoteSummaryOut,
    ReviewIn,
    ReviewOut,
    SubmitIn,
    SupplierChoiceIn,
    SupplierDetailsFormOut,
    SupplierDetailsOut,
    SupplierEmailIn,
    SupplierQuoteRowOut,
    TaskQuoteIn,
    TypedSupplierQuotesIn,
    VerificationOut,
    VerificationStateOut,
)
from app.quoting.service import QuoteError, QuoteNotFoundError, QuotePermissionError
from app.quoting.storage import DriveError, QuoteDrive
from app.roles.catalogue import SUPER_ADMIN
from app.roles.deps import CurrentRoles
from app.teams import service as teams_service
from app.teams.service import TeamError
from app.zoho.client import ZohoBooks, ZohoError

MODULE_KEY = "quote_requests"

Session = Annotated[AsyncSession, Depends(get_session)]


async def require_module(
    user: CurrentUser, roles: CurrentRoles, session: Session
) -> None:
    """The caller's team must have been granted the quote requests module.

    These are live customer prices *and* the cost behind them, so the margin on
    every job is readable by anyone who can reach this module. That is a narrower
    audience than "signed in", which is what it was.
    """
    if not await access_service.can_reach(
        session, user_id=user.id, global_roles=roles, module_key=MODULE_KEY
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Your team does not have the Quote Requests module. "
                "A super admin can grant it."
            ),
        )


#: On the router rather than on each route. A gate that has to be remembered
#: every time a route is added is a gate that will eventually be missed, and the
#: route that misses it will be the one nobody thinks to check.
logger = logging.getLogger("hamdaz.quoting")

#: What a decision is called on the requester's phone; a comment decides nothing.
_DECIDED = {"approve": "Quote approved", "reject": "Quote rejected",
            "rework": "Quote sent back for changes"}

router = APIRouter(
    prefix="/quote-requests",
    tags=["quote requests"],
    dependencies=[Depends(require_module)],
)

#: Each upload is a document read by a model, against a real bill.
MAX_UPLOADS = 12


def get_extractor(request: Request) -> QuoteExtractor:
    return request.app.state.quote_extractor


def get_zoho(request: Request) -> ZohoBooks:
    return request.app.state.zoho


def get_win_rates(request: Request) -> WinRates:
    return request.app.state.win_rates


def get_mailer(request: Request) -> QuoteMailer:
    return request.app.state.quote_mailer


def get_text_model(request: Request):
    """The optional second-pass model. Absent on a test app, which is the
    same as configured with no keys: the readers stand alone."""
    return getattr(request.app.state, "text_model", None)


def get_drive(request: Request) -> QuoteDrive:
    return request.app.state.quote_drive


def get_mail_reader(request: Request) -> MailReader | None:
    """Graph, reading the requester's own mailbox for the supplier's email."""
    return getattr(request.app.state, "mail_reader", None)


Extractor = Annotated[QuoteExtractor, Depends(get_extractor)]
Zoho = Annotated[ZohoBooks, Depends(get_zoho)]
Rates = Annotated[WinRates, Depends(get_win_rates)]
SharePoint = Annotated[SharePointProposals, Depends(get_sharepoint)]
Mailer = Annotated[QuoteMailer, Depends(get_mailer)]
Drive = Annotated[QuoteDrive, Depends(get_drive)]
Model = Annotated[Any, Depends(get_text_model)]
Mailbox = Annotated[MailReader | None, Depends(get_mail_reader)]


def _translate(exc: QuoteError) -> HTTPException:
    if isinstance(exc, QuoteNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, QuotePermissionError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


async def _out(
    session: AsyncSession, request: QuoteRequest, *, user, roles: set[str]
) -> QuoteRequestOut:
    body = QuoteRequestOut.model_validate(request)
    offers = request.comparison.quotes if request.comparison else []
    body.supplier_quotes = [SupplierQuoteRowOut.model_validate(q) for q in offers]
    body.team_name = request.team.name if request.team else None
    body.created_by_name = request.created_by.display_name if request.created_by else None
    body.assigned_to_name = request.assigned_to.display_name if request.assigned_to else None
    for out, row in zip(body.reviews, request.reviews, strict=True):
        out.reviewer_name = row.reviewer.display_name if row.reviewer else None
    for out, row in zip(body.comments, request.comments, strict=True):
        out.author_name = row.author.display_name if row.author else None

    # Everything derived — the landed cost, the margin ladder, what the buyer
    # will read our price against, what is still outstanding. Computed here on
    # every read rather than stored, so it can never disagree with the inputs
    # it came from. See ``app.quoting.bidpack``.
    # Where each line's price came from, so the editor can rebuild a price the
    # way it was built — in the supplier's currency first — when the margin is
    # retyped, rather than marking up a converted cost and drifting a cent.
    sources = service.supplier_prices(request)
    zoho_fx = service.zoho_fx_for(request)
    rows = service.supplier_rows(request)
    for out in body.items:
        found = sources.get(str(out.id))
        if found is not None:
            out.supplier_unit_price, out.supplier_currency = found
        out.zoho_fx = zoho_fx.get(str(out.id))
        # Their row as written, so the editor can convert their unit (a
        # 1000 m roll) into the line's (meters) and cost it from that.
        for key, value in rows.get(str(out.id), {}).items():
            setattr(out, key, value)

    # The automatic reading of import / export beside what the person said,
    # so the form can show "we read this as an import, because…" next to the
    # box they may overrule it in. See ``costing.detect_direction``.
    chosen = costing.chosen_supplier_quote(request)
    body.trade_direction_detected, body.trade_direction_reason = costing.detect_direction(
        request, chosen
    )
    body.trade_direction_effective = costing.effective_direction(request, chosen)

    pack = bidpack.build(request)
    body.bid = BidPackOut.model_validate(pack, from_attributes=True)
    # And the working behind every figure, from the same pass.
    body.calculation = [
        CalcStepOut.model_validate(step, from_attributes=True)
        for step in calc.steps(request, pack)
    ]

    body.documents = _documents_of(request)

    # Whoever raised it or holds it, or a super admin — the same people
    # ``service.require_owner`` lets save — while it is in a state that can be
    # edited at all. Submitting still freezes it for everyone.
    body.may_edit = request.is_editable and (
        request.created_by_id == user.id
        or request.assigned_to_id == user.id
        or SUPER_ADMIN in set(roles)
    )
    body.submit_reason = service.why_not_submit(request)
    body.may_submit = body.may_edit and body.submit_reason is None
    allowed, reason = await service.may_approve(session, request, user=user, roles=roles)
    body.may_approve = allowed
    body.approve_reason = None if allowed else reason
    # Its own rule: whose quote it is, plus a super admin, and no status in
    # it at all. See ``service.may_set_currency``.
    body.may_set_currency = service.may_set_currency(request, user=user, roles=roles)
    body.may_add_documents = service.may_add_documents(request, user=user, roles=roles)
    # Asked here rather than re-derived on the screen, like every other
    # permission on this body. A frontend that works out for itself who may
    # delete something is a frontend that will one day disagree with the server.
    body.may_delete = SUPER_ADMIN in set(roles)
    return body


def _documents_of(request: QuoteRequest) -> list[QuoteDocumentOut]:
    """Every document on the quote, filed rows first.

    A supplier quotation attached before the documents table existed has no
    row of its own, so it is listed from its comparison row — openable, not
    deletable. Both relationships are selectin-loaded: no extra query, and no
    lazy load from inside async code.
    """
    suppliers = (
        {quote.id: quote for quote in request.comparison.quotes}
        if request.comparison is not None
        else {}
    )
    out: list[QuoteDocumentOut] = []
    seen: set[uuid.UUID] = set()
    for document in request.documents:
        row = QuoteDocumentOut(**filing.summary(document))
        if document.supplier_quote_id is not None:
            seen.add(document.supplier_quote_id)
            quote = suppliers.get(document.supplier_quote_id)
            row.supplier_name = quote.supplier_name if quote else None
            row.is_selected = document.supplier_quote_id == request.selected_supplier_quote_id
        out.append(row)
    for quote in suppliers.values():
        if quote.id in seen or not quote.file_name:
            continue
        out.append(
            QuoteDocumentOut(
                kind=str(DocumentKind.SUPPLIER_QUOTE),
                kind_label=filing.kind_label(DocumentKind.SUPPLIER_QUOTE),
                file_name=quote.file_name,
                content_type=quote.file_type,
                drive_url=quote.drive_url,
                supplier_quote_id=quote.id,
                supplier_name=quote.supplier_name,
                is_selected=quote.id == request.selected_supplier_quote_id,
            )
        )
    return out


def _summary(
    request: QuoteRequest, roles: set[str] | frozenset[str] = frozenset()
) -> QuoteSummaryOut:
    return QuoteSummaryOut(
        id=request.id,
        reference=request.reference,
        title=request.title,
        customer_name=request.customer_name,
        status=request.status,
        revision=request.revision,
        currency=request.currency,
        total=request.total,
        win_probability=request.win_probability,
        multiple_supplier_quotes=request.multiple_supplier_quotes,
        created_by_name=request.created_by.display_name if request.created_by else None,
        assigned_to_name=request.assigned_to.display_name if request.assigned_to else None,
        open_comments=sum(1 for c in request.comments if c.is_open),
        # What a list of bids is actually scanned for. A total says what one is
        # worth; this says whether it can be sent.
        blocking_issues=sum(1 for c in request.compliance if c.is_blocking),
        rfp_number=request.rfp_number,
        cf_bcd=request.cf_bcd,
        may_delete=SUPER_ADMIN in set(roles),
        created_at=request.created_at,
    )


async def _load(session: AsyncSession, request_id: uuid.UUID) -> QuoteRequest:
    try:
        return await service.get(session, request_id)
    except QuoteError as exc:
        raise _translate(exc) from exc


# ── 1. the form ────────────────────────────────────────────────────────


@router.post(
    "",
    response_model=QuoteRequestOut,
    status_code=status.HTTP_201_CREATED,
    summary="Raise a quote request",
)
async def create(
    payload: QuoteRequestIn,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    zoho: Zoho,
    rates: Rates,
    team: Annotated[str, Query(description="Team handle or id")],
) -> QuoteRequestOut:
    """The form, in Zoho's own field names.

    A win probability is worked out from the estimate history and frozen onto
    the record — the number only means anything beside the counts it came from,
    which is why ``win_basis`` travels with it.
    """
    return await _raise_quote(
        session, payload, user=user, roles=roles, team=team, zoho=zoho, rates=rates
    )


async def _raise_quote(
    session: AsyncSession,
    payload: QuoteRequestIn,
    *,
    user,
    roles: set[str],
    team: str,
    zoho: ZohoBooks,
    rates: WinRates,
    task=None,
) -> QuoteRequestOut:
    """Raise one, whether it was typed in or started from a task."""
    try:
        resolved = await teams_service.get_team(session, team)
    except TeamError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    try:
        request = await service.create(
            session, payload=payload.model_dump(), author=user, team=resolved
        )
    except QuoteError as exc:
        raise _translate(exc) from exc

    if task is not None:
        request.source_task_id = task.id
        request.source_task_url = task.web_url

    estimate = await rates.estimate(zoho, customer_name=payload.customer_name)
    request.win_probability = estimate.probability
    request.win_basis = estimate.basis
    await session.flush()
    return await _out(session, request, user=user, roles=roles)


# ── who is emailed an approval request — before /{request_id} ─────────


def _require_super_admin(roles: set[str]) -> None:
    if SUPER_ADMIN not in set(roles):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a super admin can change who is emailed approval requests.",
        )


async def _approval_settings_out(session: AsyncSession, row) -> ApprovalSettingsOut:
    teams = (await session.scalars(select(Team).order_by(Team.name))).all()
    preview = []
    for team in teams:
        people = await service.approvers_to_notify(session, team.id)
        preview.append(
            ApprovalRecipientsOut(
                team_id=team.id,
                team_name=team.name,
                recipients=sorted(
                    getattr(p, "display_name", None) or p.email for p in people if p.email
                ),
            )
        )
    updated_by = await session.get(User, row.updated_by_id) if row.updated_by_id else None
    named = await service.named_approvers(session)
    return ApprovalSettingsOut(
        named_approver_ids=[u.id for u in named],
        named_approvers=[
            NamedApproverOut(user_id=u.id, name=u.display_name, email=u.email) for u in named
        ],
        notify_team_approvers=row.notify_team_approvers,
        notify_team_managers=row.notify_team_managers,
        notify_managers=row.notify_managers,
        notify_ceo=row.notify_ceo,
        notify_super_admins=row.notify_super_admins,
        extra_emails=list(row.extra_emails or []),
        updated_at=row.updated_at,
        updated_by_name=updated_by.display_name if updated_by else None,
        preview=preview,
    )


@router.get(
    "/approval-settings",
    response_model=ApprovalSettingsOut,
    summary="Who is emailed when a quote is sent for approval",
)
async def read_approval_settings(
    _user: CurrentUser, roles: CurrentRoles, session: Session
) -> ApprovalSettingsOut:
    _require_super_admin(roles)
    return await _approval_settings_out(session, await service.approval_settings(session))


@router.put(
    "/approval-settings",
    response_model=ApprovalSettingsOut,
    summary="Change who is emailed when a quote is sent for approval",
)
async def update_approval_settings(
    payload: ApprovalSettingsIn, user: CurrentUser, roles: CurrentRoles, session: Session
) -> ApprovalSettingsOut:
    """Only the mail. Who may *decide* a quote is not changed here."""
    _require_super_admin(roles)
    row = await service.approval_settings(session)
    try:
        emails = service.clean_emails(payload.extra_emails)
    except QuoteError as exc:
        raise _translate(exc) from exc
    row.notify_team_approvers = payload.notify_team_approvers
    row.notify_team_managers = payload.notify_team_managers
    row.notify_managers = payload.notify_managers
    row.notify_ceo = payload.notify_ceo
    row.notify_super_admins = payload.notify_super_admins
    row.extra_emails = emails
    row.updated_by_id = user.id
    if payload.named_approver_ids is not None:
        try:
            await service.set_named_approvers(session, payload.named_approver_ids, actor=user)
        except QuoteError as exc:
            raise _translate(exc) from exc
    await session.flush()
    logger.info("approval mail settings changed by %s", user.email)
    return await _approval_settings_out(session, row)


# ── the quote agent, on or off for everyone — before /{request_id} ────


async def _agent_settings_out(
    session: AsyncSession, row: QuoteAgentSettings | None, roles: set[str]
) -> AgentSettingsOut:
    updated_by = await session.get(User, row.updated_by_id) if row and row.updated_by_id else None
    return AgentSettingsOut(
        # No row yet is on: the row is made the first time somebody switches it.
        enabled=row.enabled if row is not None else True,
        ai_enabled=row.ai_enabled if row is not None else False,
        updated_at=row.updated_at if row is not None else None,
        updated_by_name=updated_by.display_name if updated_by else None,
        may_change=SUPER_ADMIN in set(roles),
    )


@router.get(
    "/agent-settings",
    response_model=AgentSettingsOut,
    summary="Whether the quote agent is on",
)
async def read_agent_settings(
    _user: CurrentUser, roles: CurrentRoles, session: Session
) -> AgentSettingsOut:
    """Read by every quote page: the agent shows only while this says on."""
    return await _agent_settings_out(session, await session.get(QuoteAgentSettings, 1), roles)


@router.put(
    "/agent-settings",
    response_model=AgentSettingsOut,
    summary="Switch the quote agent on or off for everyone",
)
async def update_agent_settings(
    payload: AgentSettingsIn, user: CurrentUser, roles: CurrentRoles, session: Session
) -> AgentSettingsOut:
    if SUPER_ADMIN not in set(roles):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a super admin can switch the quote agent on or off.",
        )
    row = await session.get(QuoteAgentSettings, 1)
    if row is None:
        row = QuoteAgentSettings(id=1)
        session.add(row)
    if payload.enabled is not None:
        row.enabled = payload.enabled
    if payload.ai_enabled is not None:
        row.ai_enabled = payload.ai_enabled
    row.updated_by_id = user.id
    await session.flush()
    # The timestamps are the database's; read them back now rather than
    # lazily later, which in async is a MissingGreenlet.
    await session.refresh(row)
    logger.info("quote agent: enabled=%s ai=%s, by %s", row.enabled, row.ai_enabled, user.email)
    return await _agent_settings_out(session, row, roles)


@router.post(
    "/{request_id}/agent-chat",
    response_model=AgentChatOut,
    summary="The quote agent's reply to what was typed",
)
async def agent_chat_reply(
    request_id: uuid.UUID,
    payload: AgentChatIn,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    model: Model,
) -> AgentChatOut:
    """Answered from the quote as the page shows it. The actions come back to
    the page, which makes each one in its own fields and saves: nothing here
    writes to the quote. Each model call is filed against the quote."""
    switch = await session.get(QuoteAgentSettings, 1)
    if switch is not None and not switch.enabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "The quote agent is switched off.")
    if switch is None or not switch.ai_enabled:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "AI for the quote agent is switched off. "
            "A super admin can switch it on at Admin > Agent.",
        )
    if model is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "No text model is configured.")
    request = await _load(session, request_id)
    out = await _out(session, request, user=user, roles=roles)
    try:
        latest = await _latest_check(session, request.id)
    except Exception:  # noqa: BLE001 - the chat stands without the last check
        latest = None
    turns = [(t.role, t.text) for t in payload.messages]
    text = agent_chat.prompt(out, turns, [n for n in payload.notes if n.strip()], latest)
    with llm.capture() as calls:
        answer = await model.ask(
            system=agent_chat.SYSTEM,
            user=text,
            max_tokens=1500,
            claude_model=get_settings().quote_check_model,
            check=agent_chat.check,
            label=f"Quote agent · {request.reference or request.title}",
            reasoning_effort="low",
        )
    _keep_ai_calls(session, request, user, "agent_chat", calls)
    if answer is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "No model answered this time.")
    reply, actions = agent_chat.clean(answer.payload)
    return AgentChatOut(reply=reply, actions=actions, who=answer.who)


@router.get(
    "/fx-rate",
    response_model=FxQuoteOut,
    summary="Zoho Books' exchange rate between two currencies",
)
async def fx_rate(
    _user: CurrentUser,
    zoho: Zoho,
    quote: Annotated[str, Query(min_length=3, max_length=3, description="The quote's currency")],
    supplier: Annotated[
        str, Query(min_length=3, max_length=3, description="The supplier's currency")
    ],
) -> FxQuoteOut:
    """One unit of the quote's currency in the supplier's — "1 USD = 3.672501
    AED" — as Zoho will convert the estimate at. Shown with its working, both
    sides against Zoho's base, so a person can see it is the ratio of two
    figures somebody set in Zoho and not a number this app made up."""
    try:
        found = await zoho_rate(zoho, quote_currency=quote, supplier_currency=supplier)
    except FxUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ZohoError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not read Zoho Books' currency table.",
        ) from exc
    return FxQuoteOut.model_validate(found)


#: The most calls the admin list carries. The totals count every call.
AI_USAGE_LIMIT = 500


@router.get(
    "/admin/ai-usage",
    response_model=AIUsageOut,
    summary="Which models read quote documents, and what that cost (super admin)",
)
async def ai_usage(
    _: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    days: Annotated[
        int, Query(ge=0, le=3650, description="The last N days; 0 for all time")
    ] = 30,
) -> AIUsageOut:
    """Every call to a text model made while reading supplier quotes and
    documents on quote requests, newest first, with the quote it was for.

    Super admin only: what the company spends on models is not a question for
    whoever happens to be raising a quote. Free tiers cost nothing; Claude is
    priced at its list price when the call was made. A document the built-in
    readers settled on their own made no call and is not listed.
    """
    if SUPER_ADMIN not in set(roles):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin only.")
    since = (datetime.now(UTC) - timedelta(days=days - 1)).date() if days else None
    query = (
        select(QuoteAICall, QuoteRequest.title, QuoteRequest.reference)
        .join(QuoteRequest, QuoteRequest.id == QuoteAICall.request_id)
        .order_by(QuoteAICall.created_at.desc())
    )
    if since is not None:
        query = query.where(
            QuoteAICall.created_at >= datetime.combine(since, datetime.min.time(), tzinfo=UTC)
        )
    rows = (await session.execute(query)).all()

    calls = []
    for call, title, reference in rows[:AI_USAGE_LIMIT]:
        out = AICallOut.model_validate(call)
        out.quote_title = title
        out.quote_reference = reference
        out.user_name = call.user.display_name if call.user else None
        calls.append(out)

    by_model: dict[tuple[str, str], AIModelTotalOut] = {}
    for call, _title, _reference in rows:
        key = (call.provider, call.model)
        total = by_model.setdefault(
            key,
            AIModelTotalOut(
                provider=call.provider, model=call.model, calls=0,
                input_tokens=0, output_tokens=0, cost_usd=Decimal(0),
            ),
        )
        total.calls += 1
        total.input_tokens += call.input_tokens
        total.output_tokens += call.output_tokens
        total.cost_usd += call.cost_usd

    every = [call for call, _t, _r in rows]
    return AIUsageOut(
        since=since,
        truncated=len(rows) > AI_USAGE_LIMIT,
        calls=calls,
        by_model=sorted(by_model.values(), key=lambda m: (-m.cost_usd, -m.calls)),
        total_cost_usd=sum((c.cost_usd for c in every), Decimal(0)),
        input_tokens=sum(c.input_tokens for c in every),
        output_tokens=sum(c.output_tokens for c in every),
        paid_calls=sum(1 for c in every if c.provider == "anthropic"),
        free_calls=sum(1 for c in every if c.provider != "anthropic"),
    )


@router.get(
    "/tasks",
    response_model=QuotableTasksOut,
    summary="Your Proposals tasks, and which of them already have a quote",
)
async def quotable_tasks(
    user: CurrentUser,
    session: Session,
    sharepoint: SharePoint,
    scope: Annotated[
        Literal["live", "open", "all"],
        Query(
            description=(
                "live: not finished and the bid has not closed — what can still be "
                "quoted for. open: everything not finished, closed bids included. "
                "all: completed ones too."
            )
        ),
    ] = "live",
) -> QuotableTasksOut:
    """The caller's own work, as the starting point for a quote.

    **Live by default.** Most of what is assigned to anybody is a bid that
    closed months ago and was never marked finished; listing it first buried
    the handful that can still be quoted for. The other two scopes are one
    click away for the person who wants them.

    The same rows the Proposals page shows — every field of them, so the quote
    can be started from what is already written down rather than retyped — with
    the quote already raised against each one attached where there is one.

    Whose tasks these are comes from the session. There is no parameter here
    that can return somebody else's.

    Served by this module rather than read from the Proposals one, so raising a
    quote needs the quoting module and not also that one.

    **From the local copy of the list, not the list.** That is what makes the
    answer complete rather than merely quick. The list client pages and then
    truncates to its first few hundred rows in SharePoint's own order — oldest
    first — before any caller can sort, which removed precisely the live bids
    this screen exists to offer: a busy assignee saw "0 live" against ten real
    ones. The mirror is a full read of the list every sync and runs seconds
    behind it. See app/proposals/mirror.py.
    """
    try:
        lookup_id = await sharepoint.lookup_id_for(user.email)
    except SharePointError as exc:
        # The only thing here that still asks SharePoint anything, and so
        # the only thing that can fail this way.
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not read the Proposals list",
        ) from exc

    if lookup_id is None:
        # No presence on that SharePoint site, so nothing could be assigned to
        # them. Not an error, and told apart from having no tasks.
        return QuotableTasksOut(
            email=user.email,
            in_sharepoint=False,
            total=0,
            open_count=0,
            live_count=0,
            quoted_count=0,
            tasks=[],
        )

    tasks = await mirror.tasks_for(session, lookup_id)

    open_tasks = [t for t in tasks if t.is_open]
    live_tasks = [t for t in open_tasks if t.is_active]
    shown = {"live": live_tasks, "open": open_tasks, "all": tasks}[scope]
    # Soonest deadline first, by BCD rather than DueDate — the Proposals list
    # orders itself the same way, and for the same reason.
    shown = sorted(shown, key=lambda t: (t.deadline is None, t.deadline or ""))

    raised = await service.quotes_for_tasks(session, [str(t.id) for t in shown])
    rows = [QuotableTaskOut.of(task, raised.get(str(task.id))) for task in shown]
    return QuotableTasksOut(
        email=user.email,
        in_sharepoint=True,
        total=len(tasks),
        open_count=len(open_tasks),
        live_count=len(live_tasks),
        quoted_count=sum(1 for r in rows if r.quote_request_id is not None),
        tasks=rows,
    )


@router.post(
    "/from-task",
    response_model=QuoteRequestOut,
    status_code=status.HTTP_201_CREATED,
    summary="Raise a quote for one of your Proposals tasks",
)
async def create_from_task(
    payload: TaskQuoteIn,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    zoho: Zoho,
    rates: Rates,
    sharepoint: SharePoint,
    team: Annotated[str, Query(description="Team handle or id")],
) -> QuoteRequestOut:
    """Start from the enquiry instead of retyping it.

    The task is looked up **among the caller's own tasks**, so there is no
    parameter here that can raise a quote against somebody else's work — the
    same rule the Proposals list itself follows.

    What the row knows is filled in: the title, the customer, the bid closing
    date Zoho calls ``cf_bcd``, its Zoho quote number, and the remarks. What it
    cannot know — the lines and their prices — is the reason for raising the
    quote and comes next, from the supplier quotes.
    """
    lookup_id = await sharepoint.lookup_id_for(user.email)
    tasks = await mirror.tasks_for(session, lookup_id) if lookup_id else []
    task = next((t for t in tasks if str(t.id) == payload.task_id), None)
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That task is not one of yours, or is no longer on the Proposals list.",
        )

    form = QuoteRequestIn(**service.payload_from_task(task))
    return await _raise_quote(
        session, form, user=user, roles=roles, team=team, zoho=zoho, rates=rates, task=task
    )


@router.patch("/{request_id}", response_model=QuoteRequestOut, summary="Edit a quote")
async def update(
    request_id: uuid.UUID,
    payload: QuoteRequestIn,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    zoho: Zoho,
) -> QuoteRequestOut:
    """Only while it is yours — in draft, or after a rework.

    The body is the whole quote, lists included: the lines, the landed-cost
    build-up, the compliance matrix and the portal checklist are each replaced
    wholesale rather than merged. A partial update would need the caller to
    track ids that only exist after a save, and the failure mode — a list
    quietly emptied by a body that simply did not mention it — is the one people
    notice last. The compliance and portal rows send their ids back so that when
    a gap was closed, and when a cell was typed, survive the replace.
    """
    request = await _load(session, request_id)
    try:
        service.require_editable(request, user=user, roles=roles)
        before = (request.currency, request.supplier_currency, request.fx_rate)
        service.apply_fields(request, payload.model_dump())
        await _bid_rate_from_zoho(request, zoho, before)
        items = [i.model_dump() for i in payload.items]
        service.drop_stale_sources(request, items)
        service.set_items(request, items)
        service.set_cost_lines(request, [c.model_dump() for c in payload.cost_lines])
        service.set_compliance(request, [c.model_dump() for c in payload.compliance])
        service.set_submission_fields(
            request, [f.model_dump() for f in payload.submission_fields]
        )
        await session.flush()
    except QuoteError as exc:
        raise _translate(exc) from exc
    return await _out(session, request, user=user, roles=roles)


@router.post(
    "/{request_id}/changes",
    response_model=QuoteRequestOut,
    summary="Change parts of a quote: details, margin, charges, lines; the rest is kept",
)
async def change_parts(
    request_id: uuid.UUID,
    payload: QuoteChangesIn,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
) -> QuoteRequestOut:
    """Only what is named changes: unlike the whole-quote edit, a body that
    names one charge leaves the lines, the other charges and the compliance
    list as they are. Adding or changing a charge, a cost or a quantity
    reprices the lines at the quote's margin, as the Landed cost tab does; a
    selling price given for a line is kept as given. Charges are named by
    their label. Only while the quote is editable (draft, or a rework)."""
    request = await _load(session, request_id)
    try:
        service.require_editable(request, user=user, roles=roles)
        done = service.apply_changes(request, payload)
        await session.flush()
    except QuoteError as exc:
        raise _translate(exc) from exc
    logger.info("quote %s changed in parts by %s: %s", request.id, user.email, "; ".join(done))
    return await _out(session, request, user=user, roles=roles)


async def _bid_rate_from_zoho(
    request: QuoteRequest, zoho: ZohoBooks, before: tuple[Any, Any, Any]
) -> None:
    """The bid's rate is Zoho's, and there is one only when the supplier's
    currency is not the quote's. A rate sent with the form is not taken: when
    it differs from the one stored, or the currencies moved, Zoho is read
    again and its figure stands."""
    ours = (request.currency or "").upper()
    theirs = (request.supplier_currency or "").upper()
    if not theirs or theirs == ours:
        request.fx_rate = None
        return
    was_ours, was_theirs, was_rate = before
    unchanged = (
        (was_ours or "").upper() == ours
        and (was_theirs or "").upper() == theirs
        and was_rate is not None
        and request.fx_rate == was_rate
    )
    if unchanged:
        return
    try:
        request.fx_rate = (
            await zoho_rate(zoho, quote_currency=ours, supplier_currency=theirs)
        ).rate
    except (FxUnavailableError, ZohoError) as exc:
        raise QuoteError(
            f"Zoho Books has no rate from {ours} to {theirs}: {exc}. Add it in Zoho and save again."
        ) from exc


@router.patch(
    "/{request_id}/currency",
    response_model=QuoteRequestOut,
    summary="Set the currency, in any state the quote is in",
)
async def set_currency(
    request_id: uuid.UUID,
    payload: CurrencyIn,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    zoho: Zoho,
    extractor: Extractor,
) -> QuoteRequestOut:
    """Switch the currency, converting every figure at Zoho's rate.

    A quote in the wrong currency is not fixed by relabelling it: 4,802.40 does
    not stop being dirhams because the dropdown says USD. So the switch
    converts — lines, discounts, shipping, the landed-cost rows, the
    submission figures — at the rate Zoho Books will convert the estimate at,
    and rounds to the cent, once. Tax rates, quantities and margins are not
    money and do not move.

    Allowed in any state, by whoever raised or holds the quote and by a super
    admin, because a quote discovered to be in the wrong currency should not
    need pulling out of approval to correct.

    Whose quote it is still decides, as with every other write — plus a super
    admin, who holds every access here and should not have to ask the author to
    correct a label. An approver who wants another currency asks the person who
    raised it, the same as with any other correction.
    """
    request = await _load(session, request_id)
    if not service.may_set_currency(request, user=user, roles=roles):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This quote is not yours to set the currency on.",
        )
    try:
        await service.convert_currency(
            session,
            request,
            to_currency=payload.currency,
            rates=lambda ours, theirs: zoho_rate(
                zoho, quote_currency=ours, supplier_currency=theirs
            ),
        )
    except QuoteError as exc:
        raise _translate(exc) from exc
    except ZohoError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not read Zoho Books' currency table to convert the quote.",
        ) from exc
    await _comparison_follows(request, zoho, extractor)
    return await _out(session, request, user=user, roles=roles)


@router.get(
    "/{request_id}/workbook",
    summary="The bid pack as an Excel workbook",
    response_class=Response,
    responses={200: {"content": {workbook_mod.XLSX_TYPE: {}}}},
)
async def download_workbook(
    request_id: uuid.UUID,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
) -> Response:
    """The five sheets presales already works in, built from the stored bid.

    A rendering, not a second source of truth: every figure comes from the same
    computation the screen draws, so the workbook and the page it came from
    cannot disagree.

    Readable by anyone who can open the quote — which the module gate and the
    listing rules have already settled — because a bid is worked on with people
    who are not going to sign in to look at it.
    """
    request = await _load(session, request_id)
    content = workbook_mod.build(request)
    name = workbook_mod.filename_for(request)
    logger.info("workbook for quote %s downloaded by %s", request_id, user.email)
    return Response(
        content=content,
        media_type=workbook_mod.XLSX_TYPE,
        headers={
            # Quoted, because the name carries spaces on a bid whose event
            # number has them.
            "Content-Disposition": f'attachment; filename="{name}"',
        },
    )


async def _base_rate(request: QuoteRequest, zoho: ZohoBooks) -> tuple[Any, str | None]:
    """One unit of the quote's currency in AED, for the report's second column.

    The quote's own rate when its supplier is in AED — that is the same
    number, and the one the estimate will be converted at. Otherwise Zoho's,
    read now. Neither is stored: a rate is an input to a rendering, and the
    report says which one it used. When nothing can supply one the report is
    in the quote's currency alone, and says that too.
    """
    ours = (request.currency or report_mod.BASE_CURRENCY).upper()
    if ours == report_mod.BASE_CURRENCY:
        return None, None
    theirs = (request.supplier_currency or "").upper()
    if theirs == report_mod.BASE_CURRENCY and request.fx_rate and request.fx_rate > 0:
        return request.fx_rate, "the quote's own rate"
    try:
        found = await zoho_rate(
            zoho, quote_currency=ours, supplier_currency=report_mod.BASE_CURRENCY
        )
    except (FxUnavailableError, ZohoError) as exc:
        logger.info("no AED rate for the report on quote %s: %s", request.id, exc)
        return None, None
    except Exception as exc:  # noqa: BLE001 - a report without a rate beats no report
        logger.warning("Zoho rate lookup failed for quote %s: %s", request.id, exc)
        return None, None
    return found.rate, "Zoho Books"


async def _report(request: QuoteRequest, zoho: ZohoBooks):
    rate, source = await _base_rate(request, zoho)
    return report_mod.build(request, base_rate=rate, rate_source=source)


@router.get(
    "/{request_id}/report",
    response_model=CostingReportOut,
    summary="The selling & costing report, as figures",
)
async def costing_report(
    request_id: uuid.UUID,
    _: CurrentUser,
    session: Session,
    zoho: Zoho,
) -> CostingReportOut:
    """What an approver reads: the quoted price against the landed cost, the
    margin that leaves, the walk-away price and what each discount step does
    to the margin. Computed from the quote on every read — nothing here is
    stored, so it cannot disagree with the quote it is about.
    """
    request = await _load(session, request_id)
    return CostingReportOut.model_validate(await _report(request, zoho))


@router.get(
    "/{request_id}/report.pdf",
    summary="The selling & costing report as a PDF",
    response_class=Response,
    responses={200: {"content": {report_pdf.PDF_TYPE: {}}}},
)
async def costing_report_pdf(
    request_id: uuid.UUID,
    user: CurrentUser,
    session: Session,
    zoho: Zoho,
) -> Response:
    """The same report, as the page it is printed on and mailed as.

    A rendering of the figures the JSON route returns, never a second
    computation of them.
    """
    request = await _load(session, request_id)
    content = report_pdf.render(await _report(request, zoho))
    name = report_pdf.filename_for(request)
    logger.info("costing report for quote %s downloaded by %s", request_id, user.email)
    return Response(
        content=content,
        media_type=report_pdf.PDF_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "no-store",
        },
    )


# ── the second check ──────────────────────────────────────────────────


class _CheckNotSetUpError(Exception):
    """The quote_verifications table is not there yet: migration f8c1d4a2b9e6."""


_NOT_SET_UP = (
    "Quote verification isn't set up on this server yet: the database migration "
    "f8c1d4a2b9e6 has not been run."
)


async def _latest_check(session: AsyncSession, request_id: uuid.UUID) -> QuoteVerification | None:
    try:
        async with session.begin_nested():
            return await session.scalar(
                select(QuoteVerification)
                .where(QuoteVerification.request_id == request_id)
                .order_by(QuoteVerification.created_at.desc())
                .limit(1)
            )
    except DBAPIError as exc:
        raise _CheckNotSetUpError() from exc


async def _run_check(
    session: AsyncSession,
    request: QuoteRequest,
    *,
    user: User,
    zoho: ZohoBooks,
    model: Any,
    drive: QuoteDrive | None = None,
    rates: WinRates | None = None,
) -> QuoteVerification:
    """Check the quote now and keep the check. The model calls are filed
    against the quote whether or not the check could be kept: they were paid."""
    report = await _report(request, zoho)
    row, calls = await verification.run(
        request,
        report,
        user=user,
        model=model,
        settings=get_settings(),
        drive=drive,
        history=lambda lines: history_mod.gather(
            session, request, lines=lines, zoho=zoho, win_rates=rates
        ),
    )
    _keep_ai_calls(session, request, user, "verification", calls)
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
    except DBAPIError as exc:
        raise _CheckNotSetUpError() from exc
    return row


async def _current_check(
    session: AsyncSession,
    request: QuoteRequest,
    *,
    user: User,
    zoho: ZohoBooks,
    model: Any,
    drive: QuoteDrive | None = None,
    rates: WinRates | None = None,
) -> QuoteVerification:
    """The latest check, when the figures are still the ones it read; else a new one."""
    latest = await _latest_check(session, request.id)
    if latest is not None and verification.is_current(latest, request):
        return latest
    return await _run_check(
        session, request, user=user, zoho=zoho, model=model, drive=drive, rates=rates
    )


async def _may_check(session: AsyncSession, request: QuoteRequest, user: User, roles) -> bool:
    """Whoever works the quote, and whoever can approve it."""
    if service.may_add_documents(request, user=user, roles=set(roles)):
        return True
    allowed, _ = await service.may_approve(session, request, user=user, roles=roles)
    return allowed


def _check_out(row: QuoteVerification, request: QuoteRequest) -> VerificationOut:
    findings = row.findings or []
    return VerificationOut(
        id=row.id,
        created_at=row.created_at,
        revision=row.revision,
        verdict=row.verdict,
        summary=row.summary,
        checks=row.checks or [],
        findings=findings,
        figures=row.figures or {},
        ai_summary=row.ai_summary,
        ai_model=row.ai_model,
        ai_note=row.ai_note,
        cost_usd=row.cost_usd or Decimal(0),
        checked_by=row.checked_by.display_name if row.checked_by else None,
        current=verification.is_current(row, request),
        errors=sum(1 for f in findings if f.get("severity") == verification.ERROR),
        gaps=sum(1 for f in findings if f.get("severity") == verification.GAP),
        warnings=sum(1 for f in findings if f.get("severity") == verification.WARN),
        sent_anyway_by=row.sent_anyway_by.display_name if row.sent_anyway_by else None,
        sent_anyway_at=row.sent_anyway_at,
        emailed_at=row.emailed_at,
        emailed_to=row.emailed_to,
    )


async def _check_state(
    session: AsyncSession,
    request: QuoteRequest,
    row: QuoteVerification | None,
    *,
    user: User,
    roles,
    model: Any,
) -> VerificationStateOut:
    settings = get_settings()
    return VerificationStateOut(
        latest=_check_out(row, request) if row is not None else None,
        may_run=await _may_check(session, request, user, roles),
        ai_enabled=bool(settings.quote_check_ai and getattr(model, "can_see", False)),
        ai_model=settings.quote_check_model,
    )


@router.get(
    "/{request_id}/verification",
    response_model=VerificationStateOut,
    summary="The latest check of the cost sheet against the supplier quotes",
)
async def read_verification(
    request_id: uuid.UUID,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    model: Model,
) -> VerificationStateOut:
    """The last check as it was stored, and whether the quote has changed since."""
    request = await _load(session, request_id)
    try:
        row = await _latest_check(session, request.id)
    except _CheckNotSetUpError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, _NOT_SET_UP) from exc
    return await _check_state(session, request, row, user=user, roles=roles, model=model)


@router.post(
    "/{request_id}/verification",
    response_model=VerificationStateOut,
    summary="Check the cost sheet against the supplier quotes now",
)
async def run_verification(
    request_id: uuid.UUID,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    zoho: Zoho,
    model: Model,
    drive: Drive,
    rates: Rates,
    fresh: Annotated[bool, Query(description="Run again even when nothing changed")] = False,
) -> VerificationStateOut:
    """Our code recalculates the cost sheet and Claude Haiku reads the
    supplier's documents beside it. Without ``fresh``, a check of the same
    figures is returned rather than paid for twice."""
    request = await _load(session, request_id)
    if not await _may_check(session, request, user, roles):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Only the people working this quote and its approvers can run the check.",
        )
    try:
        row = (
            await _run_check(
                session, request, user=user, zoho=zoho, model=model, drive=drive, rates=rates
            )
            if fresh
            else await _current_check(
                session, request, user=user, zoho=zoho, model=model, drive=drive, rates=rates
            )
        )
    except _CheckNotSetUpError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, _NOT_SET_UP) from exc
    logger.info("quote %s verified by %s: %s", request.id, user.email, row.verdict)
    return await _check_state(session, request, row, user=user, roles=roles, model=model)


@router.get(
    "/{request_id}/verification.pdf",
    summary="The verification report as a PDF",
    response_class=Response,
    responses={200: {"content": {verification_pdf.PDF_TYPE: {}}}},
)
async def verification_report_pdf(
    request_id: uuid.UUID,
    user: CurrentUser,
    session: Session,
) -> Response:
    """The latest check as the page it is mailed as: what was checked then."""
    request = await _load(session, request_id)
    try:
        row = await _latest_check(session, request.id)
    except _CheckNotSetUpError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, _NOT_SET_UP) from exc
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This quote hasn't been checked yet.")
    name = verification_pdf.filename_for(request)
    logger.info("verification report for quote %s downloaded by %s", request_id, user.email)
    return Response(
        content=verification_pdf.render(row),
        media_type=verification_pdf.PDF_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "no-store",
        },
    )


@router.post(
    "/{request_id}/verification/email",
    response_model=VerificationStateOut,
    summary="Email the verification report to the approvers and the requester",
)
async def email_verification(
    request_id: uuid.UUID,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    mailer: Mailer,
    model: Model,
) -> VerificationStateOut:
    """The latest check's report, from IT Support with the sender copied, to whoever can
    approve the quote and whoever raised it — not to the sender."""
    request = await _load(session, request_id)
    if not await _may_check(session, request, user, roles):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Only the people working this quote and its approvers can send the report.",
        )
    try:
        row = await _latest_check(session, request.id)
    except _CheckNotSetUpError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, _NOT_SET_UP) from exc
    if row is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Run the check first.")
    if not verification.is_current(row, request):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "The quote has changed since this check. Run it again before sending the report.",
        )
    if not get_settings().notify_by_email:
        raise HTTPException(status.HTTP_409_CONFLICT, "Email is switched off on this server.")
    people = await service.approvers_to_notify(session, request.team_id)
    recipients = _addresses(*people, request.created_by, request.assigned_to, without=user.id)
    if not recipients:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Nobody else is on this quote to send the report to."
        )
    try:
        await mailer.send_verification(
            request,
            recipients,
            link=_quote_link(request),
            verification=row,
            copy_to=user.email,
        )
    except MailError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"The email didn't go: {exc}") from exc
    row.emailed_at = datetime.now(UTC)
    row.emailed_to = ", ".join(
        recipients + ([f"{user.email} (copy)"] if user.email else [])
    )[:2000]
    await session.flush()
    logger.info("verification report for quote %s emailed by %s", request.id, user.email)
    return await _check_state(session, request, row, user=user, roles=roles, model=model)


_ETAG_GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


@router.post(
    "/{request_id}/report/file",
    response_model=FiledReportOut,
    summary="File the costing sheet PDF in the task's folder, for sharing",
)
async def file_costing_report(
    request_id: uuid.UUID,
    user: CurrentUser,
    session: Session,
    zoho: Zoho,
    drive: Drive,
) -> FiledReportOut:
    """The costing sheet PDF, as it stands now, put in the task's folder in
    the Proposal Team library with the quote's other paperwork, and its link.

    For handing the sheet over where a download can't go (a Teams chat: the
    user, 2026-11-13, "give back the pdf of the costing sheet"). The same file
    and name the submit files for this pass, so sending for approval later
    replaces it rather than adding a second copy. Nothing is sent to anybody.
    """
    if not drive.enabled:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "No document library is set up to file the PDF in.")
    request = await _load(session, request_id)
    report = await _report(request, zoho)
    document = await filing.file_report(
        session, drive, request, content=report_pdf.render(report),
        reference=report.reference, user=user,
    )
    if document is None or not document.drive_item_id:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                            request.filing_error or "The library didn't take the PDF.")
    attachment_id = None
    try:
        found = _ETAG_GUID.search((await drive.item(document.drive_item_id)).get("eTag") or "")
        attachment_id = found.group(0).lower() if found else None
    except (DriveError, httpx.HTTPError) as exc:
        logger.info("quote %s: no eTag for the filed report: %s", request_id, exc)
    logger.info("costing report for quote %s filed for sharing by %s", request_id, user.email)
    return FiledReportOut(
        file_name=document.file_name, web_url=document.drive_url or "",
        item_id=document.drive_item_id, attachment_id=attachment_id,
        folder_url=request.drive_folder_url,
    )


@router.delete(
    "/{request_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a quote request (super admin)",
)
async def destroy(
    request_id: uuid.UUID,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
) -> None:
    """Remove a quote request and everything hanging off it. Super admin only.

    Not the author's to do, on purpose. A quote carries an appended approval
    history whose whole value is that it cannot be rewritten, and a delete in
    the author's hands would be a rewrite with an extra step.

    Answers 204 with no body. There is nothing left to return, and a caller
    that wants the list refreshes it.
    """
    request = await _load(session, request_id)
    try:
        await service.delete_request(session, request, roles=roles)
    except QuoteError as exc:
        raise _translate(exc) from exc
    logger.info("quote %s deleted by %s", request_id, user.email)


# ── 2. the supplier quotes behind it ───────────────────────────────────


def _supplier_rows(request: QuoteRequest, *, may_edit: bool) -> list[SupplierDetailsOut]:
    """Each offer's supplier, with what their quotation and emails suggest."""
    quotes = list(request.comparison.quotes) if request.comparison is not None else []
    emails = [
        (document.extracted or {}).get("email")
        for document in request.documents
        if str(document.kind) == DocumentKind.SUPPLIER_EMAIL
    ]
    emails = [e for e in emails if e]
    out: list[SupplierDetailsOut] = []
    for quote in quotes:
        details = supplier_details.stored(quote.details)
        document = quote.detail_suggestions or {}
        known = {**document, **{k: v for k, v in details.model_dump().items() if v}}
        theirs = [
            e
            for e in emails
            if supplier_details.belongs_to(e, quote.supplier_name, known, len(quotes) == 1)
        ]
        out.append(
            SupplierDetailsOut(
                supplier_quote_id=quote.id,
                supplier_name=quote.supplier_name,
                is_selected=quote.id == request.selected_supplier_quote_id,
                details=details.model_dump(),
                suggestions=supplier_details.suggestions_for(
                    details,
                    document=document,
                    document_name=quote.file_name,
                    terms={
                        "payment_terms": quote.payment_terms,
                        "incoterm": quote.incoterms,
                        "currency": quote.currency,
                    },
                    emails=theirs,
                ),
                missing=supplier_details.missing(details),
                may_edit=may_edit,
                read_by=document.get("_read_by"),
                read_at=document.get("_read_at"),
                read_dropped=document.get("_dropped") or [],
            )
        )
    # The offer it is priced from first: that is the one being approved.
    out.sort(key=lambda row: not row.is_selected)
    return out


def _details_form(request: QuoteRequest, *, may_edit: bool) -> SupplierDetailsFormOut:
    return SupplierDetailsFormOut(
        groups=[
            {"title": title, "fields": [{"key": k, "label": label} for k, label in fields]}
            for title, fields in supplier_details.GROUPS
        ],
        supplier_types=list(supplier_details.SUPPLIER_TYPES),
        suppliers=_supplier_rows(request, may_edit=may_edit),
    )


@router.get(
    "/{request_id}/supplier-details",
    response_model=SupplierDetailsFormOut,
    summary="Who each supplier is: the form, what is known and what is suggested",
)
async def supplier_details_of(
    request_id: uuid.UUID, user: CurrentUser, roles: CurrentRoles, session: Session
) -> SupplierDetailsFormOut:
    request = await _load(session, request_id)
    may_edit = service.may_add_documents(request, user=user, roles=roles)
    return _details_form(request, may_edit=may_edit)


@router.post(
    "/{request_id}/supplier-quotes/{supplier_quote_id}/details/read",
    response_model=SupplierDetailsFormOut,
    summary="Read who a supplier is off their quotation, with a strong model",
)
async def read_supplier_details(
    request_id: uuid.UUID,
    supplier_quote_id: uuid.UUID,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    model: Model,
    drive: Drive,
) -> SupplierDetailsFormOut:
    """Claude Opus reads the supplier's quotation and emails and offers every
    details field, each checked by our code first (``details_reader``). Kept
    as the offer's suggestions, which it replaces; the confirmed details are
    not touched — the person applies what they want and saves."""
    request = await _load(session, request_id)
    if not service.may_add_documents(request, user=user, roles=roles):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Only the people working this quote can read the details."
        )
    quote = next(
        (q for q in (request.comparison.quotes if request.comparison else [])
         if q.id == supplier_quote_id),
        None,
    )
    if quote is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That supplier quote isn't on this quote.")
    with llm.capture() as calls:
        try:
            reading = await details_reader.read(
                request, quote, model=model, settings=get_settings(), drive=drive
            )
        except ValueError as exc:
            _keep_ai_calls(session, request, user, "supplier_details", calls)
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    _keep_ai_calls(session, request, user, "supplier_details", calls)
    quote.detail_suggestions = reading
    await session.flush()
    logger.info(
        "supplier details for %s on quote %s read by %s for %s",
        quote.supplier_name, request.id, reading.get("_read_by"), user.email,
    )
    return _details_form(
        request, may_edit=service.may_add_documents(request, user=user, roles=roles)
    )


@router.put(
    "/{request_id}/supplier-quotes/{supplier_quote_id}/details",
    response_model=SupplierDetailsFormOut,
    summary="Save who a supplier is",
)
async def save_supplier_details(
    request_id: uuid.UUID,
    supplier_quote_id: uuid.UUID,
    payload: supplier_details.SupplierDetails,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
) -> SupplierDetailsFormOut:
    """The whole set, replaced. Allowed after the quote is sent: who the
    supplier is moves no figure, and the approvers are better for knowing."""
    request = await _load(session, request_id)
    if not service.may_add_documents(request, user=user, roles=roles):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the person the quote belongs to may fill in the supplier's details.",
        )
    quotes = request.comparison.quotes if request.comparison is not None else []
    row = next((q for q in quotes if q.id == supplier_quote_id), None)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="No such supplier quote on this quote."
        )
    row.details = payload.model_dump(mode="json")
    await session.flush()
    logger.info("quote %s: details saved for %s", request.id, row.supplier_name)
    return _details_form(request, may_edit=True)


def _own_mailbox(user) -> str:
    """The caller's mailbox, and only theirs: the picker reads nobody else's."""
    mailbox = user.entra_object_id or user.email
    if not mailbox:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Your account has no mailbox this app can read.",
        )
    return mailbox


def _may_attach_email(request: QuoteRequest, user, roles, mail: MailReader | None) -> None:
    if not service.may_add_documents(request, user=user, roles=roles):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the person the quote belongs to may attach emails to it.",
        )
    if mail is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Reading mail is not set up on this server.",
        )


@router.get(
    "/{request_id}/mailbox",
    response_model=list[MailboxMessageOut],
    summary="Search your own mailbox for the supplier's email",
)
async def search_mailbox(
    request_id: uuid.UUID,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    mail: Mailbox,
    q: Annotated[str | None, Query(max_length=200)] = None,
) -> list[MailboxMessageOut]:
    """The signed-in person's own messages, newest first, or those matching
    ``q`` (sender, subject or text). Only for someone who may add documents to
    this quote; never anybody else's mailbox."""
    request = await _load(session, request_id)
    _may_attach_email(request, user, roles, mail)
    try:
        found = await mail.search(_own_mailbox(user), q, fields=supplier_mail.LIST_FIELDS)
    except MailError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return [MailboxMessageOut(**supplier_mail.listing(m)) for m in found if m.get("id")]


@router.post(
    "/{request_id}/supplier-emails",
    response_model=QuoteRequestOut,
    summary="Attach the supplier's email from your mailbox",
)
async def attach_supplier_email(
    request_id: uuid.UUID,
    payload: SupplierEmailIn,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    mail: Mailbox,
    drive: Drive,
) -> QuoteRequestOut:
    """File the chosen message with the quote, as the original ``.eml``.

    Allowed after the quote is sent, like any supporting document: it moves no
    figure. It goes to the approvers with the next approval request.
    """
    request = await _load(session, request_id)
    _may_attach_email(request, user, roles, mail)
    mailbox = _own_mailbox(user)
    try:
        raw = await mail.full_message(mailbox, payload.message_id)
        names = (
            await mail.attachment_names(mailbox, payload.message_id)
            if raw.get("hasAttachments")
            else []
        )
        content = await mail.mime(mailbox, payload.message_id)
    except MailError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    email = supplier_mail.from_graph(raw, mailbox=mailbox, attachment_names=names)
    try:
        document = await filing.file_upload(
            session,
            drive,
            request,
            kind=DocumentKind.SUPPLIER_EMAIL,
            file_name=supplier_mail.file_name_for(email),
            content=content,
            content_type=supplier_mail.EML_TYPE,
            user=user,
            notes=payload.notes,
        )
    except DriveError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"The email could not be filed in the shared library. {exc}",
        ) from exc
    document.extracted = {"email": email}
    await session.flush()
    return await _out(session, request, user=user, roles=roles)


@router.post(
    "/{request_id}/supplier-quotes",
    response_model=QuoteRequestOut,
    summary="Attach supplier quotes and compare them",
)
async def attach_suppliers(
    request_id: uuid.UUID,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    extractor: Extractor,
    drive: Drive,
    zoho: Zoho,
    files: Annotated[
        list[UploadFile] | None,
        File(description="Supplier quotes: PDF, image, XLSX, CSV or DOCX"),
    ] = None,
    currency: Annotated[
        str | None,
        Form(
            description="The currency these offers are in. Overrides what the reader "
            "makes of the document, for one that does not say or says it badly."
        ),
    ] = None,
) -> QuoteRequestOut:
    """Upload what the suppliers sent.

    ``currency`` is for the document that never names its currency, or names
    it somewhere the reader does not look: a dollar quotation read as nothing
    used to be labelled in the quote's own currency and priced as dirhams.
    Given, it wins over whatever the reader found, and the quote follows it.

    Each document is read by the comparison module's own reader — no model
    behind it, so a regular quote costs nothing and a scan is declined with a
    message saying to type it in (``/supplier-quotes/typed``). The comparison
    is computed and attached; which supplier wins is an approver's decision,
    not this endpoint's.
    """
    request = await _load(session, request_id)
    try:
        service.require_editable(request, user=user, roles=roles)
    except QuoteError as exc:
        raise _translate(exc) from exc

    uploads = files or []
    told = (currency or "").strip().upper()[:3] or None
    if told is not None and not told.isalpha():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{currency!r} is not a currency code.",
        )
    if len(uploads) > MAX_UPLOADS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"At most {MAX_UPLOADS} supplier quotes at a time",
        )

    readables, failures = [], []
    # The bytes exactly as they arrived, kept beside the prepared versions.
    # `prepare` converts a DOCX to text and leaves `Readable.data` empty, so the
    # original is the only thing worth filing — a colleague opening the drive
    # wants the supplier's own document, not our extraction of it.
    originals: dict[str, tuple[bytes, str | None]] = {}
    for upload in uploads:
        name = upload.filename or "unnamed"
        try:
            raw = await upload.read()
            # In a thread: OCR on a scan can take a minute, and the server
            # has other requests to answer meanwhile.
            readables.append(await asyncio.to_thread(prepare, name, raw, upload.content_type))
            originals[name] = (raw, upload.content_type)
        except DocumentError as exc:
            failures.append(f"{name}: {exc}")

    with llm.capture() as calls:
        results = await extractor.read_all(readables)
    _keep_ai_calls(session, request, user, "supplier_quote", calls)

    quotes: list[SupplierQuoteIn] = []
    priceless: list[str] = []
    for readable, result in zip(readables, results, strict=True):
        if isinstance(result, NoPricesError):
            priceless.append(readable.file_name)
            continue
        if isinstance(result, ExtractionError):
            failures.append(f"{readable.file_name}: {result}")
            continue
        if supplier_details.is_our_quotation(readable.text):
            failures.append(
                f"{readable.file_name}: this is our own quotation, not a supplier's "
                f"offer, so it is not priced from. Attach it as another document."
            )
            continue
        quotes.append(
            SupplierQuoteIn(
                supplier_name=(result.supplier_name or readable.file_name)[:200],
                quote_number=_txt(result.quote_number, 100),
                quote_date=_txt(result.quote_date, 40),
                currency=(told or result.currency or request.currency or "AED").upper()[:3],
                validity=_txt(result.validity),
                delivery_time=_txt(result.delivery_time),
                payment_terms=_txt(result.payment_terms),
                warranty=_txt(result.warranty),
                incoterms=_txt(result.incoterms, 60),
                contact=_txt(result.contact, 200),
                discount=_dec(result.discount),
                freight=_dec(result.freight),
                charges=[ChargeIn(**c.model_dump()) for c in result.charges],
                detail_suggestions=result.details,
                tax=_dec(result.tax),
                quoted_total=_dec(result.quoted_total),
                source=QuoteSource.UPLOAD,
                file_name=readable.file_name,
                extraction_note=_txt(result.note),
                items=[
                    SupplierItemIn(
                        description=item.description,
                        part_number=_txt(item.part_number, 120),
                        brand=_txt(item.brand, 120),
                        unit=_txt(item.unit, 40),
                        quantity=_dec(item.quantity) or 0,
                        unit_price=_dec(item.unit_price) or 0,
                        line_total=_dec(item.line_total),
                        lead_time=_txt(item.lead_time),
                    )
                    for item in result.items
                ],
            )
        )

    if not quotes and not priceless:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No supplier quote could be read. " + ("; ".join(failures) or ""),
        )

    if quotes:
        out = await _attach(
            session, request, quotes, originals=originals, failures=failures,
            extractor=extractor, drive=drive, zoho=zoho, user=user, roles=roles,
        )
    else:
        out = None
    filed = await _file_priceless(session, drive, request, priceless, originals, user)
    if out is None:
        await session.flush()
        out = await _out(session, request, user=user, roles=roles)
        out.failed = [
            {"file_name": name, "error": reason}
            for name, _, reason in (f.partition(": ") for f in failures)
        ]
    out.failed.extend(filed)
    return out


async def _file_priceless(
    session: AsyncSession,
    drive: QuoteDrive,
    request: QuoteRequest,
    names: list[str],
    originals: dict[str, tuple[bytes, str | None]],
    user,
) -> list[dict[str, str]]:
    """A datasheet dropped in with the quotes, filed with the quote rather
    than refused: it was looked at and has no prices, so it is not a quote the
    readers failed on, and refusing it only sent people round again. Said back
    beside the failures, marked ``filed`` so the panel shows it as done."""
    filed: list[dict[str, str]] = []
    for name in names:
        raw, content_type = originals[name]
        try:
            document = await filing.file_upload(
                session, drive, request, kind=DocumentKind.TECHNICAL_SPEC,
                file_name=name, content=raw, content_type=content_type, user=user,
            )
        except DriveError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"{name}: could not be filed in the shared library. {exc}",
            ) from exc
        document.extracted = {"read": True, "fields": {}}
        filed.append({
            "file_name": name,
            "error": "No prices in it, so it was filed with the quote as a datasheet.",
            "filed": DocumentKind.TECHNICAL_SPEC.value,
        })
    return filed


@router.post(
    "/{request_id}/supplier-quotes/typed",
    response_model=QuoteRequestOut,
    summary="Attach supplier quotes typed in by hand and compare them",
)
async def attach_typed_suppliers(
    request_id: uuid.UUID,
    payload: TypedSupplierQuotesIn,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    extractor: Extractor,
    drive: Drive,
    zoho: Zoho,
) -> QuoteRequestOut:
    """The offer that came as a photograph, a screenshot or a phone call.

    Typed on the screen into the same shape an uploaded document is read into,
    and compared and attached by the same code — so the quote does not know or
    care which way its supplier prices arrived.
    """
    request = await _load(session, request_id)
    try:
        service.require_editable(request, user=user, roles=roles)
    except QuoteError as exc:
        raise _translate(exc) from exc
    quotes = [q.model_copy(update={"source": QuoteSource.MANUAL}) for q in payload.quotes]
    for quote in quotes:
        if not quote.items:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{quote.supplier_name} has no priced lines.",
            )
    return await _attach(
        session, request, quotes, originals={}, failures=[],
        extractor=extractor, drive=drive, zoho=zoho, user=user, roles=roles,
    )


async def _follow_offer_currency(
    session: AsyncSession,
    request: QuoteRequest,
    quotes: list[SupplierQuoteIn],
    zoho: ZohoBooks,
    failures: list[str],
    *,
    held: list | None = None,
) -> None:
    """The quote takes the supplier's currency, rather than converting theirs.

    A supplier who quotes in dollars is bought in dollars, and the quote that
    follows is priced in dollars — the reference report was, and the user
    asked for it outright. So when every offer attached shares one currency
    and it is not the quote's, the quote switches to it. A quote with nothing
    priced on it yet is simply relabelled; one that already carries figures
    is converted, every one of them, at Zoho's rate, the way the currency
    cell on the summary sheet does it. Offers in mixed currencies leave the
    quote as it is and are converted for the comparison instead — counting
    the offers already ``held``, so a second supplier in another currency
    does not pull the quote away from the first.
    """
    ours = (request.currency or "AED").upper()
    currencies = {(q.currency or ours).upper() for q in [*quotes, *(held or [])]}
    if len(currencies) != 1:
        return
    theirs = currencies.pop()
    if theirs == ours:
        return
    nothing_priced = (
        not request.items
        and not any(
            row.is_active is not False or row.percent is None for row in request.cost_lines
        )
        and not (request.discount or 0)
        and not (request.shipping_charge or 0)
        and not (request.adjustment or 0)
    )
    if nothing_priced:
        request.currency = theirs
        request.fx_rate = None
        request.supplier_currency = None
        logger.info("quote %s: now in %s, as the supplier quotes", request.id, theirs)
        return
    try:
        await service.convert_currency(
            session,
            request,
            to_currency=theirs,
            rates=lambda a, b: zoho_rate(zoho, quote_currency=a, supplier_currency=b),
        )
    except (QuoteError, ZohoError) as exc:
        failures.append(
            f"The quote stays in {ours}: it could not be switched to {theirs} — {exc}"
        )
    except Exception as exc:  # noqa: BLE001 - the comparison still happens, converted
        logger.warning("quote %s: switch to %s failed: %s", request.id, theirs, exc)
        failures.append(f"The quote stays in {ours}: it could not be switched to {theirs}.")


async def _convert_offers(
    request: QuoteRequest, quotes: list[SupplierQuoteIn], zoho: ZohoBooks, failures: list[str]
) -> None:
    """An offer in another currency is compared at Zoho's rate, not at 1.

    The comparison module leaves a foreign quote at a rate of 1 until a
    person sets one, which on its own screen is a prompt. On a quote request
    it was a dollar figure wearing a dirham sign, and the cheapest column.
    So the rate is read here, once per currency, as "units of the quote's
    currency per one of theirs" — the shape the comparison wants. A rate
    Zoho cannot give is said in the failures rather than guessed.
    """
    ours = (request.currency or "AED").upper()
    rates: dict[str, Any] = {}
    for quote in quotes:
        theirs = (quote.currency or ours).upper()
        if theirs == ours or (quote.fx_rate and quote.fx_rate != 1):
            continue
        if theirs not in rates:
            try:
                # quote_currency=theirs gives "1 THEIRS = x OURS": x is what
                # the comparison multiplies their prices by.
                rates[theirs] = (
                    await zoho_rate(zoho, quote_currency=theirs, supplier_currency=ours)
                ).rate
            except (FxUnavailableError, ZohoError) as exc:
                rates[theirs] = None
                failures.append(f"{quote.supplier_name}: quoted in {theirs}, not converted — {exc}")
            except Exception as exc:  # noqa: BLE001 - a comparison at 1 beats none
                rates[theirs] = None
                logger.warning("rate %s->%s for the comparison failed: %s", theirs, ours, exc)
                failures.append(f"{quote.supplier_name}: quoted in {theirs}, not converted.")
        if rates[theirs] is not None:
            quote.fx_rate = rates[theirs]


async def _rebase_comparison(request: QuoteRequest, zoho: ZohoBooks, failures: list[str]) -> bool:
    """Put the comparison back in the quote's own currency, if it has drifted.

    A comparison takes the quote's currency when it is made, and every offer's
    rate is "1 THEIRS in that currency". A quote switched afterwards — to the
    supplier's currency and back, say — left the comparison behind: a GBP
    offer on an AED quote sat at a rate of 1, because against a GBP comparison
    it needs none, and a rate typed in the edit dialog was overwritten with 1
    for the same reason. So the rates are restated against the quote's
    currency: Zoho's, for one left at 1 or quoted in the old currency; a rate
    somebody typed is carried through Zoho's old-to-new rate rather than lost.

    Returns whether anything moved, so the caller knows to work the analysis
    out again. A rate Zoho cannot give is left at 1 and said in ``failures``.
    """
    comparison = request.comparison
    ours = (request.currency or "AED").upper()
    if comparison is None or (comparison.currency or "").upper() == ours:
        return False
    was = (comparison.currency or ours).upper()
    step: Decimal | None = None
    for row in comparison.quotes:
        theirs = (row.currency or was).upper()
        try:
            if theirs == ours:
                row.fx_rate = Decimal(1)
            elif theirs != was and row.fx_rate and row.fx_rate != 1:
                if step is None:
                    step = (await zoho_rate(zoho, quote_currency=was, supplier_currency=ours)).rate
                row.fx_rate = (row.fx_rate * step).quantize(Decimal("0.00000001"))
            else:
                row.fx_rate = (
                    await zoho_rate(zoho, quote_currency=theirs, supplier_currency=ours)
                ).rate
        except (FxUnavailableError, ZohoError) as exc:
            row.fx_rate = Decimal(1)
            failures.append(f"{row.supplier_name}: quoted in {theirs}, not converted — {exc}")
    comparison.currency = ours
    logger.info("quote %s: comparison restated from %s to %s", request.id, was, ours)
    return True


async def _comparison_follows(
    request: QuoteRequest, zoho: ZohoBooks, extractor: QuoteExtractor
) -> None:
    """After the quote's currency has moved, move the comparison with it. The
    currency change itself is done by now and stands: an offer Zoho has no
    rate for is left at 1, which the edit dialog reads as "not set yet"."""
    failures: list[str] = []
    try:
        if await _rebase_comparison(request, zoho, failures):
            await _reanalyse(request, extractor)
    except Exception as exc:  # noqa: BLE001 - the currency switch already happened
        logger.warning("quote %s: comparison could not follow the currency: %s", request.id, exc)
    for note in failures:
        logger.info("quote %s: %s", request.id, note)


async def _reanalyse(request: QuoteRequest, extractor: QuoteExtractor) -> None:
    """Work the comparison out again over the offers it holds now."""
    comparison = request.comparison
    if comparison is None or not comparison.quotes:
        return
    comparison.analysis = await comparison_service.compare(
        extractor,
        [_quote_in_of(q) for q in comparison.quotes],
        currency=comparison.currency,
        ids=[str(q.id) for q in comparison.quotes],
    )
    comparison.analysed_at = datetime.now(UTC)


async def _attach(
    session: AsyncSession,
    request: QuoteRequest,
    quotes: list[SupplierQuoteIn],
    *,
    originals: dict[str, tuple[bytes, str | None]],
    failures: list[str],
    extractor: QuoteExtractor,
    drive: QuoteDrive,
    zoho: ZohoBooks,
    user,
    roles: set[str],
) -> QuoteRequestOut:
    """Add the supplier quotes to the quote's comparison and file the originals.

    Added, not swapped in: the offers come in over days, one supplier at a
    time, and each upload used to make a new comparison holding only itself —
    the earlier offers dropped off the quote, the supplier already chosen sat
    in a comparison the quote no longer had, and the lines nobody could price
    from the new one were typed in by hand.
    """
    held = list(request.comparison.quotes) if request.comparison is not None else []
    kept: list[SupplierQuoteIn] = []
    for quote in quotes:
        if supplier_details.is_own_company(quote.supplier_name):
            failures.append(
                f"{quote.file_name or quote.supplier_name}: read as our own company, "
                f"not a supplier. If it is a supplier's quote, type it in under their name."
            )
        elif quote.file_name and any(row.file_name == quote.file_name for row in held):
            failures.append(
                f"{quote.file_name}: already attached. Remove it first to read it again."
            )
        else:
            kept.append(quote)
    if not kept:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No supplier quote was added. " + "; ".join(failures),
        )
    quotes = kept

    await _follow_offer_currency(session, request, quotes, zoho, failures, held=held)
    if held:
        # The quote may have just changed currency; the offers already on it
        # follow before the new ones are set beside them.
        await _comparison_follows(request, zoho, extractor)
    await _convert_offers(request, quotes, zoho, failures)
    if held:
        comparison = request.comparison
        added = [comparison_service.build_row(q) for q in quotes]
        comparison.quotes.extend(added)
        await session.flush()
        try:
            await _reanalyse(request, extractor)
        except Exception as exc:  # noqa: BLE001 - surfaced, never swallowed
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=f"Could not compare: {exc}"
            ) from exc
    else:
        try:
            comparison = await comparison_service.save(
                session,
                extractor,
                ComparisonIn(
                    title=f"Supplier quotes for {request.title}",
                    reference=request.reference_number,
                    currency=request.currency,
                    quotes=quotes,
                ),
                author=user,
            )
        except Exception as exc:  # noqa: BLE001 - surfaced, never swallowed
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=f"Could not compare: {exc}"
            ) from exc
        added = list(comparison.quotes)
        # The object, not the id: assigning it leaves the relationship loaded,
        # so the response can be built without going back to the database.
        request.comparison = comparison
    request.multiple_supplier_quotes = True

    # File the originals into the task's folder. The library is the store, so
    # a document that cannot be filed is not attached: the whole upload is
    # refused with the reason, and nothing half-done is left behind.
    for saved in added:
        original = originals.get(saved.file_name or "")
        if original is None:
            continue
        try:
            document = await filing.file_upload(
                session,
                drive,
                request,
                kind=DocumentKind.SUPPLIER_QUOTE,
                file_name=saved.file_name or "supplier-quote",
                content=original[0],
                content_type=original[1],
                user=user,
                supplier_quote_id=saved.id,
            )
        except DriveError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"{saved.file_name}: could not be filed in the shared library. {exc}",
            ) from exc
        saved.drive_item_id = document.drive_item_id
        saved.drive_url = document.drive_url

    if failures:
        note = "Could not read: " + "; ".join(failures)
        request.notes = f"{request.notes}\n{note}" if request.notes else note
    await session.flush()
    out = await _out(session, request, user=user, roles=roles)
    # Said back file by file, so the upload panel can put each reason
    # beside the file it belongs to.
    out.failed = [
        {"file_name": name, "error": reason}
        for name, _, reason in (f.partition(": ") for f in failures)
    ]
    return out


@router.post(
    "/{request_id}/select-supplier",
    response_model=QuoteRequestOut,
    summary="Choose the supplier and price the quote from their lines",
)
async def select_supplier(
    request_id: uuid.UUID,
    payload: SupplierChoiceIn,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    zoho: Zoho,
    extractor: Extractor,
) -> QuoteRequestOut:
    """Take one supplier's offer as this quote's own lines.

    Their unit price becomes each line's cost and the selling rate is that
    divided by one less ``markup_percent`` — the margin, as a share of the
    selling price — so the margin is visible on every line from the start.
    Nothing here is final: they are ordinary lines afterwards — edit them, add
    to them, delete them, reprice them, through ``PATCH``.

    Choosing again replaces the lines with the other supplier's, which is what
    choosing means. An approver can overrule the choice when they decide, and
    the lines follow them too.
    """
    request = await _load(session, request_id)
    try:
        await service.select_supplier(
            session,
            request,
            user=user,
            supplier_quote_id=payload.supplier_quote_id,
            margin_percent=payload.markup_percent,
            # A supplier in another currency puts the quote in it; what was
            # already on the quote is restated at Zoho's rate, the one the
            # estimate will be converted at.
            rates=lambda ours, theirs: zoho_rate(
                zoho, quote_currency=ours, supplier_currency=theirs
            ),
            roles=roles,
        )
    except QuoteError as exc:
        raise _translate(exc) from exc
    except ZohoError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not read Zoho Books' currency table to convert the offer.",
        ) from exc
    # Choosing a supplier in another currency moves the quote into it.
    await _comparison_follows(request, zoho, extractor)
    return await _out(session, request, user=user, roles=roles)


@router.post(
    "/{request_id}/select-lines",
    response_model=QuoteRequestOut,
    summary="Price the quote line by line, each line from the supplier chosen for it",
)
async def select_lines(
    request_id: uuid.UUID,
    payload: LineChoiceIn,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    zoho: Zoho,
    extractor: Extractor,
) -> QuoteRequestOut:
    """Several suppliers on one quote: each line from the offer picked for it
    on the comparison's line-by-line table. Replaces the lines, as choosing
    one supplier does; they are ordinary lines afterwards."""
    request = await _load(session, request_id)
    try:
        await service.select_lines(
            session,
            request,
            user=user,
            picks=payload.picks,
            margin_percent=payload.markup_percent,
            rates=lambda ours, theirs: zoho_rate(
                zoho, quote_currency=ours, supplier_currency=theirs
            ),
            roles=roles,
        )
    except QuoteError as exc:
        raise _translate(exc) from exc
    except ZohoError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not read Zoho Books' currency table to convert the offers.",
        ) from exc
    await _comparison_follows(request, zoho, extractor)
    return await _out(session, request, user=user, roles=roles)


# ── 2b. every other document ───────────────────────────────────────────


@router.post(
    "/{request_id}/documents",
    response_model=QuoteRequestOut,
    summary="Upload documents against the quote and file them with the task",
)
async def upload_documents(
    request_id: uuid.UUID,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    extractor: Extractor,
    drive: Drive,
    zoho: Zoho,
    text_model: Model,
    files: Annotated[list[UploadFile], File(description="Any document about this quote")],
    kind: Annotated[
        str, Form(description="What they are: customer_rfq, end_user_po, freight_quote…")
    ] = "other",
    notes: Annotated[str | None, Form()] = None,
) -> QuoteRequestOut:
    """The customer's RFQ, the end user's PO, a courier quote, a datasheet —
    anything that belongs with the quote.

    Each file is put in the task's folder in the shared library and recorded
    on the quote, then read for whatever its kind can give: an RFQ's reference
    and closing date, a courier quote's freight figure. What is read arrives
    as suggestions, never written onto the quote by itself.

    Supplier quotations are the one kind with more to do — they are read into
    prices and compared — so that kind is handed to the supplier-quote route.

    Every other kind may still be added after the quote is sent for approval
    ("Add more files"): it is filed and read, but its suggestions wait until
    the quote is editable again.
    """
    request = await _load(session, request_id)
    try:
        which = DocumentKind(kind.strip().lower())
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{kind!r} is not a document kind. One of: "
            + ", ".join(k.value for k in DocumentKind if k is not DocumentKind.COSTING_REPORT),
        ) from exc
    if which is DocumentKind.COSTING_REPORT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The costing report is filed by the system when the quote is sent.",
        )
    if not files:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Attach a file.")
    if len(files) > MAX_UPLOADS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"At most {MAX_UPLOADS} documents at a time",
        )
    if which is DocumentKind.SUPPLIER_QUOTE:
        return await attach_suppliers(
            request_id, user, roles, session, extractor, drive, zoho, files
        )
    # Any other document may be filed after the quote is sent: it moves no
    # figure. See ``service.may_add_documents``.
    if not service.may_add_documents(request, user=user, roles=roles):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the person the quote belongs to may add files to it.",
        )

    from app.quoting import reading

    for upload in files:
        name = upload.filename or "unnamed"
        content = await upload.read()
        if not content:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=f"{name} is empty."
            )
        try:
            document = await filing.file_upload(
                session,
                drive,
                request,
                kind=which,
                file_name=name,
                content=content,
                content_type=upload.content_type,
                user=user,
                notes=notes,
            )
        except DriveError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"{name}: could not be filed in the shared library. {exc}",
            ) from exc
        if which is DocumentKind.SUPPLIER_EMAIL:
            # Read as an email: who sent it, when, and what it says. A .msg
            # is filed and attached as it is.
            email = supplier_mail.from_eml(content)
            document.extracted = {"email": email} if email else {"read": False}
            continue
        # What the document says, offered rather than applied.
        with llm.capture() as calls:
            await reading.read_into(
                document, request, name, content, upload.content_type, model=text_model
            )
        _keep_ai_calls(session, request, user, "document", calls)
    await session.flush()
    return await _out(session, request, user=user, roles=roles)


@router.post(
    "/{request_id}/documents/{document_id}/apply",
    response_model=QuoteRequestOut,
    summary="Write a document's suggested values onto the quote",
)
async def apply_suggestions(
    request_id: uuid.UUID,
    document_id: uuid.UUID,
    payload: ApplySuggestionsIn,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
) -> QuoteRequestOut:
    """The person accepts what was read. Blank fields are filled; a field
    somebody typed is left alone unless ``overwrite`` says otherwise."""
    from app.quoting import reading

    request = await _load(session, request_id)
    try:
        service.require_editable(request, user=user, roles=roles)
    except QuoteError as exc:
        raise _translate(exc) from exc
    document = next((d for d in request.documents if d.id == document_id), None)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such document")
    try:
        applied = reading.apply(request, document, payload.fields, overwrite=payload.overwrite)
    except QuoteError as exc:
        raise _translate(exc) from exc
    await session.flush()
    logger.info("quote %s: applied %s from %s", request.id, applied, document.file_name)
    return await _out(session, request, user=user, roles=roles)


@router.patch(
    "/{request_id}/documents/{document_id}",
    response_model=QuoteRequestOut,
    summary="Correct a filed document's notes or kind",
)
async def edit_document(
    request_id: uuid.UUID,
    document_id: uuid.UUID,
    payload: DocumentEditIn,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
) -> QuoteRequestOut:
    """A note added late, or a file filed under the wrong kind.

    Allowed to whoever may add documents, at any stage — a note or a kind
    restates no number. Two kinds are the system's and stay as they are: the
    costing report, and a supplier quotation whose prices are on the
    comparison (remove the offer to change that). The file itself, and where
    it was filed, do not move.
    """
    request = await _load(session, request_id)
    if not service.may_add_documents(request, user=user, roles=roles):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="This quote is not yours to edit."
        )
    document = next((d for d in request.documents if d.id == document_id), None)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such document")
    if payload.notes is not None:
        document.notes = payload.notes.strip() or None
    if payload.kind is not None and payload.kind != document.kind:
        try:
            wanted = DocumentKind(payload.kind)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{payload.kind!r} is not a document kind.",
            ) from exc
        fixed = document.kind == DocumentKind.COSTING_REPORT or (
            document.kind == DocumentKind.SUPPLIER_QUOTE and document.supplier_quote_id is not None
        )
        if fixed or wanted in (DocumentKind.COSTING_REPORT, DocumentKind.SUPPLIER_QUOTE):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="The costing report and priced supplier quotations keep their kind. "
                "To add a supplier quotation, upload it as one.",
            )
        document.kind = wanted
    await session.flush()
    return await _out(session, request, user=user, roles=roles)


@router.delete(
    "/{request_id}/documents/{document_id}",
    response_model=QuoteRequestOut,
    summary="Take a document off the quote and out of the folder",
)
async def delete_document(
    request_id: uuid.UUID,
    document_id: uuid.UUID,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    drive: Drive,
    extractor: Extractor,
) -> QuoteRequestOut:
    """Only while the quote is editable, and only for documents a person
    uploaded — the costing report is the system's and is replaced on the
    next send.

    A supplier quotation goes with its prices: the row it was read into
    leaves the comparison, which is worked out again over what is left, and
    if it was the offer this quote was priced from the choice is cleared —
    the lines stay, as ordinary lines, and a supplier has to be chosen again
    before the quote can be sent. With no supplier quotes left the
    comparison itself goes.
    """
    request = await _load(session, request_id)
    try:
        service.require_editable(request, user=user, roles=roles)
    except QuoteError as exc:
        raise _translate(exc) from exc
    document = next((d for d in request.documents if d.id == document_id), None)
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such document")
    if document.kind == DocumentKind.COSTING_REPORT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The costing report is filed by the system and replaced on the next send.",
        )
    if document.kind == DocumentKind.SUPPLIER_QUOTE and document.supplier_quote_id is not None:
        await _detach_supplier_quote(session, request, extractor, document.supplier_quote_id)
    await filing.remove_document(drive, request, document)
    await session.flush()
    return await _out(session, request, user=user, roles=roles)


@router.delete(
    "/{request_id}/supplier-quotes/{supplier_quote_id}",
    response_model=QuoteRequestOut,
    summary="Take one supplier's offer off the comparison",
)
async def remove_supplier_quote(
    request_id: uuid.UUID,
    supplier_quote_id: uuid.UUID,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    drive: Drive,
    extractor: Extractor,
) -> QuoteRequestOut:
    """The offer that was read wrong, typed wrong, or is simply not wanted.

    Its prices leave the comparison, which is worked out again over what is
    left; its document, if it had one, leaves the quote and the folder. If it
    was the offer the quote was priced from, the choice is cleared and the
    lines stay as ordinary lines. Only while the quote is still editable.
    """
    request = await _load(session, request_id)
    try:
        service.require_editable(request, user=user, roles=roles)
    except QuoteError as exc:
        raise _translate(exc) from exc
    if request.comparison is None or not any(
        q.id == supplier_quote_id for q in request.comparison.quotes
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That supplier quote is not on this request's comparison.",
        )
    document = next(
        (d for d in request.documents if d.supplier_quote_id == supplier_quote_id), None
    )
    await _detach_supplier_quote(session, request, extractor, supplier_quote_id)
    if document is not None:
        await filing.remove_document(drive, request, document)
    await session.flush()
    return await _out(session, request, user=user, roles=roles)


@router.put(
    "/{request_id}/supplier-quotes/{supplier_quote_id}",
    response_model=QuoteRequestOut,
    summary="Correct one supplier's offer: its name, terms, charges and lines",
)
async def edit_supplier_quote(
    request_id: uuid.UUID,
    supplier_quote_id: uuid.UUID,
    payload: SupplierQuoteIn,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    extractor: Extractor,
    zoho: Zoho,
) -> QuoteRequestOut:
    """The offer read or typed wrong — a misspelt supplier, a wrong price, a
    term the reader missed — put right in place.

    The quote keeps its id, so its document, the choice of it and the lines
    priced from it all stay attached; the comparison is worked out again over
    the corrected figures. The quote's own lines are not repriced: choosing
    the supplier again does that, deliberately, so a correction never moves a
    price somebody has already set by hand. The exception is the exchange
    rate on the chosen offer: a new one re-costs the lines priced from it,
    at the quote's margin (``service.restate_at_offer_rate``). Only while the
    quote is editable.
    """
    request = await _load(session, request_id)
    try:
        service.require_editable(request, user=user, roles=roles)
    except QuoteError as exc:
        raise _translate(exc) from exc
    comparison = request.comparison
    offers = comparison.quotes if comparison else []
    row = next((q for q in offers if q.id == supplier_quote_id), None)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That supplier quote is not on this request's comparison.",
        )
    if not payload.items:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="An offer needs at least one priced line.",
        )
    # Where it came from is not the editor's to change.
    incoming = payload.model_copy(
        update={
            "supplier_name": payload.supplier_name.strip(),
            "currency": payload.currency.upper(),
            "source": row.source,
            "file_name": row.file_name,
            "detail_suggestions": row.detail_suggestions or {},
        }
    )
    # The dialog asks for "1 GBP in <the quote's currency>", so that is what
    # the comparison must be in before the typed rate can mean anything.
    drift: list[str] = []
    await _rebase_comparison(request, zoho, drift)
    for note in drift:
        logger.info("quote %s: %s", request.id, note)
    ours = (comparison.currency or request.currency or "AED").upper()
    # Zoho's rate, always, and only when there is something to convert: the
    # estimate is converted at Zoho's figure, so costing at any other is how
    # the quote and the estimate came to disagree. A rate sent in is ignored.
    incoming.fx_rate = Decimal(1)
    if incoming.currency != ours:
        failures: list[str] = []
        await _convert_offers(request, [incoming], zoho, failures)
        if failures:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{failures[0]}. Add the currency's rate in Zoho Books and save again.",
            )

    old_name = row.supplier_name
    # The rate the quote's lines were costed at, against the one now typed.
    was_rate = row.fx_rate if (row.currency or "").upper() == incoming.currency else None
    for name in (
        "supplier_name", "quote_number", "quote_date", "currency", "fx_rate", "validity",
        "delivery_time", "payment_terms", "warranty", "incoterms", "contact", "notes",
        "discount", "freight", "tax", "quoted_total", "extraction_note",
    ):
        setattr(row, name, getattr(incoming, name))
    row.charges = [c.model_dump(mode="json") for c in incoming.charges] or None
    row.items.clear()
    row.items.extend(
        SupplierQuoteItem(
            position=position,
            description=item.description,
            part_number=item.part_number,
            brand=item.brand,
            unit=item.unit,
            quantity=item.quantity,
            unit_price=item.unit_price,
            line_total=item.line_total,
            lead_time=item.lead_time,
        )
        for position, item in enumerate(incoming.items)
    )
    # The report names the chosen supplier from the quote's own field when it
    # was filled from this offer — a corrected spelling follows it there.
    if request.supplier_name and request.supplier_name.strip() == (old_name or "").strip():
        request.supplier_name = row.supplier_name
    # A new rate on the chosen offer is a new cost for the lines priced from
    # it — the one thing here that moves the quote's own figures.
    service.restate_at_offer_rate(request, row, was=was_rate, now=row.fx_rate)

    await _reanalyse(request, extractor)
    await session.flush()
    logger.info("quote %s: supplier quote %s corrected", request.id, row.id)
    return await _out(session, request, user=user, roles=roles)


def _quote_in_of(row) -> SupplierQuoteIn:
    """A stored supplier quote as the comparison takes it, so the analysis can
    be worked out again over the rows that remain."""
    return SupplierQuoteIn(
        supplier_name=row.supplier_name,
        quote_number=row.quote_number,
        quote_date=row.quote_date,
        currency=row.currency,
        fx_rate=row.fx_rate,
        validity=row.validity,
        delivery_time=row.delivery_time,
        payment_terms=row.payment_terms,
        warranty=row.warranty,
        incoterms=row.incoterms,
        contact=row.contact,
        notes=row.notes,
        discount=row.discount,
        freight=row.freight,
        charges=[ChargeIn.model_validate(c) for c in row.charges or []],
        detail_suggestions=row.detail_suggestions or {},
        tax=row.tax,
        quoted_total=row.quoted_total,
        source=row.source,
        file_name=row.file_name,
        extraction_note=row.extraction_note,
        items=[
            SupplierItemIn(
                description=item.description,
                part_number=item.part_number,
                brand=item.brand,
                unit=item.unit,
                quantity=item.quantity,
                unit_price=item.unit_price,
                line_total=item.line_total,
                lead_time=item.lead_time,
            )
            for item in row.items
        ],
    )


async def _detach_supplier_quote(
    session: AsyncSession, request: QuoteRequest, extractor: QuoteExtractor, quote_id: uuid.UUID
) -> None:
    """Take one supplier's offer out of the quote's comparison."""
    comparison = request.comparison
    if comparison is None:
        return
    row = next((q for q in comparison.quotes if q.id == quote_id), None)
    if row is None:
        return
    comparison.quotes.remove(row)
    if request.selected_supplier_quote_id == row.id:
        # The lines it priced stay — they are the quote's own now — but the
        # choice is gone, and ``why_not_submit`` will ask for one again.
        request.selected_supplier_quote_id = None
    for item in request.items:
        if item.source_supplier_quote_id == row.id:
            item.source_supplier_quote_id = None
    if comparison.quotes:
        await _reanalyse(request, extractor)
    else:
        request.comparison = None
        request.comparison_id = None
        request.multiple_supplier_quotes = False
        await session.delete(comparison)
    logger.info("quote %s: supplier quote %s removed", request.id, row.supplier_name)


# ── 3. approval ────────────────────────────────────────────────────────


def _quote_link(request: QuoteRequest) -> str:
    """Where to read this quote. Follows the deployment, not a second setting."""
    return f"{get_settings().frontend_url.rstrip('/')}/quote-requests/{request.id}"


async def _notify(
    session: AsyncSession,
    request: QuoteRequest,
    send: Callable[[], Awaitable[Any]],
    *,
    stamp: bool = False,
) -> None:
    """Send a notification. **Never fails the thing it is about.**

    A quote that is approved is approved whether or not the mail went. But a
    silent failure hides the one fact that matters — that nobody was told — so
    what went wrong is kept on the row, where somebody can find it while asking
    about that particular quote.
    """
    if not get_settings().notify_by_email:
        return
    try:
        await send()
        if stamp:
            request.approvers_notified_at = datetime.now(UTC)
        request.notify_error = None
    except Exception as exc:  # noqa: BLE001 - the quote still stands
        logger.warning("notification failed for quote %s: %s", request.id, exc)
        request.notify_error = f"{type(exc).__name__}: {exc}"[:500]
    await session.flush()


def _addresses(*people, without: uuid.UUID | None = None) -> list[str]:
    """Their email addresses, deduplicated, minus whoever caused the event.

    Nobody needs mail about the thing they just did, and a person who is both
    the requester and an approver would otherwise get two copies of it.
    """
    seen: dict[uuid.UUID, str] = {}
    for person in people:
        if person is not None and person.email and person.id != without:
            seen.setdefault(person.id, person.email)
    return list(seen.values())


async def _supplier_emails(
    request: QuoteRequest, drive: QuoteDrive | None, mail: MailReader | None
) -> list[supplier_mail.SupplierEmail]:
    """Each supplier email on the quote: what it says, where it is filed, and
    the original to attach when it can be had.

    The original comes back from the library, or failing that from the
    mailbox it was picked from. Neither is allowed to stop the approval mail:
    the card in the body still says what the supplier wrote.
    """
    out: list[supplier_mail.SupplierEmail] = []
    for document in request.documents:
        if str(document.kind) != DocumentKind.SUPPLIER_EMAIL:
            continue
        email = (document.extracted or {}).get("email") or {
            "subject": document.file_name,
            "body": "",
        }
        content: bytes | None = None
        try:
            if drive is not None and getattr(drive, "enabled", False) and document.drive_item_id:
                content = await drive.download(document.drive_item_id)
            if content is None and mail is not None and email.get("message_id"):
                content = await mail.mime(email["mailbox"], email["message_id"])
        except Exception:  # noqa: BLE001 - the card is still sent
            logger.warning("supplier email %s could not be read back", document.id)
        out.append(
            supplier_mail.SupplierEmail(
                email=email,
                link=document.drive_url,
                content=content,
                file_name=document.file_name,
                content_type=document.content_type or supplier_mail.EML_TYPE,
            )
        )
    return out


async def _notify_approvers(
    session: AsyncSession,
    mailer: QuoteMailer,
    request: QuoteRequest,
    *,
    without: uuid.UUID | None = None,
    report=None,
    drive: QuoteDrive | None = None,
    mail: MailReader | None = None,
    checked: QuoteVerification | None = None,
) -> None:
    """Tell the people who can decide it that it is waiting, with the selling
    & costing report attached so the case is in their hands with the ask, the
    verification report beside it, and the supplier's own emails, formatted in
    the body and attached whole."""
    people = await service.approvers_to_notify(session, request.team_id)
    emails = await _supplier_emails(request, drive, mail)
    chosen = next(
        (
            q
            for q in (request.comparison.quotes if request.comparison is not None else [])
            if q.id == request.selected_supplier_quote_id
        ),
        None,
    )
    details = (
        (chosen.supplier_name, supplier_details.stored(chosen.details)) if chosen else None
    )
    await _notify(
        session,
        request,
        lambda: mailer.send_for_approval(
            request,
            _addresses(*people, without=without),
            link=_quote_link(request),
            report=report,
            supplier_emails=emails,
            supplier=details,
            verification=checked,
        ),
        stamp=True,
    )
    await push_kinds.tell(
        session, push_kinds.QUOTE_APPROVAL, users=people, without=without,
        title=f"Quote to approve: {request.title}",
        body=f"For {request.customer_name}." if request.customer_name else None,
        link=f"/quote-requests/{request.id}",
        about=f"{request.id}:{len(request.reviews)}",
    )


@router.post(
    "/{request_id}/submit", response_model=QuoteRequestOut, summary="Send for approval"
)
async def submit(
    request_id: uuid.UUID,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    mailer: Mailer,
    zoho: Zoho,
    drive: Drive,
    mail: Mailbox,
    model: Model,
    rates: Rates,
    payload: SubmitIn | None = None,
) -> QuoteRequestOut:
    """Hand it to the approvers, and tell them so.

    The people who can decide it are emailed a link straight to the quote,
    the selling & costing report and the verification report as PDFs. Not the
    requester, even when they are also an approver — nobody needs mail about
    the thing they just did.

    **The quote is checked first.** The latest check is used when the figures
    are still the ones it read; otherwise it is run now. Mistakes it found
    stop the send with a 409 unless ``send_anyway`` says the sender has read
    them, and the report then records who sent it on.
    """
    request = await _load(session, request_id)
    try:
        service.require_editable(request, user=user, roles=roles)
        missing = service.why_not_submit(request)
        if missing is not None:
            raise QuoteError(missing)
    except QuoteError as exc:
        raise _translate(exc) from exc

    checked = None
    try:
        checked = await _current_check(
            session, request, user=user, zoho=zoho, model=model, drive=drive, rates=rates
        )
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - a check that cannot run never stops a send
        logger.exception("quote %s could not be verified before sending", request.id)
    if checked is not None:
        mistakes = verification.errors(checked)
        if mistakes and not (payload and payload.send_anyway):
            # Kept, though the send is refused: it was run and paid for, and
            # it is what the sender reads next.
            await session.commit()
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"The check found {len(mistakes)} mistake{'s' if len(mistakes) > 1 else ''}. "
                f"Fix {'them' if len(mistakes) > 1 else 'it'} first, or send it anyway.",
            )
        gaps = verification.gaps(checked)
        explained = ((payload.explanation if payload else None) or "").strip()
        if gaps and len(explained) < 5:
            await session.commit()
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"The check found {len(gaps)} margin gap{'s' if len(gaps) > 1 else ''}: the "
                f"margin shown isn't the margin on the supplier's prices. Say why to send it.",
            )
        if mistakes:
            checked.sent_anyway_by_id, checked.sent_anyway_by = user.id, user
            checked.sent_anyway_at = datetime.now(UTC)
        if gaps:
            # Kept with the check it answers — in its figures, so no column
            # is needed — and printed on the report the approvers are sent.
            checked.figures = {
                **checked.figures,
                "explanation": {
                    "text": explained[:2000],
                    "by": user.display_name,
                    "at": datetime.now(UTC).isoformat(),
                },
            }

    try:
        await service.submit(session, request, user=user, roles=roles)
    except QuoteError as exc:
        raise _translate(exc) from exc

    # The report for this pass: rendered once, filed with the task's other
    # paperwork, and mailed. Neither the filing nor the mail can stop the
    # submission — see ``filing.file_report`` and ``_notify``.
    report = None
    try:
        report = await _report(request, zoho)
        await filing.file_report(
            session,
            drive,
            request,
            content=report_pdf.render(report),
            reference=report.reference,
            user=user,
        )
    except Exception:  # noqa: BLE001 - the approvers are still told
        logger.exception("costing report for quote %s could not be built", request.id)
    await _notify_approvers(
        session,
        mailer,
        request,
        without=user.id,
        report=report,
        drive=drive,
        mail=mail,
        checked=checked,
    )
    return await _out(session, request, user=user, roles=roles)


@router.post(
    "/{request_id}/reviews",
    response_model=QuoteRequestOut,
    summary="Approve, reject, send back, or comment",
)
async def review(
    request_id: uuid.UUID,
    payload: ReviewIn,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    mailer: Mailer,
) -> QuoteRequestOut:
    """An approver's decision, and the requester hears about it.

    ``rework`` sends it back to the requester and the loop goes round again;
    ``comment`` decides nothing and leaves it where it is. Approving a quote with
    several supplier offers means naming the one that won.

    The decision is mailed to whoever raised it and whoever holds it now, from
    the approver's own mailbox — a rejection from a system address is an
    argument nobody can have.
    """
    request = await _load(session, request_id)
    try:
        record = await service.review(
            session,
            request,
            reviewer=user,
            roles=roles,
            action=payload.action,
            note=payload.note,
            selected_supplier_quote_id=payload.selected_supplier_quote_id,
        )
    except QuoteError as exc:
        raise _translate(exc) from exc

    await _notify(
        session,
        request,
        lambda: mailer.send_decision(
            request,
            _addresses(request.created_by, request.assigned_to, without=user.id),
            link=_quote_link(request),
            review=record,
        ),
    )
    if (said := _DECIDED.get(str(record.action))) is not None:
        await push_kinds.tell(
            session, push_kinds.QUOTE_DECISION, users=[request.created_by, request.assigned_to],
            without=user.id, title=f"{said}: {request.title}",
            body=record.note or f"By {user.display_name}.",
            link=f"/quote-requests/{request.id}", about=str(record.id),
        )
    return await _out(session, request, user=user, roles=roles)


@router.post(
    "/{request_id}/negotiate",
    response_model=QuoteRequestOut,
    summary="Reopen an approved quote because the customer came back",
)
async def negotiate(
    request_id: uuid.UUID,
    payload: NegotiationIn,
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    zoho: Zoho,
    rates: Rates,
    mailer: Mailer,
) -> QuoteRequestOut:
    """Another round on a quote that was already approved.

    The round that was approved is kept whole in ``revisions`` — its lines, its
    totals and the win probability it carried — so the next reviewer is arguing
    about numbers they can still see rather than ones somebody remembers. What
    the customer is asking for is recorded in the review history beside them.

    The probability is read again for the new round, because the estimate
    history has moved on since the quote was raised. The old one stays with the
    round it belonged to.
    """
    request = await _load(session, request_id)
    try:
        await service.open_negotiation(
            session, request, user=user, roles=roles, note=payload.note
        )
    except QuoteError as exc:
        raise _translate(exc) from exc

    estimate = await rates.estimate(zoho, customer_name=request.customer_name)
    request.win_probability = estimate.probability
    request.win_basis = estimate.basis
    await session.flush()

    # The approvers are told, because what they approved is about to change and
    # their approval was of the old numbers.
    people = await service.approvers_to_notify(session, request.team_id)
    await _notify(
        session,
        request,
        lambda: mailer.send_decision(
            request,
            _addresses(*people, without=user.id),
            link=_quote_link(request),
            review=request.reviews[-1],
        ),
    )
    return await _out(session, request, user=user, roles=roles)


@router.get(
    "/{request_id}/approvers",
    response_model=list[str],
    summary="Who can decide this quote",
)
async def approvers(
    request_id: uuid.UUID, _: CurrentUser, session: Session
) -> list[str]:
    request = await _load(session, request_id)
    return sorted(u.display_name for u in await service.approvers_for(session, request.team_id))


# ── comments on anything ───────────────────────────────────────────────


@router.post(
    "/{request_id}/comments",
    response_model=CommentOut,
    status_code=status.HTTP_201_CREATED,
    summary="Comment on a field, a line, a supplier quote, or the whole quote",
)
async def add_comment(
    request_id: uuid.UUID,
    payload: CommentIn,
    user: CurrentUser,
    session: Session,
    mailer: Mailer,
) -> CommentOut:
    """Anchored, not floating.

    "This rate looks wrong" is useful on the rate and nearly useless in a list at
    the bottom of the page.

    It is also mailed to the other side of the quote — an approver's question
    goes to the people who own it, and their answer goes back to the approvers.
    A remark nobody is told about is a remark waiting for somebody to happen to
    scroll past it.
    """
    request = await _load(session, request_id)
    try:
        row = await service.comment(
            session,
            request,
            author=user,
            body=payload.body,
            target_type=payload.target_type,
            target_ref=payload.target_ref,
        )
    except QuoteError as exc:
        raise _translate(exc) from exc

    owners = (request.created_by_id, request.assigned_to_id)
    if user.id in owners:
        people = await service.approvers_to_notify(session, request.team_id)
    else:
        people = [request.created_by, request.assigned_to]
    await _notify(
        session,
        request,
        lambda: mailer.send_comment(
            request,
            _addresses(*people, without=user.id),
            link=_quote_link(request),
            comment=row,
        ),
    )

    out = CommentOut.model_validate(row)
    out.author_name = user.display_name
    return out


@router.post(
    "/{request_id}/comments/{comment_id}/resolve",
    response_model=CommentOut,
    summary="Mark a comment dealt with",
)
async def resolve(
    request_id: uuid.UUID, comment_id: uuid.UUID, user: CurrentUser, session: Session
) -> CommentOut:
    request = await _load(session, request_id)
    row = next((c for c in request.comments if c.id == comment_id), None)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="No such comment on this quote"
        )
    await service.resolve_comment(session, row, user=user)
    out = CommentOut.model_validate(row)
    out.author_name = row.author.display_name if row.author else None
    return out


# ── reading ────────────────────────────────────────────────────────────


@router.get("", response_model=list[QuoteSummaryOut], summary="Quote requests")
async def index(
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    team: Annotated[str | None, Query(description="Team handle or id")] = None,
    quote_status: Annotated[QuoteStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[QuoteSummaryOut]:
    """The quotes this person may see: their own, and the ones they decide.

    Not everyone's. Approvers, team leads and managers of a team see that
    team's; a super admin, the CEO or a manager sees all. The rule is the one
    ``may_approve`` uses, so a quote never waits on somebody who cannot see it.
    """
    team_id = None
    if team:
        try:
            team_id = (await teams_service.get_team(session, team)).id
        except TeamError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    rows = await service.listing(
        session,
        team_id=team_id,
        status=quote_status,
        viewer=user,
        viewer_roles=roles,
        limit=limit,
    )
    return [_summary(r, roles) for r in rows]


@router.get("/mine", response_model=list[QuoteSummaryOut], summary="Quotes I raised or owe work on")
async def mine(
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[QuoteSummaryOut]:
    return [
        _summary(r, roles)
        for r in await service.listing(session, mine_for=user.id, limit=limit)
    ]


@router.get(
    "/queue",
    response_model=list[QuoteSummaryOut],
    summary="Approved and waiting to be created in Zoho",
)
async def queue(
    user: CurrentUser,
    roles: CurrentRoles,
    session: Session,
    team: Annotated[str | None, Query(description="Team handle or id")] = None,
    mine_only: Annotated[bool, Query(description="Only the ones assigned to me")] = False,
) -> list[QuoteSummaryOut]:
    """The queue, and where this module stops.

    Nothing pushes to Zoho. The list is live and that step is deliberately a
    later piece of work — these are the quotes that are ready for it.
    """
    team_id = None
    if team:
        try:
            team_id = (await teams_service.get_team(session, team)).id
        except TeamError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    rows = await service.queue(
        session, team_id=team_id, assignee=user.id if mine_only else None
    )
    return [_summary(r, roles) for r in rows]


def _keep_ai_calls(
    session: AsyncSession,
    request: QuoteRequest,
    user: User,
    purpose: str,
    calls: list[llm.ModelCall],
) -> None:
    """File each model call against the quote it was made for."""
    for call in calls:
        session.add(
            QuoteAICall(
                request_id=request.id,
                user_id=user.id,
                # The object, not only the id: the row is read back for the
                # response, and an unloaded relationship is a lazy load.
                user=user,
                purpose=purpose,
                label=(call.label or "")[:500] or None,
                provider=call.provider,
                model=call.model,
                input_tokens=call.input_tokens,
                output_tokens=call.output_tokens,
                cost_usd=call.cost_usd.quantize(Decimal("0.000001")),
                used=call.used,
            )
        )


@router.get("/{request_id}", response_model=QuoteRequestOut, summary="One quote in full")
async def detail(
    request_id: uuid.UUID, user: CurrentUser, roles: CurrentRoles, session: Session
) -> QuoteRequestOut:
    """Everything an approver needs: the quote, its lines and margins, the
    supplier comparison, every comment and the whole review history."""
    return await _out(session, await _load(session, request_id), user=user, roles=roles)


@router.get(
    "/{request_id}/documents/{document_id}/thumbnail",
    summary="A picture of a filed document's first page",
    responses={200: {"content": {"image/jpeg": {}}}, 404: {}},
)
async def document_thumbnail(
    request_id: uuid.UUID,
    document_id: uuid.UUID,
    _: CurrentUser,
    session: Session,
    drive: Drive,
) -> Response:
    """For the cards on the supplier quotes tab: which document is which, at
    a glance. SharePoint draws it; a document it cannot draw is a 404, and
    the card shows an icon instead."""
    request = await _load(session, request_id)
    document = next((d for d in request.documents if d.id == document_id), None)
    if document is None or not document.drive_item_id or not drive.enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No picture")
    try:
        found = await drive.thumbnail(document.drive_item_id)
    except DriveError:
        found = None
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No picture")
    content, media_type = found
    # The file under a document never changes; its picture can be kept.
    return Response(
        content, media_type=media_type, headers={"Cache-Control": "private, max-age=86400"}
    )


@router.get(
    "/{request_id}/items", response_model=list[ItemOut], summary="Just the lines"
)
async def items(request_id: uuid.UUID, _: CurrentUser, session: Session) -> list[ItemOut]:
    return [ItemOut.model_validate(i) for i in (await _load(session, request_id)).items]


@router.get(
    "/{request_id}/reviews", response_model=list[ReviewOut], summary="The review history"
)
async def reviews(request_id: uuid.UUID, _: CurrentUser, session: Session) -> list[ReviewOut]:
    request = await _load(session, request_id)
    out = []
    for row in request.reviews:
        item = ReviewOut.model_validate(row)
        item.reviewer_name = row.reviewer.display_name if row.reviewer else None
        out.append(item)
    return out
