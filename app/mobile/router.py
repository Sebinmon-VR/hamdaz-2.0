"""The phone app's home: which screens this person gets, and what waits there.

**The server decides, not the app.** The features follow the same rules as the
web's menu and routes (module grants, team roles, the finance and payroll
lists), so giving a team a module, or taking it away, changes everyone's phone
at the next opening with no new app in the stores. A feature shown here is only
a door: each route behind it still checks for itself.

What belongs to Presales (its tasks, quotes and suppliers) is shown to Presales
only. A grant made to another team, a super admin's reach, or being a named
approver opens the route, but doesn't put another team's work on the phone; an
approver has "Quotes to approve", which is their part of it.

Everything else the app reads is the web's own API.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access import service as access_service
from app.attendance import service as attendance_service
from app.auth.deps import CurrentUser
from app.books.access import BOOKS_ROLES
from app.core.db import get_session
from app.leave import service as leave_service
from app.mobile.assistant import PhoneAssistant
from app.mobile.assistant_router import get_assistant
from app.mobile.assistant_router import router as assistant_router
from app.models.leave import LeaveRequest, LeaveStatus
from app.models.notification import Notification
from app.models.quotewatch import QuoteMail
from app.models.quoting import QuoteStatus
from app.models.team import Team, TeamMembership
from app.payroll.access import Access as PayrollAccess
from app.quotewatch import offers as quote_offers
from app.quoting import service as quoting_service
from app.roles.deps import CurrentRoles

router = APIRouter(prefix="/app", tags=["phone app"])
router.include_router(assistant_router)
Session = Annotated[AsyncSession, Depends(get_session)]

#: The team whose work the sales screens are.
PRESALES = "presales"


class HomeOut(BaseModel):
    name: str
    email: str
    teams: list[str]
    #: The screens to show, by key.
    features: list[str]
    #: What waits on this person: unread, approvals, leave_to_decide.
    counts: dict[str, int]


@router.get("/home", response_model=HomeOut, summary="The phone app: my screens, and what waits")
async def home(user: CurrentUser, roles: CurrentRoles, session: Session,
               payroll: PayrollAccess,
               assistant: Annotated[PhoneAssistant, Depends(get_assistant)]) -> HomeOut:
    access = await access_service.effective_access(session, user_id=user.id, global_roles=roles)
    modules = {m["key"]: {p["key"] for p in m["pages"]} for m in access["modules"]}
    features, counts = ["holidays", "directory"], {}
    teams = dict((await session.execute(
        select(Team.slug, Team.name).join(TeamMembership, TeamMembership.team_id == Team.id)
        .where(TeamMembership.user_id == user.id, Team.archived_at.is_(None))
        .order_by(Team.name))).tuples().all())
    presales = PRESALES in teams

    if "leave" in modules:
        features.append("leave")
        if await leave_service.is_hr(session, user.id):
            features.append("leave_decide")
            counts["leave_to_decide"] = await session.scalar(
                select(func.count()).select_from(LeaveRequest)
                .where(LeaveRequest.status == LeaveStatus.PENDING)) or 0
    if (await attendance_service.scope_for(session, user, roles)).manages_any:
        features.append("team_attendance")
    if presales and "my_tasks" in modules.get("proposals", ()):
        features.append("tasks")
    if "quote_requests" in modules:
        if presales:
            features += ["quotes", "suppliers", "quotes_found"]
        waiting = 0
        for quote in await quoting_service.listing(
                session, status=QuoteStatus.PENDING_APPROVAL, viewer=user, viewer_roles=roles,
                limit=200):
            may, _ = await quoting_service.may_approve(session, quote, user=user, roles=roles)
            waiting += may
        if waiting or roles & quoting_service.GLOBAL_APPROVERS or (
                quoting_service.NAMED_APPROVER in roles
                or await quoting_service.approver_team_ids(session, user.id)):
            features.append("quote_approvals")
            counts["approvals"] = waiting
    if "projects" in modules:
        features.append("projects")
    if "website_enquiries" in modules:
        features.append("website_enquiries")
    if payroll.can_view:
        features.append("payroll")
    # The Zoho pages took the place of "finance": Zoho refuses us the accounts a
    # profit and loss is made of, so that page could only show an error.
    if roles & BOOKS_ROLES:
        features.append("zoho")
    if await assistant.on():
        features.append("assistant")
        if await assistant.talks():
            features.append("voice")

    counts["unread"] = await session.scalar(
        select(func.count()).select_from(Notification)
        .where(Notification.user_id == user.id, Notification.read_at.is_(None))) or 0
    return HomeOut(name=user.display_name, email=user.email,
                   teams=list(teams.values()), features=features, counts=counts)


class FoundItem(BaseModel):
    description: str | None
    quantity: Any = None
    unit_price: Any = None


class FoundQuote(BaseModel):
    id: uuid.UUID
    received_at: datetime | None
    supplier: str | None
    subject: str | None
    task: str | None
    quote_number: str | None
    currency: str | None
    #: Before tax, when the prices were read.
    total: str | None
    #: The price check's findings, in words; empty when it added up.
    problems: list[str]
    items: list[FoundItem]


@router.get("/quotes-found", response_model=list[FoundQuote],
            summary="The phone app: supplier quotes that came in for my tasks")
async def quotes_found(user: CurrentUser, session: Session,
                       days: Annotated[int, Query(ge=1, le=90)] = 30) -> list[FoundQuote]:
    """The quote watch's finds for this person: in their inbox, or for a task
    that is theirs. Nobody else's, whoever asks."""
    mine = user.email.lower()
    rows = (await session.scalars(
        select(QuoteMail)
        .where(QuoteMail.kind == "quote",
               QuoteMail.received_at >= datetime.now(UTC) - timedelta(days=days),
               or_(func.lower(QuoteMail.owner_email) == mine,
                   func.lower(QuoteMail.mailbox) == mine,
                   QuoteMail.mailboxes.contains([mine])))
        .order_by(QuoteMail.received_at.desc()).limit(100))).all()
    out: list[FoundQuote] = []
    for r in rows:
        read = ((r.offer or {}).get("offers") or [{}])[0]
        check = read.get("check") or {}
        total = quote_offers.before_tax(read) if read else None
        out.append(FoundQuote(
            id=r.id, received_at=r.received_at,
            supplier=read.get("supplier_name") or r.supplier or r.sender_name,
            subject=r.subject, task=(r.task or {}).get("title"),
            quote_number=read.get("quote_number") or r.quote_ref,
            currency=read.get("currency") or None,
            total=str(total) if total is not None else None,
            problems=[*(check.get("sums") or []), *(check.get("differences") or [])],
            items=[FoundItem(description=i.get("description"), quantity=i.get("quantity"),
                             unit_price=i.get("unit_price"))
                   for i in (read.get("items") or [])[:60]]))
    return out
