"""The quote request workflow: who may do what, and when.

The loop, and the rules that keep it honest:

    draft ──submit──> pending approval ──rework──> changes requested ──submit──> …
                            │                              (back to the requester)
                            ├──approve──> approved  (the queue for Zoho)
                            └──reject───> rejected

**A request is editable only when it is with its requester** — in draft or after
a rework. Editing it while approvers are looking would mean they approved
something that no longer exists, which is the failure this whole module exists to
prevent.

**Approvers are the team's ``approver`` role holders**, plus managers and the
CEO. Not the requester: nobody approves their own quote, however senior. Who
is *emailed* the request is a setting (``QuoteApprovalSettings``), by default
the team's approvers and managers and the global managers.

**The requester chooses the supplier; the approver can overrule it.** The
requester attaches what they were sent, picks the offer to quote from, and the
quote is priced from that supplier's lines. An approver who disagrees picks a
different one when they decide, and the quote is repriced from it at the same
margin — approving supplier B while the document still carries supplier A's
prices would approve something nobody wrote. That moves the revision, so what
was approved is visibly not what was submitted.

Nothing here touches Zoho. Approval puts a request in a queue and stops.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.comparison import SupplierQuote, SupplierQuoteItem
from app.models.quoting import (
    EDITABLE_STATUSES,
    CommentTarget,
    ComplianceArea,
    ComplianceStatus,
    CostStage,
    QuoteApprovalSettings,
    QuoteComment,
    QuoteComplianceItem,
    QuoteCostLine,
    QuoteRequest,
    QuoteRequestItem,
    QuoteReview,
    QuoteRevision,
    QuoteStatus,
    QuoteSubmissionField,
    ReviewAction,
    Severity,
)
from app.models.role import Role, UserRole
from app.models.team import Team, TeamMembership
from app.models.user import User
from app.quoting import bidpack, costing
from app.quoting.fx import FxQuote, FxUnavailableError
from app.roles.catalogue import QUOTE_APPROVER, SUPER_ADMIN

logger = logging.getLogger("hamdaz.quoting")

#: Organisation-wide roles that may approve anywhere.
GLOBAL_APPROVERS = frozenset({"super_admin", "ceo", "manager"})
#: Roles held inside the team that may approve its quotes.
#:
#: **Leading a team is not the same as approving its prices.** ``team_lead`` was
#: here and was removed: a lead runs the work, which is a different authority
#: from committing the business to a number in front of a customer. Approving
#: is given deliberately — ``approver`` is the role that exists to say so — or
#: it comes with managing the team. A plain ``member`` never had it.
TEAM_APPROVERS = frozenset({"approver", "team_manager"})
#: Named approvers: specific people, in any team, picked in the approval
#: settings. They decide any team's quote and see what is waiting — but are not
#: auditors of every draft, so they are deliberately not in GLOBAL_APPROVERS.
NAMED_APPROVER = QUOTE_APPROVER


class QuoteError(Exception):
    """A quote operation was refused. Safe to show a user."""


class QuoteNotFoundError(QuoteError):
    pass


class QuotePermissionError(QuoteError):
    pass


# ── who may do what ────────────────────────────────────────────────────


async def team_role_keys(
    session: AsyncSession, *, team_id: uuid.UUID, user_id: uuid.UUID
) -> set[str]:
    keys = await session.scalars(
        select(Role.key)
        .join(TeamMembership, TeamMembership.role_id == Role.id)
        .where(TeamMembership.team_id == team_id, TeamMembership.user_id == user_id)
    )
    return set(keys.all())


async def may_approve(
    session: AsyncSession, request: QuoteRequest, *, user: User, roles: set[str]
) -> tuple[bool, str]:
    """Whether this person may decide this request, and why not if they may not."""
    if request.created_by_id == user.id and not (roles & {"super_admin"}):
        # Not a hierarchy question. A quote reviewed only by the person who wrote
        # it has not been reviewed.
        return False, "You cannot approve a quote you raised yourself."
    if roles & GLOBAL_APPROVERS:
        return True, "Approves anywhere."
    if NAMED_APPROVER in roles:
        return True, "A named quote approver."
    held = await team_role_keys(session, team_id=request.team_id, user_id=user.id)
    if held & TEAM_APPROVERS:
        return True, f"Holds {sorted(held & TEAM_APPROVERS)[0]!r} in this team."
    return False, (
        "Only an approver or manager of this team, or a named quote approver, "
        "may decide a quote."
    )


async def approvers_for(
    session: AsyncSession,
    team_id: uuid.UUID,
    *,
    global_roles: frozenset[str] = GLOBAL_APPROVERS | {NAMED_APPROVER},
) -> list[User]:
    """Everyone who could decide this team's quotes."""
    rows = await session.scalars(
        select(TeamMembership)
        .join(Role, Role.id == TeamMembership.role_id)
        .where(TeamMembership.team_id == team_id, Role.key.in_(TEAM_APPROVERS))
    )
    people = {m.user_id: m.user for m in rows.all()}

    # Selecting the users, not the grant rows: ``UserRole`` has a ``role`` but no
    # ``user``, so reading one off it raised — and the caller that raised hardest
    # was the one mailing the approvers, where the failure is caught and turns
    # into nobody being told.
    globals_ = await session.scalars(
        select(User)
        .join(UserRole, UserRole.user_id == User.id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.key.in_(global_roles))
    )
    for user in globals_.all():
        people.setdefault(user.id, user)
    return list(people.values())


async def approval_settings(session: AsyncSession) -> QuoteApprovalSettings:
    """Who is emailed an approval request. Created with the defaults on first read."""
    row = await session.get(QuoteApprovalSettings, 1)
    if row is None:
        row = QuoteApprovalSettings(id=1)
        session.add(row)
        await session.flush()
        # The timestamps are the database's on insert; read them back now
        # rather than lazily later, which in async is a MissingGreenlet.
        await session.refresh(row)
    return row


async def named_approvers(session: AsyncSession) -> list[User]:
    """Holders of the named-approver role, by name."""
    return list(
        (
            await session.scalars(
                select(User)
                .join(UserRole, UserRole.user_id == User.id)
                .join(Role, Role.id == UserRole.role_id)
                .where(Role.key == NAMED_APPROVER)
                .order_by(User.display_name)
            )
        ).all()
    )


async def set_named_approvers(
    session: AsyncSession, user_ids: list[uuid.UUID], *, actor: User
) -> None:
    """Make the named approvers exactly ``user_ids``: grant the new, revoke the gone.

    Through the role, not a list on the settings row, so it shows on the
    person's roles like any other grant and needs no table of its own.
    """
    from app.roles import service as roles_service  # roles imports nothing of ours

    if await session.scalar(select(Role.id).where(Role.key == NAMED_APPROVER)) is None:
        # Roles are seeded by hand; this one must exist the first time it is used.
        await roles_service.seed_system_roles(session)

    wanted = set(user_ids)
    current = {u.id for u in await named_approvers(session)}
    for user_id in wanted - current:
        user = await session.get(User, user_id)
        if user is None or not user.is_active:
            raise QuoteError("One of the people picked is not an active user.")
        await roles_service.assign_role(
            session, user_id=user_id, role_key=NAMED_APPROVER, granted_by_id=actor.id
        )
    for user_id in current - wanted:
        await roles_service.revoke_role(session, user_id=user_id, role_key=NAMED_APPROVER)


def clean_emails(values: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in values or []:
        value = str(raw).strip().lower()
        if not value:
            continue
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
            raise QuoteError(f"{raw!r} is not an email address.")
        if value not in out:
            out.append(value)
    return out


@dataclass(frozen=True)
class Addressee:
    """An address on the list that is not a person in the system."""

    email: str

    @property
    def id(self) -> uuid.UUID:
        return uuid.uuid5(uuid.NAMESPACE_URL, f"mailto:{self.email}")


async def approvers_to_notify(
    session: AsyncSession, team_id: uuid.UUID
) -> list[User | Addressee]:
    """Who is mailed about this team's quotes, as the approval settings say.

    By default the team's approvers and managers and the global managers:
    not the CEO and not the super admins, who can still decide a quote they
    open. See ``QuoteApprovalSettings``.
    """
    rules = await approval_settings(session)
    team_roles = {
        key
        for key, on in (
            ("approver", rules.notify_team_approvers),
            ("team_manager", rules.notify_team_managers),
        )
        if on
    }
    global_roles = {
        key
        for key, on in (
            ("manager", rules.notify_managers),
            ("ceo", rules.notify_ceo),
            (SUPER_ADMIN, rules.notify_super_admins),
        )
        if on
    }
    # Named approvers are always told: being picked to approve is the reason
    # they are on the list, and one who never hears about a quote is not one.
    global_roles.add(NAMED_APPROVER)
    people: dict[uuid.UUID, User] = {}
    if team_roles:
        rows = await session.scalars(
            select(TeamMembership)
            .join(Role, Role.id == TeamMembership.role_id)
            .where(TeamMembership.team_id == team_id, Role.key.in_(team_roles))
        )
        for membership in rows.all():
            people.setdefault(membership.user_id, membership.user)
    if global_roles:
        found = await session.scalars(
            select(User)
            .join(UserRole, UserRole.user_id == User.id)
            .join(Role, Role.id == UserRole.role_id)
            .where(Role.key.in_(global_roles), User.is_active.is_(True))
        )
        for user in found.all():
            people.setdefault(user.id, user)
    known = {(p.email or "").lower() for p in people.values()}
    extras = [Addressee(e) for e in rules.extra_emails or [] if e.lower() not in known]
    return [*people.values(), *extras]


def require_owner(
    request: QuoteRequest, *, user: User, roles: set[str] | frozenset[str] = frozenset()
) -> None:
    """Whose quote it is — plus a super admin, who holds every access here.

    Separate from the status question deliberately: the two refusals are not the
    same refusal, and one field is allowed to move on a quote that is otherwise
    frozen. See ``require_editable`` and ``may_set_currency``.
    """
    if SUPER_ADMIN in roles:
        return
    if request.created_by_id != user.id and request.assigned_to_id != user.id:
        raise QuotePermissionError("This quote is not yours to edit.")


def may_add_documents(request: QuoteRequest, *, user: User, roles: set[str]) -> bool:
    """Who may file another supporting document, at any stage.

    Like the currency, this is not frozen by submitting. An RFQ addendum, a
    datasheet or a certificate filed beside the quote restates no number, so an
    approver is still deciding the document they were sent. Supplier
    quotations are the exception and stay behind ``require_editable``, because
    they reprice the quote. So does removing a file: what the approvers saw
    stays filed.
    """
    if user.id in (request.created_by_id, request.assigned_to_id):
        return True
    return SUPER_ADMIN in roles


def may_set_currency(request: QuoteRequest, *, user: User, roles: set[str]) -> bool:
    """Who may state the currency.

    Whose quote it is, exactly as for every other write — plus a super admin,
    who holds every access in this module by definition and should not have to
    ask the author to correct a label.

    What is deliberately *not* in this rule is the status. Everything else on a
    quote freezes the moment it is submitted, and should: an approver has to
    decide on the document they were sent. The currency is outside that, because
    nothing in this module converts between currencies — the code is a label on
    figures that are already what they are, so setting it restates no number,
    moves no total and invalidates no approval. Freezing it too would mean
    pulling a quote back out of approval, and re-notifying every approver, to
    correct three letters.
    """
    if user.id in (request.created_by_id, request.assigned_to_id):
        return True
    return SUPER_ADMIN in roles


def require_editable(
    request: QuoteRequest, *, user: User, roles: set[str] | frozenset[str] = frozenset()
) -> None:
    if request.status not in EDITABLE_STATUSES:
        raise QuotePermissionError(
            f"This quote is {request.status.replace('_', ' ')} and cannot be edited. "
            f"Editing it while approvers are looking would mean they approved "
            f"something that no longer exists."
        )
    require_owner(request, user=user, roles=roles)


# ── building one ───────────────────────────────────────────────────────


#: The Zoho-shaped half of the form: what an estimate is.
_ESTIMATE_FIELDS = (
    "title", "customer_name", "customer_id", "contact_person", "reference_number",
    "quote_date", "expiry_date", "currency", "salesperson_name", "place_of_supply",
    "payment_terms", "delivery_terms", "cf_bcd", "cf_portal", "subject", "notes",
    "terms", "reference", "tax_name",
)

#: The bid pack's own half: what a tender asks for and an estimate has no room
#: for. Every one of them nullable — a quote for somebody who rang up and asked
#: for a price fills in none of these and should not be nagged about it.
_BID_FIELDS = (
    "rfp_number", "buying_entity", "line_item_ref", "manufacturer_name",
    "manufacturer_part_number", "manufacturer_class_no", "incoterm_required",
    "incoterm_place", "trade_direction", "freight_currency", "ship_to",
    "requested_delivery_date",
    "delivery_days",
    "country_of_origin", "mode_of_shipment", "bid_validity_days", "bid_reference",
    "technical_verdict", "commercial_verdict", "supplier_currency",
    # The selling & costing report's own facts. See ``app/quoting/report.py``.
    "supplier_name", "supplier_basis", "supplier_route", "end_user_name",
    "recommendation", "report_notes",
)

#: Money and rates. Held apart because they go through ``Decimal`` rather than
#: being assigned as they arrive — a bid price that has been through a float is
#: a bid price with a rounding argument attached.
_DECIMAL_FIELDS = (
    "discount", "shipping_charge", "adjustment", "customs_duty_percent",
    "financing_rate_percent",
)

#: Decimals that mean "not set" when absent, rather than zero. A margin of
#: nothing and no margin at all are different answers: the first prices the bid
#: at cost, the second has not been decided yet.
_NULLABLE_DECIMALS = (
    "fx_rate", "target_markup_percent", "submission_unit_price", "submission_total",
    "walk_away_margin_percent", "comfortable_margin_percent", "tax_percentage",
    # The freight form's charges. Null is "not entered here", not zero: a
    # blank freight box leaves the supplier's own freight row standing.
    "freight_charges", "documentation_charges", "duty_charges",
)


def apply_fields(request: QuoteRequest, payload: dict[str, Any]) -> None:
    """Copy the form fields — the estimate's and the bid's — onto the row."""
    for field in _ESTIMATE_FIELDS + _BID_FIELDS:
        if field in payload:
            setattr(request, field, payload[field])
    for field in _DECIMAL_FIELDS:
        if payload.get(field) is not None:
            setattr(request, field, Decimal(str(payload[field])))
    for field in _NULLABLE_DECIMALS:
        if field in payload:
            value = payload[field]
            setattr(request, field, Decimal(str(value)) if value is not None else None)
    if payload.get("cash_exposure_days") is not None:
        request.cash_exposure_days = int(payload["cash_exposure_days"])
    for field in ("multiple_supplier_quotes", "discloses_principal_price"):
        if payload.get(field) is not None:
            setattr(request, field, bool(payload[field]))


def set_items(request: QuoteRequest, items: list[dict[str, Any]]) -> None:
    """Replace the line items wholesale.

    Replaced rather than merged: a quote's lines are a single document, and a
    partial update would need the caller to track ids that only exist after a
    save, for no benefit anybody asked for.
    """
    request.items = [
        QuoteRequestItem(
            position=position,
            name=item["name"],
            description=item.get("description"),
            item_code=item.get("item_code"),
            brand=item.get("brand"),
            unit=item.get("unit"),
            quantity=Decimal(str(item.get("quantity", 1))),
            rate=Decimal(str(item.get("rate", 0))),
            discount=Decimal(str(item.get("discount", 0))),
            cost_rate=(
                Decimal(str(item["cost_rate"])) if item.get("cost_rate") is not None else None
            ),
            source_supplier_quote_id=item.get("source_supplier_quote_id"),
            units_per_supplier_unit=(
                Decimal(str(item["units_per_supplier_unit"]))
                if item.get("units_per_supplier_unit")
                else None
            ),
        )
        for position, item in enumerate(items)
    ]


#: Details a partial change may set: the form's own fields, not the money
#: (the money moves through margin, charges and lines, which reprice).
CHANGEABLE_DETAILS: Final = frozenset(
    set(_ESTIMATE_FIELDS) - {"currency", "customer_id"} | set(_BID_FIELDS)
)


def _cost_row(row: QuoteCostLine) -> dict[str, Any]:
    return {
        "stage": row.stage, "label": row.label, "basis": row.basis,
        "amount_source": row.amount_source, "source_currency": row.source_currency,
        "amount_base": row.amount_base, "is_principal": row.is_principal,
        "is_firm": row.is_firm, "notes": row.notes, "percent": row.percent,
        "percent_of": row.percent_of, "line_position": row.line_position,
        "per_unit": row.per_unit, "is_active": row.is_active,
    }


def _item_row(item: QuoteRequestItem) -> dict[str, Any]:
    return {
        "name": item.name, "description": item.description, "item_code": item.item_code,
        "brand": item.brand, "unit": item.unit, "quantity": item.quantity, "rate": item.rate,
        "discount": item.discount, "cost_rate": item.cost_rate,
        "source_supplier_quote_id": item.source_supplier_quote_id,
        "units_per_supplier_unit": item.units_per_supplier_unit,
    }


def _find_charge(rows: list[dict[str, Any]], label: str) -> int:
    """The one charge a label names: exactly, else as part of its label."""
    want = label.strip().casefold()
    exact = [i for i, r in enumerate(rows) if (r["label"] or "").strip().casefold() == want]
    if len(exact) == 1:
        return exact[0]
    found = exact or [i for i, r in enumerate(rows) if want in (r["label"] or "").casefold()]
    if len(found) == 1:
        return found[0]
    names = ", ".join(f'"{r["label"]}"' for r in rows) or "none"
    if not found:
        raise QuoteError(f'No charge called "{label}" on this quote. Its charges: {names}.')
    raise QuoteError(f'"{label}" names more than one charge: '
                     + ", ".join(f'"{rows[i]["label"]}"' for i in found) + ".")


def _charge_money(request: QuoteRequest, row: dict[str, Any], change: Any) -> None:
    """A charge's figure or rate, from a change, in the quote's currency."""
    if change.percent is not None:
        row.update(percent=change.percent, percent_of=change.percent_of or "goods",
                   amount_source=None, source_currency=None, amount_base=Decimal(0))
        return
    if change.amount is None:
        return
    ours = (request.currency or "").upper()
    theirs = (change.currency or ours).upper()
    row.update(percent=None, percent_of=None)
    if theirs == ours or not theirs:
        row.update(amount_base=change.amount, amount_source=None, source_currency=None)
        return
    if theirs != (request.supplier_currency or "").upper() or not request.fx_rate:
        raise QuoteError(
            f"This quote has no exchange rate for {theirs}: give the charge in {ours}"
            + (f" or {request.supplier_currency}" if request.supplier_currency else "") + "."
        )
    row.update(amount_source=change.amount, source_currency=theirs, amount_base=Decimal(0))


def apply_changes(request: QuoteRequest, changes: Any) -> list[str]:
    """Change only the parts named: details, the margin, charges, lines.
    Everything else stays. Lines are repriced at the margin when their costs
    or the charges moved, as the Landed cost tab does; a selling price given
    by hand for a line is kept. What changed, in words."""
    done: list[str] = []
    unknown = sorted(set(changes.details) - CHANGEABLE_DETAILS)
    if unknown:
        raise QuoteError(f"Not a detail that can be changed here: {', '.join(unknown)}.")
    if changes.details:
        apply_fields(request, dict(changes.details))
        done.append("details: " + ", ".join(sorted(changes.details)))

    items = [_item_row(i) for i in sorted(request.items, key=lambda i: i.position or 0)]
    rows = [_cost_row(r) for r in sorted(request.cost_lines, key=lambda r: r.position or 0)]
    hand_priced: dict[int, Decimal] = {}
    moved = False
    for change in changes.lines:
        if change.action == "add":
            if not change.name:
                raise QuoteError("A new line needs a name.")
            items.append({"name": change.name, "description": change.description,
                          "item_code": change.item_code, "brand": change.brand,
                          "unit": change.unit, "quantity": change.quantity or Decimal(1),
                          "rate": change.rate or Decimal(0), "discount": Decimal(0),
                          "cost_rate": change.cost_rate, "source_supplier_quote_id": None})
            if change.rate is not None:
                hand_priced[len(items) - 1] = change.rate
            moved = True
            done.append(f"line {len(items)} added ({change.name})")
            continue
        if change.line is None or change.line > len(items):
            raise QuoteError(f"There is no line {change.line}; the quote has {len(items)}.")
        index = change.line - 1
        if change.action == "remove":
            gone = items.pop(index)
            for row in rows:
                position = row["line_position"]
                if position == index:
                    row.update(line_position=None, per_unit=False)
                elif position is not None and position > index:
                    row["line_position"] = position - 1
            hand_priced = {k - (k > index): v for k, v in hand_priced.items() if k != index}
            moved = True
            done.append(f"line {change.line} removed ({gone['name']})")
            continue
        item = items[index]
        for key in ("name", "description", "brand", "item_code", "unit", "quantity",
                    "cost_rate"):
            value = getattr(change, key)
            if value is not None:
                item[key] = value
                moved = moved or key in ("quantity", "cost_rate")
        if change.rate is not None:
            hand_priced[index] = change.rate
        done.append(f"line {change.line} changed")

    for change in changes.charges:
        if change.action == "add":
            row = {"stage": change.stage or CostStage.DESTINATION, "label": change.label,
                   "basis": "Added from chat", "amount_source": None, "source_currency": None,
                   "amount_base": Decimal(0), "is_principal": False, "is_firm": False,
                   "notes": change.notes, "percent": None, "percent_of": None,
                   "line_position": None, "per_unit": False, "is_active": True}
            if change.amount is None and change.percent is None:
                raise QuoteError(f'The charge "{change.label}" needs an amount or a percent.')
            _charge_money(request, row, change)
            rows.append(row)
        else:
            row = rows[_find_charge(rows, change.label)]
            if change.action == "remove":
                rows.remove(row)
                done.append(f'charge "{row["label"]}" removed')
                moved = True
                continue
            if change.action in ("on", "off"):
                row["is_active"] = change.action == "on"
            if change.new_label:
                row["label"] = change.new_label
            if change.stage is not None:
                row["stage"] = change.stage
            if change.notes is not None:
                row["notes"] = change.notes
            _charge_money(request, row, change)
        if change.line is not None:
            if change.line > len(items):
                raise QuoteError(f"There is no line {change.line}; the quote has {len(items)}.")
            row["line_position"] = change.line - 1
            row["per_unit"] = bool(change.per_unit)
        moved = True
        done.append(f'charge "{row["label"]}" {change.action}')

    if changes.lines:
        set_items(request, items)
    if changes.charges or changes.lines:
        set_cost_lines(request, rows)
    margin = changes.margin_percent
    if margin is None and moved and request.target_markup_percent is not None:
        margin = request.target_markup_percent
    if margin is not None:
        priced = reprice_at_margin(request, margin)
        done.append(f"{priced} line(s) priced at {margin}% margin")
    if hand_priced:
        ordered = sorted(request.items, key=lambda i: i.position or 0)
        for index, rate in hand_priced.items():
            ordered[index].rate = rate
        done.append("selling price set by hand on line(s) "
                    + ", ".join(str(i + 1) for i in sorted(hand_priced)))
    return done


def drop_stale_sources(request: QuoteRequest, items: list[dict[str, Any]]) -> None:
    """Forget a line's supplier when that supplier's offer is no longer on the quote.

    The page holds the lines it loaded, and saves them back whole. If an offer
    was removed or replaced in the meantime, its id comes back with them and the
    insert fails on the foreign key. The line itself is still wanted — it is the
    quote's own once priced — so only the link goes, as removing the offer does.
    """
    known = {q.id for q in request.comparison.quotes} if request.comparison else set()
    for item in items:
        source = item.get("source_supplier_quote_id")
        if source is not None and uuid.UUID(str(source)) not in known:
            item["source_supplier_quote_id"] = None


def set_cost_lines(request: QuoteRequest, rows: list[dict[str, Any]]) -> None:
    """Replace the landed-cost build-up, for the same reason the items are.

    Note what is *not* here. The goods are not a row — they come from the
    priced lines, so that repricing from another supplier carries the cost with
    it instead of leaving the old one at the top of the build-up. Duty and
    financing are not rows either; both are arithmetic on figures the request
    already holds. See ``app.quoting.bidpack``.

    **A row quoted in the supplier's currency converts itself.** Where a caller
    gives an amount in a foreign currency and the bid carries a rate for it, the
    figure in the quote's own currency is worked out here rather than accepted.
    Taking both would mean storing one number twice, and the pair would disagree
    the first time the rate was revised — which on a bid that stands for ninety
    days it always is. The quoted figure stays exactly as quoted; it is the
    conversion that is derived.
    """
    request.cost_lines = [
        QuoteCostLine(
            position=position,
            stage=row.get("stage") or CostStage.ORIGIN,
            label=row["label"],
            basis=row.get("basis"),
            amount_source=_decimal_or_none(row.get("amount_source")),
            source_currency=row.get("source_currency"),
            amount_base=_base_amount(request, row),
            is_principal=bool(row.get("is_principal")),
            is_firm=bool(row.get("is_firm")),
            notes=row.get("notes"),
            # A rate rather than a figure. The amount is derived on read — see
            # ``bidpack.landed_cost`` — so nothing stored can go stale.
            percent=_decimal_or_none(row.get("percent")),
            percent_of=(row.get("percent_of") or None) if row.get("percent") is not None else None,
            line_position=row.get("line_position"),
            # Per unit means nothing without a line to count the units of.
            per_unit=bool(row.get("per_unit")) and row.get("line_position") is not None,
            # Off keeps the row on the sheet but out of the price. Missing
            # means on: a caller that never heard of the switch counts its rows.
            is_active=row.get("is_active") is not False,
        )
        for position, row in enumerate(rows)
    ]


def _base_amount(request: QuoteRequest, row: dict[str, Any]) -> Decimal:
    """One cost row in the quote's own currency.

    Converted from the quoted figure where the currencies and a rate line up,
    and otherwise taken as given — which covers the ordinary case of a cost
    that was only ever reckoned in our own money.
    """
    source = _decimal_or_none(row.get("amount_source"))
    currency = (row.get("source_currency") or "").upper()
    rate = request.fx_rate
    if (
        source is not None
        and rate
        and rate > 0
        and currency
        and currency != (request.currency or "").upper()
    ):
        # 1 USD = 3.672501 AED, so an AED figure becomes USD by division.
        return (source / rate).quantize(_PRICE, rounding=ROUND_HALF_UP)
    return Decimal(str(row.get("amount_base") or 0))


def set_compliance(request: QuoteRequest, rows: list[dict[str, Any]]) -> None:
    """Replace the compliance matrix, keeping when each gap was actually closed.

    Replaced wholesale like everything else on the form, but a resolved row
    carries a date somebody will one day want — "when did we clear the ICV
    question" is a real question after a bid is lost. The caller sends the row's
    id back, so the original moment survives a save that touched something else
    entirely. A row with no id is new, and a row newly ticked is stamped now.
    """
    before = {row.id: row.resolved_at for row in request.compliance}
    now = datetime.now(UTC)
    request.compliance = [
        QuoteComplianceItem(
            position=position,
            ref=row.get("ref"),
            area=row.get("area") or ComplianceArea.COMMERCIAL,
            requirement=row["requirement"],
            source_clause=row.get("source_clause"),
            supplier_position=row.get("supplier_position"),
            status=row.get("status") or ComplianceStatus.OPEN,
            severity=row.get("severity"),
            action=row.get("action"),
            owner=row.get("owner"),
            resolved_at=(
                (before.get(row.get("id")) or now) if row.get("resolved") else None
            ),
        )
        for position, row in enumerate(rows)
    ]


def set_submission_fields(request: QuoteRequest, rows: list[dict[str, Any]]) -> None:
    """Replace the portal checklist, keeping when each cell was actually typed."""
    before = {row.id: row.entered_at for row in request.submission_fields}
    now = datetime.now(UTC)
    request.submission_fields = [
        QuoteSubmissionField(
            position=position,
            clause=row.get("clause"),
            label=row["label"],
            destination=row.get("destination"),
            value=row.get("value"),
            note=row.get("note"),
            is_mandatory=bool(row.get("is_mandatory")),
            entered_at=(
                (before.get(row.get("id")) or now) if row.get("entered") else None
            ),
        )
        for position, row in enumerate(rows)
    ]


def _decimal_or_none(value: Any) -> Decimal | None:
    return Decimal(str(value)) if value is not None else None


#: Rates are stored to four places, so a margin produces a price rather than
#: whatever a division happens to leave behind.
_RATE = Decimal("0.0001")
#: A selling price is quoted to the cent — the number a customer sees, and
#: the number Zoho multiplies.
_PRICE = Decimal("0.01")
#: A cost converted from the supplier's currency keeps the column's four
#: places. Rounded to the cent per unit, AED 150 became USD 40.84, and the
#: report's AED column, converted back from that, showed AED 3,149.68 for a
#: supplier who quoted 3,150.00 (QT-001862). A cost is never typed into Zoho,
#: so nothing requires the cent; four places convert back to the fils.
_COST = Decimal("0.0001")


def _cost(value: Decimal) -> Decimal:
    return value.quantize(_COST, rounding=ROUND_HALF_UP)

#: How a selling price is rounded *in the supplier's currency*, before it is
#: converted: to Zoho's ``price_precision`` for that currency, read from
#: /settings/currencies on 5 Nov 2026 — 2 places for AED, USD and the rest,
#: 0 for JPY. A price is built where Zoho builds it (in the supplier's
#: currency, then converted), but it is not rounded any further than Zoho
#: rounds it: a landed cost of 645 at a 20% margin is 806.25, which keeps
#: exactly 20%. Rounding AED to the whole dirham (806, 19.98%) came from one
#: Zoho item priced at 59 by hand, not from anything Zoho does.
_SELL_STEP: Final = {"JPY": Decimal("1")}


def sell_step(currency: str | None) -> Decimal:
    return _SELL_STEP.get((currency or "").upper(), _PRICE)


def supplier_prices(request: QuoteRequest) -> dict[str, tuple[Decimal, str]]:
    """Each line's price on the supplier's own document, in the supplier's
    currency — keyed by the line's id.

    A line remembers which supplier quote it was priced from but not which of
    its rows; the rows are paired in order, and only when the supplier still
    has exactly as many rows as were priced from it, which is what a quote
    priced from one supplier always has. A line added by hand has no supplier
    price and is left out.
    """
    by_line = _supplier_prices_by_line(request)
    return {
        str(item.id): by_line[id(item)][:2] for item in request.items if id(item) in by_line
    }


#: (their unit price, their currency, the offer's rate: one of theirs in ours).
_Source = tuple[Decimal, str, Decimal | None]


_Row = tuple[QuoteRequestItem, SupplierQuoteItem, SupplierQuote, Decimal | None]


def _supplier_rows_by_line(request: QuoteRequest) -> dict[int, _Row]:
    """Each line (keyed by the object) with its row on its supplier's
    document, the offer, and the offer's rate — one of theirs in ours, when
    the comparison is in our currency."""
    if request.comparison is None:
        return {}
    quotes = {str(q.id): q for q in request.comparison.quotes}
    in_ours = (request.comparison.currency or "").upper() == (request.currency or "").upper()
    out: dict[int, _Row] = {}
    by_source: dict[str, list[QuoteRequestItem]] = {}
    for item in sorted(request.items, key=lambda i: i.position or 0):
        if item.source_supplier_quote_id is not None:
            by_source.setdefault(str(item.source_supplier_quote_id), []).append(item)
    for source_id, ours in by_source.items():
        quote = quotes.get(source_id)
        if quote is None or not quote.currency:
            continue
        theirs = sorted(quote.items, key=lambda i: i.position or 0)
        if len(theirs) == len(ours):
            pairs = list(zip(ours, theirs, strict=True))
        else:
            # Priced line by line from several suppliers: only some of this
            # one's rows are on the quote, so each is found by what it is.
            pairs = [(mine, row) for mine in ours if (row := _row_for(mine, theirs)) is not None]
        offer_rate = quote.fx_rate if in_ours and quote.fx_rate and quote.fx_rate > 0 else None
        for mine, row in pairs:
            if row.unit_price is not None:
                out[id(mine)] = (mine, row, quote, offer_rate)
    return out


#: Units by what they measure. A length and a pack are not the same thing
#: counted twice: Norden's AED 32,830 is one 1000 m roll, and times 2,000
#: meters it printed AED 65,660,000 as the supplier's figure (6000155748).
#: Counts and packs are one family on purpose — "Nos" against a supplier's
#: "Box" is usually the same thing labelled loosely, and is left alone.
_UNIT_KINDS: Final = {
    "length": {"m", "mtr", "mtrs", "meter", "meters", "metre", "metres", "lm", "rm",
               "rmt", "km", "ft", "feet", "foot", "yd", "yds", "yard", "yards", "lmt"},
    "weight": {"kg", "kgs", "kilogram", "kilograms", "g", "gm", "gms", "gram", "grams",
               "ton", "tons", "tonne", "tonnes", "lb", "lbs"},
    "volume": {"l", "lt", "ltr", "ltrs", "litre", "litres", "liter", "liters", "ml", "gal",
               "gallon", "gallons"},
    "area": {"m2", "sqm", "sq.m", "sqmt", "sqft", "sq.ft", "ft2"},
    "discrete": {"no", "nos", "no.", "nos.", "number", "numbers", "ea", "each", "pc", "pcs",
                 "piece", "pieces", "unit", "units", "set", "sets", "lot", "lots", "roll",
                 "rolls", "reel", "reels", "drum", "drums", "coil", "coils", "spool", "spools",
                 "box", "boxes", "bx", "carton", "cartons", "ctn", "ctns", "pack", "packs",
                 "pkt", "pkts", "packet", "packets", "pallet", "pallets", "bag", "bags",
                 "case", "cases", "pair", "pairs", "kit", "kits", "bundle", "bundles"},
}


def _unit_kind(unit: str | None) -> str | None:
    word = re.sub(r"\s+", "", (unit or "").casefold())
    return next((kind for kind, words in _UNIT_KINDS.items() if word in words), None)


def units_differ(ours: str | None, theirs: str | None) -> bool:
    """Whether a line's unit measures something else than the supplier's — a
    meter against a roll — so their price is not a price per one of ours."""
    a, b = _unit_kind(ours), _unit_kind(theirs)
    return a is not None and b is not None and a != b


def _tidy(value: Decimal) -> Decimal:
    """To eight places, without the trailing zeros: 32.83, not 32.83000000."""
    value = value.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP).normalize()
    return value.quantize(Decimal(1)) if value.as_tuple().exponent > 0 else value


def _per_our_unit(item: QuoteRequestItem, price: Decimal) -> Decimal:
    """The supplier's price for one of the line's units."""
    factor = item.units_per_supplier_unit
    if factor is None or factor <= 0 or factor == 1:
        return price
    return _tidy(price / factor)


def _supplier_prices_by_line(request: QuoteRequest) -> dict[int, _Source]:
    """``supplier_prices`` keyed by the line object — a line not yet flushed
    has no id, and every such line would share one key — with the offer's
    rate, which the comparison holds even when the quote has lost its own.

    The price is per one of the *line's* units: divided by its conversion
    when it has one. A line in another kind of unit than the supplier's
    (meters against rolls) with no conversion has no supplier price at all —
    multiplying their price per roll by a quantity in meters is the one
    figure that is certainly wrong."""
    out: dict[int, _Source] = {}
    for key, (mine, row, quote, offer_rate) in _supplier_rows_by_line(request).items():
        if mine.units_per_supplier_unit is None and units_differ(mine.unit, row.unit):
            continue
        out[key] = (_per_our_unit(mine, row.unit_price), quote.currency.upper(), offer_rate)
    return out


def supplier_rows(request: QuoteRequest) -> dict[str, dict[str, Any]]:
    """By line id, the supplier's row as they wrote it, for the editor: their
    unit, quantity and price for one, and that price in the quote's currency
    (unrounded), which a units conversion divides to give the line's cost."""
    out: dict[str, dict[str, Any]] = {}
    for mine, row, quote, offer_rate in _supplier_rows_by_line(request).values():
        if mine.id is None:
            continue
        out[str(mine.id)] = {
            "supplier_unit": row.unit,
            "supplier_quantity": row.quantity,
            "supplier_pack_price": row.unit_price,
            "supplier_pack_cost": _their_price_in_ours(
                request, quote, row.unit_price, offer_rate
            ),
        }
    return out


def _their_price_in_ours(
    request: QuoteRequest, quote: SupplierQuote, price: Decimal, offer_rate: Decimal | None
) -> Decimal | None:
    """A supplier's price in the quote's currency, unrounded — at the rate the
    line is costed at: Zoho's for an AED offer on a quote in another currency
    (the rate ``zoho_price`` checks the cost against), else the quote's, else
    the offer's."""
    theirs = (quote.currency or "").upper()
    ours = (request.currency or "").upper()
    if not theirs or theirs == ours:
        return price
    if theirs == ZOHO_BASE and (fx := _zoho_fx(request, theirs, offer_rate)) is not None:
        return _tidy(price / fx)
    if request.fx_rate and request.fx_rate > 0:
        return _tidy(price / request.fx_rate)
    if quote.fx_rate and quote.fx_rate != 1:
        return _tidy(price * quote.fx_rate)
    return None


#: Zoho Books' base currency. An item's price in Zoho is in this currency, and
#: an estimate in any other converts it at Zoho's rate for that currency.
ZOHO_BASE: Final = "AED"
#: Zoho states a rate to six places at most ("1 USD = 3.672501 AED").
_ZOHO_RATE_PLACES = Decimal("0.000001")


@dataclass(frozen=True)
class ZohoPrice:
    """A selling price built the way Zoho builds it, with its working.

    In Zoho an item is priced in AED, to the fils, and an estimate in USD
    converts that price at Zoho's rate and rounds it to the cent. So a line
    bought from an AED supplier on a USD quote is priced in AED: the landed
    cost there (their price, plus the line's charges converted back at the
    same rate), the margin on it, rounded to the fils, then converted. Marking
    up the converted USD cost instead lands a cent a unit away on about a
    third of prices.
    """

    unit: Decimal  # the supplier's price, AED
    currency: str  # theirs: AED
    fx: Decimal  # 1 of ours in AED, Zoho's rate
    charges: Decimal  # the line's landing costs per unit, AED
    landed: Decimal  # unit + charges
    raw: Decimal  # landed ÷ (1 − margin)
    sell: Decimal  # raw, to the fils
    rate: Decimal  # sell ÷ fx, to the cent


def _zoho_fx(request: QuoteRequest, theirs: str, offer_rate: Decimal | None) -> Decimal | None:
    """Zoho's rate for the quote's currency, in AED: the quote's own when it
    holds one for AED, else the line's offer's ("1 AED = 0.272294 USD", read
    from Zoho when the offer was added) turned back into Zoho's six places."""
    own = (request.supplier_currency or "").upper() == theirs
    if own and request.fx_rate and request.fx_rate > 0:
        return request.fx_rate
    if offer_rate and offer_rate > 0 and offer_rate != 1:
        return (Decimal(1) / offer_rate).quantize(_ZOHO_RATE_PLACES, rounding=ROUND_HALF_UP)
    return None


def zoho_fx_for(request: QuoteRequest) -> dict[str, Decimal]:
    """By line id, the rate a line is priced at in Zoho's order — for the
    editor, which prices the same way as a margin is typed."""
    # From the rows, not the prices: a line still waiting for its units
    # conversion has no supplier price yet, and the editor needs the rate to
    # cost it the moment the conversion is typed.
    rows = _supplier_rows_by_line(request)
    ours = (request.currency or "").upper()
    out: dict[str, Decimal] = {}
    for item in request.items:
        found = rows.get(id(item))
        theirs = (found[2].currency or "").upper() if found is not None else ""
        if found is None or theirs != ZOHO_BASE or ours == ZOHO_BASE:
            continue
        fx = _zoho_fx(request, theirs, found[3])
        if fx is not None:
            out[str(item.id)] = fx
    return out


def zoho_price(
    request: QuoteRequest,
    item: QuoteRequestItem,
    landed_each: Decimal | None,
    margin_percent: Decimal,
    *,
    sources: dict[int, _Source] | None = None,
) -> ZohoPrice | None:
    """The line's price in Zoho's order, or ``None`` when the line is priced
    on its cost in the quote's currency instead.

    Only for a line bought in AED on a quote in another currency, whose cost
    is an AED figure: still its supplier's price, or a cost typed in AED in
    the editor (see ``_typed_in_base``). A cost typed in the quote's own
    currency is the figure the person meant, and the price is built on it. A
    line from a supplier in any other currency has no Zoho item price to
    convert, and is priced on its cost.
    """
    if margin_percent >= Decimal(100) or item.cost_rate is None or item.cost_rate <= 0:
        return None
    found = (sources if sources is not None else _supplier_prices_by_line(request)).get(id(item))
    if found is None:
        return None
    unit, theirs, offer_rate = found
    ours = (request.currency or "").upper()
    if theirs != ZOHO_BASE or ours == ZOHO_BASE:
        return None
    fx = _zoho_fx(request, theirs, offer_rate)
    if fx is None:
        return None
    # Still the supplier's price, converted: to four places now, to the cent
    # on a quote costed before that changed.
    if item.cost_rate not in (
        _tidy(unit / fx),
        _cost(unit / fx),
        (unit / fx).quantize(_PRICE, rounding=ROUND_HALF_UP),
    ):
        typed = _typed_in_base(item.cost_rate, fx)
        if typed is None:
            return None
        unit = typed
    # The landed cost each is kept to six places and a cost to eight, so a
    # line with no charges at all can differ by the rounding alone — enough
    # to tip 125.875 to 125.87. Under one step of the six places is nothing.
    extra = (landed_each or item.cost_rate) - item.cost_rate
    charges = extra * fx if abs(extra) >= _EACH_STEP else Decimal(0)
    landed = unit + charges
    raw = sell_at(landed, margin_percent)
    sell = raw.quantize(sell_step(theirs), rounding=ROUND_HALF_UP)
    rate = (sell / fx).quantize(sell_step(ours), rounding=ROUND_HALF_UP)
    return ZohoPrice(unit, theirs, fx, charges, landed, raw, sell, rate)


#: How close a cost, turned back into AED, has to sit to a whole fils to be an
#: AED figure. The editor stores a cost typed in AED as AED ÷ Zoho's rate to
#: eight places, which comes back within 0.00000002; a cost typed in dollars
#: to the cent lands this close to a fils once in five thousand.
_BASE_COST_TOLERANCE: Final = Decimal("0.000001")
#: One step of a line's landed cost each (``bidpack._EACH``).
_EACH_STEP: Final = Decimal("0.000001")


def _typed_in_base(cost: Decimal, fx: Decimal) -> Decimal | None:
    """The AED figure a cost was typed as, when it was typed in AED.

    A cost changed by hand on a USD quote used to be dollars and nothing else,
    so AED 4,889 went in as USD 1,331.24 — already converted, already cut to
    the cent — and 1,331.24 ÷ 0.8 is 1,664.05 where Zoho, pricing the AED
    4,889 first (6,111.25, then ÷ 3.672501), shows 1,664.06 (QT-002004,
    17 Dec 2026). The editor now takes the cost in AED and stores it at eight
    places, and this reads the AED figure back so the line is priced in
    Zoho's order. ``None`` when the cost is not a whole-fils AED amount: it
    was typed in the quote's currency, and is priced there."""
    base = cost * fx
    fils = base.quantize(_PRICE, rounding=ROUND_HALF_UP)
    if fils <= 0 or abs(base - fils) > _BASE_COST_TOLERANCE:
        return None
    return fils


def _row_for(item: QuoteRequestItem, rows: list[SupplierQuoteItem]) -> SupplierQuoteItem | None:
    """The supplier's row a line was priced from: by part number, else by its
    description, as the line was named from it."""
    code = _part_key(item.item_code)
    if code:
        for row in rows:
            if _part_key(row.part_number) == code:
                return row
    name = (item.name or "").strip()
    return next((r for r in rows if (r.description or "").strip()[:_NAME_LIMIT] == name), None)

#: How far a line's cost may sit from the supplier's price, converted, before
#: it is called out: wide enough for a rate rounded to four places, narrow
#: enough for a price converted by hand at 3.625 instead of 3.6725.
_COST_TOLERANCE: Final = Decimal("0.005")


@dataclass(frozen=True)
class CostCheck:
    """A costed line that no attached offer bears out.

    ``offers`` is every offer that quoted the part, as (supplier, their unit
    price, their currency, that price in the quote's currency); empty when no
    supplier quote attached to the quote has the part at all."""

    position: int
    name: str
    cost: Decimal
    offers: tuple[tuple[str, Decimal, str, Decimal], ...]


def _part_key(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").casefold())


def _in_our_currency(request: QuoteRequest, quote: SupplierQuote, unit: Decimal) -> Decimal | None:
    """A supplier's unit price in the quote's currency, at the rate the quote
    is priced at — or the comparison's, when the quote has none."""
    theirs = (quote.currency or "").upper()
    ours = (request.currency or "").upper()
    if not theirs or theirs == ours:
        return unit
    if request.fx_rate and request.fx_rate > 0:
        return (unit / request.fx_rate).quantize(_PRICE, rounding=ROUND_HALF_UP)
    if quote.fx_rate and quote.fx_rate != 1:
        return (unit * quote.fx_rate).quantize(_PRICE, rounding=ROUND_HALF_UP)
    return None


def cost_checks(request: QuoteRequest) -> list[CostCheck]:
    """The costed lines whose cost is not what any attached supplier quoted.

    A line priced from an offer is checked against its own row; any other is
    looked up by part number — on the line's code or in its name — among every
    offer on the quote. A cost one offer bears out passes. One that matches
    none, or a part no attached offer quotes at all, is returned: a cost typed
    by hand, converted in somebody's head, is what an approver cannot see.
    """
    quotes = list(request.comparison.quotes) if request.comparison is not None else []
    linked = supplier_prices(request)
    rows = _supplier_rows_by_line(request)
    by_id = {str(q.id): q for q in quotes}
    out: list[CostCheck] = []
    for position, item in enumerate(sorted(request.items, key=lambda i: i.position or 0), 1):
        cost = item.cost_rate
        if cost is None or cost <= 0:
            continue
        if id(item) in rows and str(item.id) not in linked:
            # In another unit than its supplier's, with no conversion: their
            # price per roll against our cost per meter says nothing. Called
            # out by ``unit_warnings`` instead.
            continue
        candidates: list[tuple[SupplierQuote, Decimal]] = []
        source = by_id.get(str(item.source_supplier_quote_id or ""))
        if source is not None and str(item.id) in linked:
            candidates.append((source, linked[str(item.id)][0]))
        else:
            ours = _part_key(f"{item.item_code or ''} {item.name or ''}")
            for quote in quotes:
                for row in quote.items:
                    part = _part_key(row.part_number)
                    if len(part) >= 5 and part in ours and row.unit_price:
                        candidates.append((quote, row.unit_price))
        offers = []
        for quote, unit in candidates:
            converted = _in_our_currency(request, quote, unit)
            if converted is None:
                continue
            if abs(converted - cost) <= max(_PRICE, converted * _COST_TOLERANCE):
                break
            offers.append((quote.supplier_name, unit, (quote.currency or "").upper(), converted))
        else:
            if offers or not candidates:
                out.append(CostCheck(position, item.name, cost, tuple(offers)))
    return out


def _qty(value: Decimal) -> str:
    if value == value.to_integral():
        return f"{value.normalize():,f}"
    return f"{value:,.4f}".rstrip("0")


def unit_warnings(request: QuoteRequest) -> list[str]:
    """Lines whose unit is not their supplier's.

    With no conversion, the supplier's price cannot be read against the line
    at all — a price per 1000 m roll is not a price per meter — so the cost
    was worked out by hand and nothing checks it. With one, a line that buys
    fewer of the supplier's units than they quoted may be under their minimum
    order: Norden quoted 10 rolls (MOQ 10,000 m) for a line of 2,000 m."""
    out: list[str] = []
    rows = _supplier_rows_by_line(request)
    for position, item in enumerate(sorted(request.items, key=lambda i: i.position or 0), 1):
        found = rows.get(id(item))
        if found is None:
            continue
        _, row, quote, _ = found
        theirs, ours = (row.unit or "").strip(), (item.unit or "").strip()
        factor = item.units_per_supplier_unit
        if factor is None or factor <= 0:
            if units_differ(ours, theirs):
                out.append(
                    f"Line {position}: sold per {ours}, but {quote.supplier_name} prices per "
                    f"{theirs} ({quote.currency} {row.unit_price:,.2f} each). Set how many "
                    f"{ours} make one {theirs} on the line, so the cost comes from their "
                    f"price instead of being worked out by hand."
                )
            continue
        bought = (item.quantity or Decimal(0)) / factor
        if row.quantity and bought < row.quantity:
            out.append(
                f"Line {position}: {_qty(item.quantity or Decimal(0))} {ours} is "
                f"{_qty(bought)} {theirs}, but {quote.supplier_name} quoted "
                f"{_qty(row.quantity)} {theirs}. Confirm they will sell {_qty(bought)} "
                f"(minimum order) before approving."
            )
    return out


#: The quote's own ``name`` is a single line; a supplier's description can be a
#: paragraph. The rest goes to ``description`` rather than being cut off.
_NAME_LIMIT = 500


async def select_supplier(
    session: AsyncSession,
    request: QuoteRequest,
    *,
    user: User,
    supplier_quote_id: uuid.UUID,
    margin_percent: Decimal = Decimal(0),
    rates: Callable[[str, str], Awaitable[FxQuote]] | None = None,
    roles: set[str] | frozenset[str] = frozenset(),
) -> QuoteRequest:
    """Price the quote from one supplier's offer, line by line.

    This is the step that makes a quote submittable. Before it, the supplier
    quotes are an attachment — read, compared, sitting beside the request — and
    the request has no priced lines of its own, so there is nothing for an
    approver to approve.

    **What a supplier charges is a cost, not a price.** Their unit price becomes
    ``cost_rate`` and the selling ``rate`` is that divided by one less the
    margin — ``margin_percent`` is a share of the selling price, so a line
    bought at 100 and sold at 20% is 125, not 120 — and the margin stays
    visible on every line while the quote is being reviewed. A margin of
    nothing is a real answer — it prices the job at cost — and every rate can
    be edited afterwards.

    The lines are replaced, not merged: choosing a supplier means taking their
    prices, and a merge of two suppliers' offers is not a quote from either.

    **The quote takes the supplier's currency.** Priced from a dollar offer,
    it is a dollar quote, with their prices as the costs exactly as written;
    whatever else was on it is restated at Zoho's rate.
    """
    require_editable(request, user=user, roles=roles)
    if request.comparison_id is None:
        raise QuoteError(
            "No supplier quotes are attached to this request yet, so there is "
            "nothing to price it from. Upload them first."
        )

    quote = await session.scalar(
        select(SupplierQuote).where(
            SupplierQuote.id == supplier_quote_id,
            # Scoped to this request's own comparison: a supplier quote from
            # somebody else's request is not an offer on this one.
            SupplierQuote.comparison_id == request.comparison_id,
        )
    )
    if quote is None:
        raise QuoteNotFoundError("That supplier quote is not attached to this request")
    if not quote.items:
        raise QuoteError(
            f"{quote.supplier_name} has no priced lines, so there is nothing to "
            f"quote from. Check what was read from their document."
        )

    # The quote takes the supplier's currency. A supplier who quotes in
    # dollars is bought in dollars, and a quote priced from them is in dollars
    # — the reference report was, and the user asked for it outright. What
    # was already on the quote is restated at Zoho's rate; the lines are then
    # priced in the supplier's own currency, with no rate in the way. It used
    # to convert their prices into whatever the quote happened to be in.
    theirs = (quote.currency or "").upper()
    ours = (request.currency or "").upper()
    if theirs and ours and theirs != ours:
        await _adopt_currency(session, request, theirs, rates=rates, who=quote.supplier_name)

    fx = _pricing_rate(request, quote)
    lines = [_line_from(item, quote, margin_percent, fx=fx) for item in quote.items]
    set_items(request, _carry_over(request, lines))
    request.selected_supplier_quote_id = quote.id
    # Their prices are only half of what they sent. The terms they stated are
    # answers to the customer's own clauses, and carrying them across now is the
    # difference between a compliance matrix built from the document and one
    # built from somebody's memory of it a fortnight later.
    absorb_supplier(request, quote)
    seed_submission_checklist(request)
    # And the costing that follows from the choice: the freight they quoted,
    # VAT on the lines, duty and insurance on an import, the bank's cut on a
    # card purchase — into the empty places only, labelled as what they are.
    house = get_settings()
    costing.seed_tax(request, house)
    costing.seed_costing(request, quote, house)
    # Now that the freight, insurance, duty and bank charges are on the quote,
    # the prices are built on the landed cost, so the margin typed is the
    # gross margin the quote keeps — not a margin over the supplier's price
    # that the landing costs then eat into.
    reprice_at_margin(request, margin_percent)
    await session.flush()
    logger.info(
        "quote %s priced from %s (%d lines, margin %s%%)",
        request.id,
        quote.supplier_name,
        len(quote.items),
        margin_percent,
    )
    return request


async def select_lines(
    session: AsyncSession,
    request: QuoteRequest,
    *,
    user: User,
    picks: list[str],
    margin_percent: Decimal = Decimal(0),
    rates: Callable[[str, str], Awaitable[FxQuote]] | None = None,
    roles: set[str] | None = None,
) -> QuoteRequest:
    """Price the quote line by line, each line from the supplier somebody chose
    for it.

    ``picks`` are the comparison's own item ids — ``"<supplier quote id>-i<n>"``,
    the n-th row of that offer — one per line, in the order the lines should
    be. One supplier rarely quotes everything: Sunaid had the plug and nobody
    else did, the other two parts came from rsuae.com, and with one supplier
    per quote the other lines were typed in by hand.

    One currency among the picks puts the quote in it, as choosing a single
    supplier does. Mixed currencies leave the quote in its own and each offer
    is converted at Zoho's rate. The terms, the checklist and the costing are
    seeded from the supplier carrying most of the cost; freight any other
    chosen supplier stated is added as its own row.
    """
    require_editable(request, user=user, roles=roles)
    if request.comparison is None:
        raise QuoteError("No supplier quotes are attached to this request yet.")
    if not picks:
        raise QuoteError("Choose a supplier for at least one line.")
    offers = {str(q.id): q for q in request.comparison.quotes}
    chosen: list[tuple[SupplierQuote, SupplierQuoteItem]] = []
    for pick in picks:
        quote_id, _, index = pick.rpartition("-i")
        quote = offers.get(quote_id)
        rows = sorted(quote.items, key=lambda i: i.position or 0) if quote else []
        if quote is None or not index.isdigit() or int(index) >= len(rows):
            raise QuoteNotFoundError("A chosen line is not on any supplier quote attached here.")
        chosen.append((quote, rows[int(index)]))

    currencies = {(q.currency or "").upper() for q, _ in chosen} - {""}
    ours = (request.currency or "").upper()
    if len(currencies) == 1 and (theirs := next(iter(currencies))) != ours:
        await _adopt_currency(session, request, theirs, rates=rates, who=chosen[0][0].supplier_name)
        ours = theirs

    # Units of each offer's currency per one of ours, to divide their prices by.
    divisors: dict[str, Decimal] = {}
    for quote, _ in chosen:
        theirs = (quote.currency or ours).upper()
        if theirs in divisors:
            continue
        if theirs == ours:
            divisors[theirs] = Decimal(1)
        elif rates is not None:
            # Zoho's, read now — never one typed on the quote or the offer.
            try:
                divisors[theirs] = (await rates(ours, theirs)).rate
            except FxUnavailableError as exc:
                raise QuoteError(f"No rate from {theirs} to {ours}: {exc}") from exc
        else:
            raise QuoteError(f"{quote.supplier_name} quoted in {theirs} and no rate is available.")

    lines = [
        _line_from(item, quote, margin_percent, fx=divisors[(quote.currency or ours).upper()])
        for quote, item in chosen
    ]
    set_items(request, _carry_over(request, lines))

    weight: dict[str, Decimal] = {}
    for line in lines:
        key = str(line["source_supplier_quote_id"])
        weight[key] = weight.get(key, Decimal(0)) + line["cost_rate"] * (line["quantity"] or 0)
    main = offers[max(weight, key=lambda k: weight[k])]
    request.selected_supplier_quote_id = main.id
    main_currency = (main.currency or ours).upper()
    if main_currency != ours:
        # The bid's rate is the main supplier's, at Zoho's figure: the freight
        # and charges seeded from them are converted at it.
        request.supplier_currency = main_currency
        request.fx_rate = divisors[main_currency]
    absorb_supplier(request, main)
    seed_submission_checklist(request)
    house = get_settings()
    costing.seed_tax(request, house)
    costing.seed_costing(request, main, house)
    for key in weight:
        quote = offers[key]
        if quote is not main:
            costing.add_freight(request, quote, divisor=divisors[(quote.currency or ours).upper()])
    reprice_at_margin(request, margin_percent)
    await session.flush()
    logger.info(
        "quote %s priced line by line from %s (%d lines, margin %s%%)",
        request.id,
        ", ".join(offers[k].supplier_name for k in weight),
        len(lines),
        margin_percent,
    )
    return request


#: The figures on a quote that are money in the quote's currency. Everything
#: here converts when the currency changes; a percentage, a quantity and a
#: supplier's own figure in its own currency do not.
_CENT = Decimal("0.01")


def convert_figures(
    request: QuoteRequest, factor: Decimal, *, source_currency: str | None = None
) -> None:
    """Restate every figure in another currency: multiply by ``factor`` — units
    of the new currency per one of the old — and round to the cent, once.

    Pure arithmetic on the object, so it can be tested without a rate source.
    The tax rates stay: 5% is 5% in any currency. The quantities stay. The
    margin stays, because cost and price move together. A supplier's own figure
    in its own currency stays, because it was never in ours.

    Zoho prices sales lines in the source currency first. Normalise only the
    selling rate at that currency's Zoho precision (``sell_step``) before
    converting it; costs, discounts and every other amount remain ordinary
    money figures.
    """

    def money(value: Decimal | None) -> Decimal | None:
        if value is None:
            return None
        return (value * factor).quantize(_CENT, rounding=ROUND_HALF_UP)

    source_sell_step = sell_step(source_currency)
    for item in request.items:
        source_rate = item.rate or Decimal(0)
        if source_sell_step != _CENT:
            source_rate = source_rate.quantize(source_sell_step, rounding=ROUND_HALF_UP)
        item.rate = money(source_rate) or Decimal(0)
        item.cost_rate = _cost(item.cost_rate * factor) if item.cost_rate is not None else None
        item.discount = money(item.discount) or Decimal(0)
    request.discount = money(request.discount) or Decimal(0)
    request.shipping_charge = money(request.shipping_charge) or Decimal(0)
    request.adjustment = money(request.adjustment) or Decimal(0)
    request.submission_unit_price = money(request.submission_unit_price)
    request.submission_total = money(request.submission_total)
    for row in request.cost_lines:
        row.amount_base = money(row.amount_base) or Decimal(0)


async def convert_currency(
    session: AsyncSession,
    request: QuoteRequest,
    *,
    to_currency: str,
    rates: Callable[[str, str], Awaitable[FxQuote]],
) -> QuoteRequest:
    """Switch the quote to another currency, converting everything on it.

    Changing the code on a quote and leaving the numbers alone is not a change
    of currency, it is a mislabelling — 4,802.40 does not stop being dirhams
    because a dropdown now says USD. So the switch converts, at Zoho's rate,
    because Zoho's is the rate the estimate will be converted at, and rounds to
    the cent, because a customer is quoted cents.

    ``rates(a, b)`` is one unit of ``a`` in ``b``. The factor from old to new
    is one old unit in new units; the supplier rate is restated afterwards so
    "1 USD = 3.672501 AED" stays true of the new currency.
    """
    old = (request.currency or "").upper()
    new = to_currency.strip().upper()
    if old == new:
        return request
    try:
        step = await rates(old, new)
        # Zoho first rounds an item price to the precision of the currency it
        # was quoted in (``sell_step``), then converts it.
        convert_figures(request, step.rate, source_currency=old)
        request.currency = new
        supplier = (request.supplier_currency or "").upper()
        if supplier and supplier != new:
            request.fx_rate = (await rates(new, supplier)).rate
        else:
            request.fx_rate = None
    except FxUnavailableError as exc:
        raise QuoteError(str(exc)) from exc
    await session.flush()
    logger.info("quote %s: %s to %s at %s", request.id, old, new, step.rate)
    return request


#: What a person typed on a line that the supplier's document cannot know,
#: so rebuilding the lines from it does not quietly drop it. The tax used to
#: be here too; it is on the quote now, and a re-price never touches it.
_TYPED_ON_THE_LINE = ("discount",)


def _carry_over(request: QuoteRequest, lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep what was typed on the existing lines when they are rebuilt from the
    supplier's. Matched line for line, in order, when the supplier still has
    the same number of lines — which a re-price from the same supplier always
    does. A different supplier with a different count is a different quote,
    and nothing is carried."""
    old = sorted(request.items, key=lambda i: i.position or 0)
    if len(old) != len(lines):
        return lines
    for was, now in zip(old, lines, strict=True):
        for key in _TYPED_ON_THE_LINE:
            value = getattr(was, key)
            if value is not None and key not in now:
                now[key] = value
    return lines


def _pricing_rate(request: QuoteRequest, quote: SupplierQuote) -> Decimal:
    """Units of the supplier's currency per one unit of the quote's — "1 USD =
    3.672501 AED" — to divide their prices by.

    **The bid's own rate wins.** ``fx_rate`` on the request is the rate the bid
    is costed on — the landed-cost build-up already converts every foreign cost
    row at it — and the lines it is priced from must use the same one, or the
    goods and the freight would be in the same currency at two different rates.
    It used to take the supplier quote's rate alone, which stays at 1 until
    somebody sets it on the comparison, so an AED offer priced a USD quote at
    AED figures wearing a dollar sign; people then converted by hand, in their
    heads, at whatever rate they remembered, and two documents for one job
    disagreed by exactly the difference between 3.66 and 3.6725.

    Same currency, or no rate set anywhere: 1, and their price is our cost.
    """
    theirs = (quote.currency or "").upper()
    ours = (request.currency or "").upper()
    if theirs and ours and theirs != ours and request.fx_rate and request.fx_rate > 0:
        return request.fx_rate
    return Decimal(1)


async def _adopt_currency(
    session: AsyncSession,
    request: QuoteRequest,
    theirs: str,
    *,
    rates: Callable[[str, str], Awaitable[FxQuote]] | None,
    who: str,
) -> None:
    """Switch the quote to the currency of the supplier it is being priced from.

    Relabelled when nothing but the lines — which are about to be replaced —
    is priced on it. Converted at Zoho's rate otherwise, so a freight row
    typed in dirhams is the same money in dollars; that needs a rate source,
    and without one the switch is refused rather than mislabelled.
    """
    ours = (request.currency or "").upper()
    # A switched-off rate holds no money in any currency; anything else does.
    priced = any(
        row.is_active is not False or row.percent is None for row in request.cost_lines
    ) or any(
        (value or Decimal(0)) != 0
        for value in (
            request.discount,
            request.shipping_charge,
            request.adjustment,
            request.submission_unit_price,
            request.submission_total,
        )
    )
    if not priced:
        request.currency = theirs
        request.fx_rate = None
        request.supplier_currency = None
        logger.info("quote %s: now in %s, as %s quotes", request.id, theirs, who)
        return
    if rates is None:
        raise QuoteError(
            f"{who} quoted in {theirs} and this quote is in {ours} with figures already "
            f"on it, and no exchange rate is available to restate them. Switch the "
            f"quote to {theirs} on the summary sheet first."
        )
    await convert_currency(session, request, to_currency=theirs, rates=rates)


def restate_at_offer_rate(
    request: QuoteRequest, quote: SupplierQuote, *, was: Decimal | None, now: Decimal | None
) -> bool:
    """The chosen supplier's rate changed: cost their lines at the new one.

    A quote in dirhams priced from a sterling offer has its costs converted
    once, at whatever rate was set then — Zoho's, usually. A rate typed on the
    offer afterwards ("1 GBP = 4.86 AED, the rate we will actually pay at")
    used to change the comparison and nothing else, so the quote went on
    costing the goods at the old one. Now the lines priced from this offer
    are costed at the new rate, the charges seeded from it follow, and the
    selling prices are rebuilt at the quote's margin.

    Only the rate moves anything. A correction to their prices leaves our
    lines alone, as before — choosing the supplier again does that.
    """
    ours = (request.currency or "").upper()
    theirs = (quote.currency or "").upper()
    if (
        request.selected_supplier_quote_id != quote.id
        or not theirs
        or theirs == ours
        or not now
        or now <= 0
    ):
        return False
    supplier_items = sorted(quote.items, key=lambda i: i.position or 0)
    lines = sorted(
        (i for i in request.items if i.source_supplier_quote_id == quote.id),
        key=lambda i: i.position or 0,
    )
    aligned = len(supplier_items) == len(lines)
    # The rate the lines were *actually* costed at, read off the lines: the
    # offer's stored rate is not it when the rate was typed before the deploy
    # that made it count, or the quote was switched at Zoho's since.
    first = next(
        (
            (line, item)
            for line, item in zip(lines, supplier_items, strict=False)
            if aligned and line.cost_rate and item.unit_price
        ),
        None,
    )
    if first is not None:
        line, item = first
        # Per one of the line's units: a line selling meters off a supplier's
        # price per roll is costed at their price ÷ its conversion.
        price = _per_our_unit(line, item.unit_price)
        if line.cost_rate in (
            _tidy(price * now),
            _cost(price * now),
            (price * now).quantize(_PRICE, rounding=ROUND_HALF_UP),
        ):
            return False
        was = line.cost_rate / price
    elif not was or was <= 0 or was == now:
        return False
    for index, item in enumerate(lines):
        if item.cost_rate is None:
            continue
        unit = _per_our_unit(item, supplier_items[index].unit_price) if aligned else None
        # Their own price times the rate where the lines still pair up; the
        # old cost rescaled where they do not.
        cost = unit * now if unit is not None else item.cost_rate * now / was
        # A line converted from the supplier's unit keeps eight places: four,
        # times 2,000 meters, lose fils.
        item.cost_rate = _tidy(cost) if item.units_per_supplier_unit else _cost(cost)
    suffix = f"– {quote.supplier_name}"
    for row in request.cost_lines:
        if row.basis != "Supplier quotation" or not (row.label or "").endswith(suffix):
            continue
        if row.amount_source is not None and (row.source_currency or "").upper() == theirs:
            row.amount_base = (row.amount_source * now).quantize(_PRICE, rounding=ROUND_HALF_UP)
        elif row.amount_base:
            row.amount_base = (row.amount_base * now / was).quantize(
                _PRICE, rounding=ROUND_HALF_UP
            )
    reprice_at_margin(request, request.target_markup_percent or Decimal(0))
    logger.info(
        "quote %s: %s restated from %s to %s %s per %s",
        request.id, quote.supplier_name, was, now, ours, theirs,
    )
    return True


def reprice_at_margin(request: QuoteRequest, margin_percent: Decimal) -> int:
    """Price every costed line so the quote keeps ``margin_percent`` of its
    selling price *after the landed cost*.

    The margin somebody types is the gross margin — the one the report, the
    walk-away line and the ladder are built on — so it has to be over
    everything it takes to deliver, not over the supplier's price alone, or
    the freight and the duty eat into it and a quote priced "at 25%" keeps
    20. Each line's landed cost is its own: its cost, the charges set against
    that line (per unit where marked), and its share of the bid's freight,
    insurance, duty and bank charges in proportion to what it cost — see
    ``bidpack.LineLanded``. Then

        selling price = landed cost ÷ (1 − margin)

    rounded the way Zoho rounds an item price in the quote's currency. A line
    still at its foreign supplier's price is priced in Zoho's order instead —
    see ``zoho_price``. Costs are untouched; only selling rates move, and a
    line with no cost keeps the price somebody typed. Returns how many lines
    were priced.
    """
    # Built on the models, not on this module, so the import is safe; local
    # because bidpack is the heavier half and most callers never need it.
    from app.quoting import bidpack

    if margin_percent >= Decimal(100):
        raise QuoteError(
            f"A margin of {margin_percent}% has no selling price: the margin is a "
            f"share of the price, so it has to be under 100%."
        )
    request.target_markup_percent = margin_percent
    if bidpack.goods_cost(request) <= 0:
        return 0
    # Each line on its own landed cost: a charge that belongs to one line, or
    # is per unit of it, prices that line and no other.
    landed = bidpack.landed_cost(request)
    step = sell_step(request.currency)
    sources = _supplier_prices_by_line(request)
    priced = 0
    for index, item in enumerate(sorted(request.items, key=lambda i: i.position or 0)):
        if item.cost_rate is None or item.cost_rate <= 0:
            continue
        each = landed.lines[index].each or item.cost_rate * landed.uplift
        # Zoho's order where the line is still at its supplier's price: the
        # margin in their currency, rounded there, then converted.
        zoho = zoho_price(request, item, each, margin_percent, sources=sources)
        item.rate = (
            zoho.rate
            if zoho is not None
            else sell_at(each, margin_percent).quantize(step, rounding=ROUND_HALF_UP)
        )
        priced += 1
    return priced


def sell_at(cost: Decimal, margin_percent: Decimal) -> Decimal:
    """The selling price that keeps ``margin_percent`` of itself:
    ``cost ÷ (1 − margin)``.

    The margin is a share of the selling price — the number a salesperson
    quotes and the one a discount eats into — not a markup on cost. A line
    bought at 100 and sold at a 20% margin is 125: a fifth of 125 is 25, which
    is what was added. Marking up by 20% gives 120, which keeps only 16.67%,
    and a bid priced one way and read the other is short by that difference
    on every line. A margin of 100% or more has no price, so it is refused.
    """
    if margin_percent >= Decimal(100):
        raise QuoteError(
            f"A margin of {margin_percent}% has no selling price: the margin is a "
            f"share of the price, so it has to be under 100%."
        )
    return cost * Decimal(100) / (Decimal(100) - margin_percent)


def _line_from(
    item: SupplierQuoteItem, quote: SupplierQuote, margin_percent: Decimal, *, fx: Decimal
) -> dict[str, Any]:
    """One supplier line as a line of ours, in the request's own currency.

    Built in Zoho's order: the margin goes on in the supplier's currency and
    the price is rounded there to Zoho's precision for that currency — the fils,
    for an AED supplier — and only then converted, to the cent. AED 49 at a 20%
    margin is 61.25, is USD 16.68. The other order — convert the cost,
    then price — lands a cent a unit away, and a quote and its estimate that
    disagree by a cent a unit on every line.
    """
    unit = item.unit_price or Decimal(0)
    sell_theirs = sell_at(unit, margin_percent).quantize(
        sell_step(quote.currency), rounding=ROUND_HALF_UP
    )
    cost = _cost(unit / fx)
    name = (item.description or "").strip() or "Unnamed line"
    return {
        "name": name[:_NAME_LIMIT],
        "description": name if len(name) > _NAME_LIMIT else None,
        "item_code": item.part_number,
        "brand": item.brand,
        "unit": item.unit,
        "quantity": item.quantity,
        "cost_rate": cost,
        # The supplier-currency price, converted, to the cent — rounded before
        # it is ever multiplied by a quantity, since only a price in cents can
        # be typed into Zoho.
        "rate": (sell_theirs / fx).quantize(_PRICE, rounding=ROUND_HALF_UP),
        "source_supplier_quote_id": quote.id,
    }


#: Refs for the compliance rows this module raises by itself, from the terms a
#: supplier stated on their own quotation. Prefixed so they are distinguishable
#: from the rows a person wrote, which are never touched when the supplier
#: changes. Stable, because they are matched on to avoid raising the same row
#: twice when a quote is repriced.
_SUPPLIER_REFS: Final = {
    "currency": "S-CUR",
    "validity": "S-VAL",
    "payment": "S-PAY",
    "warranty": "S-WAR",
    "incoterm": "S-INC",
    "delivery": "S-DEL",
}

#: Payment wording that means we pay before anybody pays us. Not a parser —
#: a list of the phrases suppliers actually use, and a miss costs nothing
#: because the row is raised either way; the match only decides whether it
#: arrives already marked as a deviation or as a question.
_PREPAYMENT_HINTS: Final = (
    "advance", "pre-payment", "prepayment", "proforma", "pro forma",
    "100% with order", "cash with order", "cwo", "before dispatch",
)

#: Wording that means there is no warranty. Deliberately narrow: a false
#: positive here marks a compliant offer as non-compliant, which is worse than
#: leaving a person to read the sentence themselves.
_NO_WARRANTY_HINTS: Final = (
    "no warranty", "not applicable", "n/a", "none", "not offered", "excluded",
)


def _mentions(text: str | None, hints: tuple[str, ...]) -> bool:
    lowered = (text or "").strip().lower()
    return bool(lowered) and any(hint in lowered for hint in hints)


def _incoterm_matches(required: str | None, offered: str | None) -> bool | None:
    """Whether the supplier's Incoterm is the one the RFP demands.

    ``None`` when either side is unstated, which is not the same as a mismatch —
    an unanswered question should arrive as a question.

    Compared on the three-letter term alone. "EXW Telford" and "EXW" are the
    same term and the place is a separate field; comparing the whole string
    would call every quote a deviation.
    """
    if not (required or "").strip() or not (offered or "").strip():
        return None
    return required.strip().split()[0].upper() == offered.strip().split()[0].upper()


def absorb_supplier(request: QuoteRequest, quote: SupplierQuote) -> None:
    """Carry everything the chosen supplier's quotation says onto the bid.

    A supplier quotation is not only prices. It states a currency, a validity, a
    payment term, a warranty position, an Incoterm and a lead time, and every
    one of those is a clause of the RFP that somebody has to answer. Retyping
    them into a compliance matrix by hand is how they get answered from memory
    two weeks later, so they are carried across the moment the supplier is
    chosen — as rows in the matrix, with the supplier's own words in them.

    Three rules keep this from being interference rather than help:

    * **Only blanks are filled.** A field somebody has already answered is left
      exactly as they answered it.
    * **Only rows this module raised are updated.** They are marked with their
      own refs; a row a person wrote is never rewritten when the supplier
      changes, because their judgement is not ours to overwrite.
    * **A status is only asserted where it can be derived.** Where the answer
      needs a human to read a sentence, the row arrives as an open question with
      the sentence in it rather than as a verdict that might be wrong.
    """
    # The money. Carried because every figure in the build-up depends on it,
    # and a bid costed at the wrong rate is wrong in one direction only.
    # The rate is not copied from the offer: the offer's is "1 of theirs in
    # ours" and the quote's is the other way up, and either way it is Zoho's
    # to give — the caller reads it there.
    if (
        quote.currency
        and quote.currency != request.currency
        and not request.supplier_currency
    ):
        request.supplier_currency = quote.currency

    # The manufacturer, when the supplier's lines agree on one. A specified-
    # brand line is won or lost on these matching the RFP character for
    # character, so they are worth carrying and never worth guessing at: if the
    # lines disagree, nothing is filled in.
    if not request.manufacturer_name:
        brands = {(i.brand or "").strip() for i in quote.items if (i.brand or "").strip()}
        if len(brands) == 1:
            request.manufacturer_name = brands.pop()[:200]
    if not request.manufacturer_part_number:
        parts = {
            (i.part_number or "").strip() for i in quote.items if (i.part_number or "").strip()
        }
        if len(parts) == 1:
            request.manufacturer_part_number = parts.pop()[:120]

    if not request.payment_terms and (quote.payment_terms or "").strip():
        request.payment_terms = quote.payment_terms.strip()[:200]
    if not request.delivery_terms and (quote.delivery_time or "").strip():
        request.delivery_terms = quote.delivery_time.strip()

    _seed_supplier_compliance(request, quote)


def _seed_supplier_compliance(request: QuoteRequest, quote: SupplierQuote) -> None:
    """One matrix row per term the supplier stated. See :func:`absorb_supplier`."""
    incoterm = _incoterm_matches(request.incoterm_required, quote.incoterms)
    who = quote.supplier_name

    proposed: list[dict[str, Any]] = []

    if quote.currency and quote.currency != request.currency:
        proposed.append(
            {
                "key": "currency",
                "area": ComplianceArea.COMMERCIAL,
                "requirement": f"Bid currency {request.currency}",
                "position": f"{who} quoted in {quote.currency}.",
                "status": ComplianceStatus.DEVIATION,
                "severity": Severity.MEDIUM,
                "action": (
                    f"Converted at the rate the bid is costed on. The exchange risk "
                    f"between {quote.currency} and {request.currency} is ours for as "
                    f"long as the bid stands."
                ),
            }
        )

    if (quote.validity or "").strip():
        proposed.append(
            {
                "key": "validity",
                "area": ComplianceArea.COMMERCIAL,
                "requirement": (
                    f"Bid validity {request.bid_validity_days} days"
                    if request.bid_validity_days
                    else "Bid validity as the RFP requires"
                ),
                "position": f"{who} states: {quote.validity.strip()}",
                "status": ComplianceStatus.OPEN,
                "severity": Severity.CRITICAL if request.bid_validity_days else None,
                "action": (
                    "Check this against the validity we are offering. Bidding a long "
                    "validity against a short supplier hold is an open position, not a "
                    "rounding difference — get it confirmed in writing before sending."
                ),
            }
        )

    if (quote.payment_terms or "").strip():
        early = _mentions(quote.payment_terms, _PREPAYMENT_HINTS)
        proposed.append(
            {
                "key": "payment",
                "area": ComplianceArea.COMMERCIAL,
                "requirement": "Payment terms as the customer's conditions require",
                "position": f"{who} requires: {quote.payment_terms.strip()}",
                "status": ComplianceStatus.DEVIATION if early else ComplianceStatus.OPEN,
                "severity": Severity.HIGH if early else None,
                "action": (
                    "We pay before we are paid. Price the cost of the money on the "
                    "landed-cost tab and declare the term — it is not ours to hide."
                    if early
                    else "Check against the customer's own payment conditions."
                ),
            }
        )

    if (quote.warranty or "").strip():
        none_offered = _mentions(quote.warranty, _NO_WARRANTY_HINTS)
        proposed.append(
            {
                "key": "warranty",
                "area": ComplianceArea.COMMERCIAL,
                "requirement": "Warranty as the customer's conditions require",
                "position": f"{who} states: {quote.warranty.strip()}",
                "status": (
                    ComplianceStatus.NON_COMPLIANT if none_offered else ComplianceStatus.OPEN
                ),
                "severity": Severity.HIGH if none_offered else None,
                "action": (
                    "Negotiate a warranty, or declare its absence as a deviation. A "
                    "warranty we have not been given is one we would be giving alone."
                    if none_offered
                    else "Check the term against what the customer asks for."
                ),
            }
        )

    if incoterm is not None:
        proposed.append(
            {
                "key": "incoterm",
                "area": ComplianceArea.LOGISTICS,
                "requirement": (
                    f"Incoterm {request.incoterm_required}"
                    + (f", {request.incoterm_place}" if request.incoterm_place else "")
                ),
                "position": f"{who} quoted {quote.incoterms.strip()}.",
                "status": (
                    ComplianceStatus.COMPLIANT if incoterm else ComplianceStatus.DEVIATION
                ),
                "severity": None if incoterm else Severity.HIGH,
                "action": (
                    None
                    if incoterm
                    else "The gap between the two terms is the freight, duty and "
                    "documentation. Build it on the landed-cost tab — this is usually "
                    "the largest single cost on a bid, and the easiest to forget."
                ),
            }
        )

    if (quote.delivery_time or "").strip():
        proposed.append(
            {
                "key": "delivery",
                "area": ComplianceArea.LOGISTICS,
                "requirement": "Delivery, in calendar days from the order",
                "position": f"{who} states: {quote.delivery_time.strip()}",
                "status": ComplianceStatus.OPEN,
                "severity": Severity.MEDIUM,
                "action": (
                    "Turn this into calendar days from the order and put it in the "
                    "delivery field. A supplier's working weeks are not the customer's "
                    "calendar days, and transit and clearance are on top of both."
                ),
            }
        )

    existing = {row.ref: row for row in request.compliance}
    position = len(request.compliance)
    for row in proposed:
        ref = _SUPPLIER_REFS[row["key"]]
        current = existing.get(ref)
        if current is None:
            request.compliance.append(
                QuoteComplianceItem(
                    position=position,
                    ref=ref,
                    area=row["area"],
                    requirement=row["requirement"],
                    source_clause=None,
                    supplier_position=row["position"],
                    status=row["status"],
                    severity=row["severity"],
                    action=row["action"],
                )
            )
            position += 1
            continue
        # The row is already there from an earlier supplier. Their words change;
        # the owner and whatever a person decided about it do not.
        current.supplier_position = row["position"]
        if current.resolved_at is None:
            current.status = row["status"]


def seed_submission_checklist(request: QuoteRequest) -> None:
    """The fields that get filled in wrong, as a checklist to work from.

    Only when the list is empty, so it never lands on top of somebody's work.

    These six are not a guess at what a portal asks for — every portal asks for
    something different. They are the ones that are decided *here*, on this
    screen, and then typed somewhere else by somebody reading from memory: the
    country of origin that gets left on our own country, the unit price that
    gets entered before the rounding was agreed, the part number that has to
    match the RFP character for character. The map from decision to cell is
    worth having precisely because the two live in different systems.
    """
    if request.submission_fields:
        return
    request.submission_fields = [
        QuoteSubmissionField(position=position, label=label, note=note, is_mandatory=True)
        for position, (label, note) in enumerate(
            (
                (
                    "Intend to respond",
                    "Portals default this to no. A bid on a line still set to no is "
                    "not a bid.",
                ),
                (
                    "Unit price",
                    "The rounded figure from the costing, not the computed one.",
                ),
                (
                    "Country of origin",
                    "Where the goods are made, which on a specified-brand line is "
                    "wherever the manufacturer makes them — not where we are.",
                ),
                ("Manufacturer name", "Exactly as the RFP spells it."),
                ("Manufacturer part number", "Exactly as the RFP spells it."),
                (
                    "Delivery, in calendar days",
                    "From the order, including payment clearance, production, transit "
                    "and customs.",
                ),
            )
        )
    ]


def margin_of(request: QuoteRequest) -> Decimal:
    """The margin already on this quote, as a share of its selling price.

    Taken over the whole quote rather than per line, because that is what it is:
    one quote priced at one margin, whatever the individual lines do. Used when
    an approver switches supplier, so the quote is repriced at the margin the
    business chose rather than dropped to cost. In the same terms as the margin
    typed when the supplier was chosen, so pricing the other supplier at it
    gives the quote the same margin it had.
    """
    cost = sum(
        ((i.cost_rate or Decimal(0)) * (i.quantity or Decimal(0)) for i in request.items),
        Decimal(0),
    )
    sell = sum(
        ((i.rate or Decimal(0)) * (i.quantity or Decimal(0)) for i in request.items),
        Decimal(0),
    )
    if cost <= 0 or sell <= 0:
        return Decimal(0)
    return max(((sell - cost) / sell * Decimal(100)).quantize(Decimal("0.01")), Decimal(0))


async def create(
    session: AsyncSession, *, payload: dict[str, Any], author: User, team: Team
) -> QuoteRequest:
    request = QuoteRequest(
        title=payload.get("title") or "Untitled quote",
        customer_name=payload["customer_name"],
        # The objects, not their ids. Assigning ``team_id`` alone leaves ``team``
        # unloaded, and the response builder reading it back is then a lazy
        # SELECT from inside async code — a MissingGreenlet rather than a team.
        team=team,
        created_by=author,
        # Theirs until they hand it over. A rework comes back to a person.
        assigned_to=author,
        status=QuoteStatus.DRAFT,
        # Initialised so they count as loaded, for the same reason.
        items=[],
        reviews=[],
        comments=[],
        revisions=[],
        cost_lines=[],
        compliance=[],
        submission_fields=[],
        # Every collection given at birth, so the response built before the
        # commit never lazy-loads one — see the MissingGreenlet note.
        documents=[],
    )
    apply_fields(request, payload)
    set_items(request, payload.get("items") or [])
    set_cost_lines(request, payload.get("cost_lines") or [])
    set_compliance(request, payload.get("compliance") or [])
    set_submission_fields(request, payload.get("submission_fields") or [])
    session.add(request)
    await session.flush()
    return request


#: Remarks and working notes are separate thoughts, so they read as separate
#: paragraphs rather than one run-on note.
_BLANK_LINE = chr(10) * 2


def _as_date(value: str | None) -> str | None:
    """A SharePoint timestamp as a plain date.

    The list stores dates as full timestamps at midnight UTC. A quote's bid
    closing date is a date, and carrying the time along only invites a timezone
    to shift it by a day.
    """
    return value[:10] if value else None


async def quotes_for_tasks(
    session: AsyncSession, task_ids: list[str]
) -> dict[str, QuoteRequest]:
    """The quotes already raised against these tasks, by task id.

    One query for the whole list rather than one per row: a person with two
    hundred tasks would otherwise wait for two hundred round trips to find out
    that three of them have quotes.
    """
    if not task_ids:
        return {}
    rows = await session.scalars(
        select(QuoteRequest).where(QuoteRequest.source_task_id.in_(task_ids))
    )
    return {r.source_task_id: r for r in rows if r.source_task_id}


#: An RFP or tender number as it appears in a Proposals title. The list is
#: typed by people, so this matches the shapes they actually use — "RFP
#: 6000149233", "Tender No: ABC/2026/44", "ITB-1234" — and gives up rather than
#: guessing when none of them fit. A wrong event number on a bid is worse than
#: an empty one: it is quoted back in every clarification and on the PO.
_RFP_PATTERN: Final = re.compile(
    r"\b(?:RFP|RFQ|ITB|ITT|TENDER|ENQUIRY|ENQ)\b[\s:.#/-]*"
    r"(?:NO\.?|NUMBER|#)?[\s:.#/-]*([A-Z0-9][A-Z0-9/._-]{3,})",
    re.IGNORECASE,
)


def rfp_number_in(title: str | None) -> str | None:
    """The buyer's event number out of a Proposals title, when it is in there."""
    if not title:
        return None
    found = _RFP_PATTERN.search(title)
    return found.group(1).strip(".:/-")[:120] if found else None


def payload_from_task(task: Any) -> dict[str, Any]:
    """A Proposals row as the beginnings of a quote request.

    Only what the list actually knows. Everything else — the lines, the terms,
    the prices — is the point of raising the quote and is not in the task.

    **The customer falls back to the task title when the row has no End User.**
    A fifth of that list is filled in loosely, and refusing to start a quote
    because a column is blank would push people back to raising them by hand.
    The win probability that follows carries its own basis, so an unknown
    customer reads as an unknown customer rather than as a confident number.

    On a tender the row knows more than an estimate has room for: who is buying,
    the event number in its own title, and the date they asked for. Those go to
    the bid pack. The buying entity and the customer are filled from the same
    column deliberately — on a tender they are usually the same organisation,
    and where they are not, the one that is wrong is the one somebody corrects,
    which is cheaper than the one nobody filled in.
    """
    notes = [
        f"{label}: {text.strip()}"
        for label, text in (("Remarks", task.remarks), ("Working notes", task.working_notes))
        if (text or "").strip()
    ]
    end_user = (task.end_user or "").strip()
    return {
        "title": task.title,
        "customer_name": end_user or task.title,
        # Zoho's own custom field for the bid closing date, which the Proposals
        # list has been calling BCD all along.
        "cf_bcd": _as_date(task.bid_closing_date),
        # Their Zoho quote number when the row already has one.
        "reference": (task.quote_no or "").strip()[:60] or None,
        "notes": _BLANK_LINE.join(notes) or None,
        # ── the bid pack's share of the row ────────────────────────────
        "rfp_number": rfp_number_in(task.title),
        "buying_entity": end_user or None,
        # Which portal the enquiry came through, which the list calls the type.
        "cf_portal": (task.current_type or "").strip()[:120] or None,
        # What the customer asked for, not what we will offer — the two are
        # different fields because on tenders the asked-for date has very often
        # already passed by the time the enquiry reaches anybody, and that gap
        # is itself a deviation somebody has to declare.
        "requested_delivery_date": _as_date(task.due_date),
    }


# ── the loop ───────────────────────────────────────────────────────────


def why_not_submit(request: QuoteRequest) -> str | None:
    """What stands between this quote and the approvers, if anything.

    One function rather than a list of checks in ``submit``, because the form
    needs the same answer *before* the button is pressed — a send button that
    only tells you what is missing after you press it is a guess with a delay.
    """
    if not request.items:
        return "A quote needs at least one line before it can be approved."
    if request.multiple_supplier_quotes and request.comparison_id is None:
        return (
            "This quote says several suppliers quoted, but no comparison is "
            "attached. Attach the supplier quotes, or turn the flag off."
        )
    if request.comparison_id is not None and request.selected_supplier_quote_id is None:
        return (
            "Supplier quotes are attached but none has been chosen. Choose the "
            "supplier this quote is priced from before sending it for approval."
        )
    return None


async def submit(
    session: AsyncSession,
    request: QuoteRequest,
    *,
    user: User,
    roles: set[str] | frozenset[str] = frozenset(),
) -> QuoteRequest:
    """Send it to the approvers."""
    require_editable(request, user=user, roles=roles)
    missing = why_not_submit(request)
    if missing is not None:
        raise QuoteError(missing)

    request.status = QuoteStatus.PENDING_APPROVAL
    request.submitted_at = datetime.now(UTC)
    await session.flush()
    return request


def snapshot_of(request: QuoteRequest) -> dict[str, Any]:
    """Everything a later reader needs about the round that is ending.

    Denormalised on purpose. A reviewer looking at round three wants to know
    what round two actually said, and a copy that joins back to the live tables
    would show them what those tables say *now* — which is the one thing it must
    not do.
    """
    return {
        "title": request.title,
        "customer_name": request.customer_name,
        "reference": request.reference,
        "reference_number": request.reference_number,
        "currency": request.currency,
        "status": str(request.status),
        "sub_total": str(request.sub_total),
        "total_excl_tax": str(request.total_excl_tax),
        "tax_total": str(request.tax_total),
        "tax_name": request.tax_name,
        "tax_percentage": (
            str(request.tax_percentage) if request.tax_percentage is not None else None
        ),
        "total": str(request.total),
        "discount": str(request.discount or 0),
        "shipping_charge": str(request.shipping_charge or 0),
        "adjustment": str(request.adjustment or 0),
        "notes": request.notes,
        "terms": request.terms,
        "win_probability": (
            str(request.win_probability) if request.win_probability is not None else None
        ),
        "win_basis": request.win_basis,
        "selected_supplier_quote_id": (
            str(request.selected_supplier_quote_id)
            if request.selected_supplier_quote_id
            else None
        ),
        # The bid position as it stood. A negotiation is an argument about what
        # was offered before, and "we bid at 45% on a landed cost of X" is the
        # half of that argument a list of line items cannot carry.
        "bid": {
            "rfp_number": request.rfp_number,
            "line_item_ref": request.line_item_ref,
            "target_markup_percent": (
                str(request.target_markup_percent)
                if request.target_markup_percent is not None
                else None
            ),
            "submission_unit_price": (
                str(request.submission_unit_price)
                if request.submission_unit_price is not None
                else None
            ),
            "submission_total": (
                str(request.submission_total)
                if request.submission_total is not None
                else None
            ),
            "delivery_days": request.delivery_days,
            "country_of_origin": request.country_of_origin,
            "landed_total": str(bidpack.landed_cost(request).total),
            # What was still outstanding when the round ended, which is usually
            # the reason it ended the way it did.
            "open_issues": sum(1 for c in request.compliance if c.is_blocking),
        },
        "items": [
            {
                "position": item.position,
                "name": item.name,
                "description": item.description,
                "item_code": item.item_code,
                "brand": item.brand,
                "unit": item.unit,
                "quantity": str(item.quantity or 0),
                "rate": str(item.rate or 0),
                "discount": str(item.discount or 0),
                "cost_rate": str(item.cost_rate) if item.cost_rate is not None else None,
                "line_total": str(item.line_total),
                "margin": str(item.margin) if item.margin is not None else None,
                "source_supplier_quote_id": (
                    str(item.source_supplier_quote_id)
                    if item.source_supplier_quote_id
                    else None
                ),
                "units_per_supplier_unit": (
                    str(item.units_per_supplier_unit)
                    if item.units_per_supplier_unit is not None
                    else None
                ),
            }
            for item in request.items
        ],
    }


def _keep_round(request: QuoteRequest, outcome: str) -> None:
    """Put the round that is ending into the history, once."""
    if any(r.revision == request.revision for r in request.revisions):
        return
    request.revisions.append(
        QuoteRevision(
            revision=request.revision,
            outcome=outcome,
            snapshot=snapshot_of(request),
        )
    )


async def open_negotiation(
    session: AsyncSession,
    request: QuoteRequest,
    *,
    user: User,
    roles: set[str],
    note: str,
) -> QuoteRequest:
    """The customer came back on an approved quote. Open another round.

    Only from **approved**: a quote that was rejected was not agreed to, and
    there is nothing to negotiate about — that is a new quote. A rejected one
    reopened here would also quietly re-enter the queue for Zoho.

    The round that was approved is already in the history, so the previous
    prices survive the repricing that follows. What the customer is asking for
    goes into the history too — a reopened quote with no reason attached leaves
    the next reviewer guessing at what changed and why.
    """
    # ``!=``, not ``is not``: status is a plain string column, so a quote read
    # back from the database carries a str rather than the enum member, and an
    # identity check would refuse every quote that had ever been saved.
    if request.status != QuoteStatus.APPROVED:
        raise QuoteError(
            f"This quote is {str(request.status).replace('_', ' ')}. Only an approved "
            f"quote can go back into negotiation; anything else is a new quote."
        )
    if not (note or "").strip():
        raise QuoteError("Reopening a quote needs to say what the customer is asking for.")

    mine = request.created_by_id == user.id or request.assigned_to_id == user.id
    allowed, reason = await may_approve(session, request, user=user, roles=roles)
    if not (mine or allowed):
        raise QuotePermissionError(
            "Only the people who own this quote or approve for the team can reopen it."
        )

    request.reviews.append(
        QuoteReview(
            reviewer=user,
            action=ReviewAction.NEGOTIATE,
            note=note.strip(),
            revision=request.revision,
            selected_supplier_quote_id=request.selected_supplier_quote_id,
        )
    )
    request.status = QuoteStatus.IN_NEGOTIATION
    # Back to a named person, as a rework is. A quote nobody owns is a quote
    # nobody reprices.
    request.assigned_to_id = request.assigned_to_id or request.created_by_id
    # Undecided again: the approval it had was of numbers that are about to
    # change, and a decided_at left behind would date a decision that no longer
    # stands.
    request.decided_at = None
    request.revision += 1
    await session.flush()
    logger.info("quote %s reopened for negotiation at r%d", request.id, request.revision)
    return request


async def review(
    session: AsyncSession,
    request: QuoteRequest,
    *,
    reviewer: User,
    roles: set[str],
    action: ReviewAction,
    note: str | None = None,
    selected_supplier_quote_id: uuid.UUID | None = None,
) -> QuoteReview:
    """Record a decision and move the request accordingly."""
    allowed, reason = await may_approve(session, request, user=reviewer, roles=roles)
    if not allowed:
        raise QuotePermissionError(reason)

    if action is not ReviewAction.COMMENT and request.status != QuoteStatus.PENDING_APPROVAL:
        raise QuoteError(
            f"This quote is {request.status.replace('_', ' ')}, so there is nothing "
            f"to decide. Only a quote awaiting approval can be approved, reworked "
            f"or rejected."
        )
    if action is ReviewAction.REJECT and not (note or "").strip():
        raise QuoteError("A rejection needs a reason.")
    if action is ReviewAction.REWORK and not (note or "").strip():
        raise QuoteError("Sending a quote back needs to say what should change.")

    if action is ReviewAction.APPROVE and request.multiple_supplier_quotes:
        chosen = selected_supplier_quote_id or request.selected_supplier_quote_id
        if chosen is None:
            raise QuoteError(
                "Several suppliers quoted, so approving means choosing one. "
                "Pass selected_supplier_quote_id."
            )
        quote = await session.get(SupplierQuote, chosen)
        if quote is None or quote.comparison_id != request.comparison_id:
            raise QuoteNotFoundError("That supplier quote is not attached to this request")

        if chosen != request.selected_supplier_quote_id:
            # The approver overruled the choice, so the lines have to follow.
            # Approving supplier B while the quote still carries supplier A's
            # prices would approve a document nobody wrote. Repriced at the
            # margin already on the quote rather than dropped to cost, and the
            # revision moves so that what was approved is visibly not what was
            # submitted.
            # What was submitted, before it was repriced. Kept first, or the
            # only surviving numbers would be the ones the approver made.
            _keep_round(request, "superseded")
            margin = (
                request.target_markup_percent
                if request.target_markup_percent is not None
                else margin_of(request)
            )
            set_items(
                request,
                [
                    _line_from(i, quote, margin, fx=_pricing_rate(request, quote))
                    for i in quote.items
                ],
            )
            costing.seed_tax(request, get_settings())
            reprice_at_margin(request, margin)
            request.revision += 1
        request.selected_supplier_quote_id = chosen

    record = QuoteReview(
        # The object, not the id. The response names the reviewer, and an
        # unloaded ``reviewer`` makes that a lazy SELECT from inside
        # serialisation — a MissingGreenlet rather than a name.
        reviewer=reviewer,
        action=action,
        note=(note or "").strip() or None,
        revision=request.revision,
        selected_supplier_quote_id=request.selected_supplier_quote_id,
    )
    # Appended to the relationship rather than added to the session: the
    # collection is already loaded, and session.add would insert the row while
    # leaving the in-memory list stale — so the response would come back missing
    # the very decision that was just made.
    request.reviews.append(record)

    now = datetime.now(UTC)
    if action is not ReviewAction.COMMENT:
        # The round is over, so what it said is history from here. Taken before
        # the status moves, so a snapshot reads as the round it was.
        _keep_round(request, str(action))

    if action is ReviewAction.APPROVE:
        request.status = QuoteStatus.APPROVED
        request.decided_at = now
    elif action is ReviewAction.REJECT:
        request.status = QuoteStatus.REJECTED
        request.decided_at = now
    elif action is ReviewAction.REWORK:
        request.status = QuoteStatus.CHANGES_REQUESTED
        # Back to a named person, not into a pool nobody owns.
        request.assigned_to_id = request.assigned_to_id or request.created_by_id
        request.revision += 1
    # COMMENT deliberately moves nothing.

    await session.flush()
    return record


async def delete_request(
    session: AsyncSession, request: QuoteRequest, *, roles: set[str] | frozenset[str]
) -> None:
    """Remove a quote request outright. Super admin only.

    Deliberately not given to the person who raised it, and not given to
    approvers either. A quote carries an approval history — who agreed to what,
    and when — and the whole reason that history is appended and never edited is
    that somebody may need to answer for it months later. Letting the author
    delete the record of a decision they did not like would undo that in one
    click, and it would be the quotes most worth keeping that went.

    So this exists for the case it is actually needed for: a duplicate, a test
    row, something raised against the wrong customer. One person can do it, and
    it is the person who already administers the company.

    Everything hanging off the request goes with it — the lines, the reviews,
    the comments, the revisions, the landed-cost rows, the compliance matrix and
    the portal checklist. That is the cascade doing what it says, and it is
    right: half a deleted quote is worse than either outcome.

    **Not reversible, and nothing here is written to Zoho or SharePoint** — a
    quote deleted here was never in either.
    """
    if SUPER_ADMIN not in set(roles):
        raise QuotePermissionError(
            "Only a super admin can delete a quote request. A quote carries the "
            "record of who approved what, so it is not the author's to remove."
        )
    logger.warning(
        "quote %s (%s) deleted: %s",
        request.id,
        request.reference or request.title,
        request.status,
    )
    await session.delete(request)
    await session.flush()


# ── comments ───────────────────────────────────────────────────────────


async def comment(
    session: AsyncSession,
    request: QuoteRequest,
    *,
    author: User,
    body: str,
    target_type: CommentTarget = CommentTarget.QUOTE,
    target_ref: str | None = None,
) -> QuoteComment:
    """Anchor a remark to a field, a line, a supplier quote, or the whole thing."""
    if not body.strip():
        raise QuoteError("A comment needs something in it")
    if target_type in (CommentTarget.ITEM, CommentTarget.SUPPLIER_QUOTE) and not target_ref:
        raise QuoteError(f"A {target_type} comment must say which one")

    if target_type == CommentTarget.ITEM and not any(
        str(i.id) == target_ref for i in request.items
    ):
        raise QuoteNotFoundError("That line is not on this quote")

    row = QuoteComment(
        # The object, not the id — see the note in ``review``.
        author=author,
        target_type=target_type,
        target_ref=target_ref,
        body=body.strip(),
        revision=request.revision,
    )
    # Appended, not session.add — see the note in ``review``.
    request.comments.append(row)
    await session.flush()
    return row


async def resolve_comment(
    session: AsyncSession, row: QuoteComment, *, user: User
) -> QuoteComment:
    row.resolved_at = datetime.now(UTC)
    row.resolved_by_id = user.id
    await session.flush()
    return row


# ── reading ────────────────────────────────────────────────────────────


async def get(session: AsyncSession, request_id: uuid.UUID) -> QuoteRequest:
    request = await session.get(QuoteRequest, request_id)
    if request is None:
        raise QuoteNotFoundError("No such quote request")
    return request


async def approver_team_ids(session: AsyncSession, user_id: uuid.UUID) -> set[uuid.UUID]:
    """The teams whose quotes this person decides, by a role held inside them."""
    rows = await session.scalars(
        select(TeamMembership.team_id)
        .join(Role, Role.id == TeamMembership.role_id)
        .where(TeamMembership.user_id == user_id, Role.key.in_(TEAM_APPROVERS))
    )
    return set(rows.all())


async def listing(
    session: AsyncSession,
    *,
    team_id: uuid.UUID | None = None,
    status: QuoteStatus | None = None,
    mine_for: uuid.UUID | None = None,
    viewer: User | None = None,
    viewer_roles: set[str] | frozenset[str] = frozenset(),
    limit: int = 100,
) -> list[QuoteRequest]:
    """Quotes, newest first, narrowed to what ``viewer`` is allowed to see.

    A quote is somebody's negotiation with a customer, and the list of them is
    not a noticeboard. Three rules, and they are deliberately narrow:

    * **Your own** — raised by you, or handed to you.
    * **Waiting on you** — a quote actually *pending approval* in a team where
      you approve. Not that team's whole history: an approver needs to see what
      is waiting, which is a different question from what has ever been quoted.
      A team lead who happens to approve is not thereby an auditor of every
      draft and every rejection their colleagues have written.
    * **Everything** — for a super admin, the CEO or a manager, who answer for
      the business rather than for a quote.

    The narrowing matters more than it looks. These rows carry the cost behind
    every price, so the margin on a colleague's job is readable by anyone the
    list hands it to.

    With no ``viewer`` the list is unfiltered, for callers that have already
    settled who is asking.
    """
    query = select(QuoteRequest).order_by(QuoteRequest.created_at.desc()).limit(limit)
    if team_id is not None:
        query = query.where(QuoteRequest.team_id == team_id)
    if status is not None:
        query = query.where(QuoteRequest.status == status)
    if mine_for is not None:
        query = query.where(
            or_(
                QuoteRequest.created_by_id == mine_for,
                QuoteRequest.assigned_to_id == mine_for,
            )
        )
    if viewer is not None and not (set(viewer_roles) & GLOBAL_APPROVERS):
        visible = [
            QuoteRequest.created_by_id == viewer.id,
            QuoteRequest.assigned_to_id == viewer.id,
        ]
        decides = await approver_team_ids(session, viewer.id)
        if NAMED_APPROVER in set(viewer_roles):
            # A named approver's queue is every team's, for the same reason.
            visible.append(QuoteRequest.status == QuoteStatus.PENDING_APPROVAL)
        if decides:
            # Waiting on them, rather than everything their team has ever
            # written. An approver needs the queue; the archive is a different
            # question and not one approving grants the right to ask.
            visible.append(
                and_(
                    QuoteRequest.team_id.in_(decides),
                    QuoteRequest.status == QuoteStatus.PENDING_APPROVAL,
                )
            )
        query = query.where(or_(*visible))
    return list((await session.scalars(query)).all())


async def queue(
    session: AsyncSession, *, team_id: uuid.UUID | None = None, assignee: uuid.UUID | None = None
) -> list[QuoteRequest]:
    """Approved and waiting to be created in Zoho.

    This is where the module stops. Nothing pushes to Zoho — the list is live and
    that step is deliberately not built yet.
    """
    query = (
        select(QuoteRequest)
        .where(QuoteRequest.status == QuoteStatus.APPROVED)
        .order_by(QuoteRequest.decided_at.asc())
    )
    if team_id is not None:
        query = query.where(QuoteRequest.team_id == team_id)
    if assignee is not None:
        query = query.where(QuoteRequest.assigned_to_id == assignee)
    return list((await session.scalars(query)).all())
