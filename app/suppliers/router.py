"""The supplier library's page: suppliers, items and prices, what to check.

For whoever can open Quote requests: the same prices are on their costings.
Bank details are shown only to those who may see approved quotes' prices (an
approver, a team manager, a manager, the CEO, a super admin).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.access import service as access_service
from app.access.deps import module_guard
from app.auth.deps import CurrentUser
from app.comparison.supplier_details import LABELS
from app.core.db import get_session
from app.models.quoting import QuoteRequest
from app.models.supplier import Supplier, SupplierOffer, SupplierPrice
from app.models.user import User
from app.quoting.details_reader import clean
from app.roles.deps import CurrentRoles
from app.suppliers.library import PERSON, name_key, part_key

router = APIRouter(
    prefix="/suppliers",
    tags=["supplier library"],
    dependencies=[Depends(module_guard("quote_requests", "Quote Requests"))],
)
Session = Annotated[AsyncSession, Depends(get_session)]

@dataclass
class Received:
    """Only quotes received from ``since`` to ``until``, both days included
    (UAE days). Neither given: every quote."""

    since: datetime | None
    until: datetime | None

    @property
    def has_none(self) -> bool:
        return self.since is None and self.until is None

    def has(self, o: SupplierOffer) -> bool:
        if self.has_none:
            return True
        at = o.offered_at
        return bool(at and (not self.since or at >= self.since)
                    and (not self.until or at < self.until))

    def of(self, s: Supplier) -> list[SupplierOffer]:
        return [o for o in s.offers if self.has(o)]


def _received(since: date | None = None, until: date | None = None) -> Received:
    uae = ZoneInfo("Asia/Dubai")
    return Received(
        datetime.combine(since, time(), uae) if since else None,
        datetime.combine(until + timedelta(days=1), time(), uae) if until else None,
    )


InDates = Annotated[Received, Depends(_received)]

BANK = ("bank_name", "account_name", "account_number", "iban", "swift")


async def _sees_bank(user: CurrentUser, roles: CurrentRoles, session: Session) -> bool:
    return await access_service.can_reach(
        session, user_id=user.id, global_roles=roles, module_key="quotes")


SeesBank = Annotated[bool, Depends(_sees_bank)]


class SupplierRow(BaseModel):
    id: uuid.UUID
    name: str
    country: str | None = None
    contact: str | None = None
    email: str | None = None
    phone: str | None = None
    brands: list[str] = Field(default_factory=list)
    offers: int = 0
    chosen: int = 0
    last_offer: datetime | None = None
    #: Whose inbox or costing its quotes came from.
    got_from: list[str] = Field(default_factory=list)
    to_check: int = 0


class ItemRow(BaseModel):
    id: uuid.UUID
    description: str
    part_number: str | None
    brand: str | None
    unit: str | None
    quantity: float | None
    unit_price: float | None
    currency: str | None
    supplier_id: uuid.UUID
    supplier: str
    offered_at: datetime | None
    delivery_time: str | None
    chosen: bool
    state: str
    got_from: list[str]


class OfferOut(BaseModel):
    id: uuid.UUID
    supplier_id: uuid.UUID
    supplier: str
    source: str
    quote_request_id: uuid.UUID | None
    reference: str | None
    mailbox: str | None
    sender_email: str | None
    subject: str | None
    web_link: str | None
    files: list[str]
    offered_at: datetime | None
    quote_number: str | None
    currency: str | None
    total: float | None
    validity: str | None
    delivery_time: str | None
    payment_terms: str | None
    chosen: bool
    state: str
    problems: list[str]
    got_from: list[str]
    items: list[dict[str, Any]]


class Detail(BaseModel):
    key: str
    label: str
    value: Any
    #: "person", or the offer it was read from.
    source: str | None
    offer_id: uuid.UUID | None = None


class SupplierOut(BaseModel):
    id: uuid.UUID
    name: str
    aliases: list[str]
    domains: list[str]
    details: list[Detail]
    bank_hidden: bool
    flags: list[dict[str, Any]]
    note: str | None
    is_supplier: bool
    offers: list[OfferOut]


class LibraryOut(BaseModel):
    ready: bool = True
    suppliers: list[SupplierRow]
    offers: int
    items: int
    to_check: int
    #: When a quote last came in: new ones are added as they arrive.
    last_added: datetime | None = None


class ChecksOut(BaseModel):
    offers: list[OfferOut]
    suppliers: list[SupplierRow]
    flags: dict[str, list[str]]


class SupplierIn(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=200)
    details: dict[str, Any] | None = None
    note: str | None = Field(default=None, max_length=4000)
    is_supplier: bool | None = None
    #: The flags were looked at: nothing more to check on this supplier.
    clear_flags: bool = False


class MergeIn(BaseModel):
    into_id: uuid.UUID


def _number(value: Any) -> float | None:
    return float(value) if value is not None else None


@dataclass
class People:
    """Who we got each quote from: whose inbox it came to, and who made the
    costing it is on."""

    inboxes: dict[str, str]
    costings: dict[uuid.UUID, str]

    def of(self, o: SupplierOffer) -> list[str]:
        inbox = None
        if o.mailbox:  # somebody who left without an account here: the address's own name
            inbox = self.inboxes.get(o.mailbox.lower()) or o.mailbox.split("@")[0].title()
        maker = self.costings.get(o.quote_request_id) if o.quote_request_id else None
        return list(dict.fromkeys(n for n in (inbox, maker) if n))


async def _people(session: AsyncSession, offers: Iterable[SupplierOffer]) -> People:
    offers = list(offers)
    inboxes = {o.mailbox.lower() for o in offers if o.mailbox}
    costings = {o.quote_request_id for o in offers if o.quote_request_id}
    people = People({}, {})
    if inboxes:
        rows = await session.execute(select(func.lower(User.email), User.display_name)
                                     .where(func.lower(User.email).in_(inboxes)))
        people.inboxes = {email: name for email, name in rows.all() if name}
    if costings:
        rows = await session.execute(
            select(QuoteRequest.id, User.display_name)
            .join(User, QuoteRequest.created_by_id == User.id)
            .where(QuoteRequest.id.in_(costings)))
        people.costings = {request: name for request, name in rows.all() if name}
    return people


def _offer(o: SupplierOffer, name: str, people: People) -> OfferOut:
    return OfferOut(
        **{k: getattr(o, k) for k in (
            "id", "supplier_id", "source", "quote_request_id", "reference", "mailbox",
            "sender_email", "subject", "web_link", "files", "offered_at", "quote_number",
            "currency", "validity", "delivery_time", "payment_terms", "chosen", "state",
            "problems")},
        supplier=name, total=_number(o.total), got_from=people.of(o),
        items=[{
            "description": p.description, "part_number": p.part_number, "brand": p.brand,
            "unit": p.unit, "quantity": _number(p.quantity), "unit_price": _number(p.unit_price),
            "line_total": _number(p.line_total),
        } for p in o.prices],
    )


def _row(s: Supplier, people: People, offers: list[SupplierOffer]) -> SupplierRow:
    d, brands = s.details or {}, {}
    for o in offers:
        for p in o.prices:
            if p.brand:
                brands.setdefault(p.brand.casefold(), p.brand)
    sender = next((o.sender_email for o in s.offers if o.sender_email), None)
    return SupplierRow(
        id=s.id, name=s.name, country=d.get("country"), contact=d.get("contact_person"),
        email=(d.get("emails") or [sender])[0], phone=d.get("mobile") or d.get("phone"),
        brands=list(brands.values())[:8], offers=len(offers),
        chosen=sum(o.chosen for o in offers),
        last_offer=max((o.offered_at for o in offers if o.offered_at), default=None),
        to_check=len(s.flags or []) + sum(o.state == "check" for o in offers),
        got_from=list(dict.fromkeys(n for o in offers for n in people.of(o))),
    )


async def _out(session: AsyncSession, s: Supplier, bank: bool) -> SupplierOut:
    people = await _people(session, s.offers)
    offer_of = {o.source_key: o.id for o in s.offers}
    details, sources = s.details or {}, s.sources or {}
    return SupplierOut(
        id=s.id, name=s.name, aliases=s.aliases, domains=s.domains, note=s.note,
        is_supplier=s.is_supplier,
        flags=[f for f in s.flags if bank or f.get("kind") != "iban"],
        bank_hidden=not bank and any(details.get(k) for k in BANK),
        details=[
            Detail(key=k, label=label, value=details.get(k), source=sources.get(k),
                   offer_id=offer_of.get(sources.get(k) or ""))
            for k, label in LABELS.items() if bank or k not in BANK
        ],
        offers=[_offer(o, s.name, people) for o in s.offers],
    )


async def _get(session: AsyncSession, supplier_id: uuid.UUID) -> Supplier:
    found = await session.get(Supplier, supplier_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such supplier in the library.")
    return found


@router.get("", response_model=LibraryOut)
async def suppliers(session: Session, dates: InDates) -> LibraryOut:
    try:
        rows = (await session.scalars(
            select(Supplier).where(Supplier.is_supplier).order_by(func.lower(Supplier.name))
        )).all()
    except ProgrammingError:
        return LibraryOut(ready=False, suppliers=[], offers=0, items=0, to_check=0)
    people = await _people(session, (o for s in rows for o in s.offers))
    shown = [(s, dates.of(s)) for s in rows]
    # A supplier with no quote in the dates is left out; with no dates, none is.
    out = [_row(s, people, offers) for s, offers in shown if offers or dates.has_none]
    return LibraryOut(
        suppliers=out, offers=sum(r.offers for r in out),
        items=sum(len(o.prices) for _, offers in shown for o in offers),
        to_check=sum(r.to_check for r in out),
        last_added=max((o.created_at for s in rows for o in s.offers), default=None),
    )


@router.get("/items", response_model=list[ItemRow])
async def items(
    session: Session, dates: InDates, q: Annotated[str, Query(max_length=200)] = "",
    limit: Annotated[int, Query(ge=1, le=500)] = 300,
) -> list[ItemRow]:
    """Priced items, newest first: every word must be in the item, its brand,
    its part number or its supplier's name."""
    query = (
        select(SupplierPrice, SupplierOffer, Supplier.name)
        .join(SupplierOffer, SupplierPrice.offer_id == SupplierOffer.id)
        .join(Supplier, SupplierOffer.supplier_id == Supplier.id)
        .where(Supplier.is_supplier)
        .order_by(SupplierOffer.offered_at.desc().nulls_last(), SupplierPrice.position)
        .limit(limit)
    )
    if dates.since:
        query = query.where(SupplierOffer.offered_at >= dates.since)
    if dates.until:
        query = query.where(SupplierOffer.offered_at < dates.until)
    for word in q.split()[:8]:
        like = "%" + word.replace("\\", "").replace("%", r"\%").replace("_", r"\_") + "%"
        ways = [SupplierPrice.description.ilike(like), SupplierPrice.brand.ilike(like),
                Supplier.name.ilike(like)]
        if key := part_key(word):
            ways.append(SupplierPrice.part_key.ilike(f"%{key}%"))
        query = query.where(or_(*ways))
    rows = (await session.execute(query)).all()
    people = await _people(session, {o.id: o for _, o, _ in rows}.values())
    return [
        ItemRow(
            id=p.id, description=p.description, part_number=p.part_number, brand=p.brand,
            unit=p.unit, quantity=_number(p.quantity), unit_price=_number(p.unit_price),
            currency=o.currency, supplier_id=o.supplier_id, supplier=name,
            offered_at=o.offered_at, delivery_time=o.delivery_time, chosen=o.chosen, state=o.state,
            got_from=people.of(o),
        )
        for p, o, name in rows
    ]


@router.get("/checks", response_model=ChecksOut)
async def checks(session: Session, bank: SeesBank, dates: InDates) -> ChecksOut:
    rows = (await session.scalars(
        select(Supplier).where(Supplier.is_supplier).order_by(func.lower(Supplier.name))
    )).all()
    said = {
        str(s.id): [f["text"] for f in s.flags if bank or f.get("kind") != "iban"] for s in rows
    }
    people = await _people(session, (o for s in rows for o in s.offers))
    return ChecksOut(
        offers=[_offer(o, s.name, people) for s in rows for o in dates.of(s) if o.state == "check"],
        suppliers=[_row(s, people, dates.of(s)) for s in rows
                   if said[str(s.id)] and (dates.of(s) or dates.has_none)],
        flags={k: v for k, v in said.items() if v},
    )


@router.get("/{supplier_id}", response_model=SupplierOut)
async def supplier(supplier_id: uuid.UUID, session: Session, bank: SeesBank) -> SupplierOut:
    return await _out(session, await _get(session, supplier_id), bank)


@router.patch("/{supplier_id}", response_model=SupplierOut)
async def edit(
    supplier_id: uuid.UUID, body: SupplierIn, user: CurrentUser, session: Session, bank: SeesBank
) -> SupplierOut:
    """What a person says stands: it is never written over by a later quote."""
    s = await _get(session, supplier_id)
    sources = dict(s.sources or {})
    if body.name and body.name.strip() != s.name:
        s.aliases = [*(a for a in s.aliases if a != body.name.strip()), s.name][-12:]
        s.name, s.name_key = body.name.strip(), name_key(body.name)
        sources["name"] = PERSON
    if body.details is not None:
        if not bank and set(body.details) & set(BANK):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You can't change bank details.")
        given = {k: v for k, v in body.details.items() if k in LABELS}
        good, dropped = clean(given)
        if dropped:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "; ".join(dropped))
        details = dict(s.details or {})
        for key in given:
            if good.get(key):
                details[key], sources[key] = good[key], PERSON
            else:
                details.pop(key, None)
                sources.pop(key, None)
        s.details = details
    s.sources = sources
    if body.note is not None:
        s.note = body.note.strip() or None
    if body.is_supplier is not None:
        s.is_supplier = body.is_supplier
    if body.clear_flags:
        s.flags = [f for f in s.flags if not bank and f.get("kind") == "iban"]
    s.updated_by_id = user.id
    await session.commit()
    return await _out(session, s, bank)


@router.post("/{supplier_id}/merge", response_model=SupplierOut)
async def merge(
    supplier_id: uuid.UUID, body: MergeIn, user: CurrentUser, session: Session, bank: SeesBank
) -> SupplierOut:
    """This supplier is that one: its quotes and what is blank move over."""
    if supplier_id == body.into_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose another supplier.")
    gone, kept = await _get(session, supplier_id), await _get(session, body.into_id)
    details, sources = dict(kept.details or {}), dict(kept.sources or {})
    for key, value in (gone.details or {}).items():
        if key == "emails":
            details[key] = list(dict.fromkeys([*(details.get(key) or []), *value]))[:10]
        elif not details.get(key):
            details[key] = value
            if key in (gone.sources or {}):
                sources[key] = gone.sources[key]
    kept.details, kept.sources = details, sources
    kept.aliases = list(dict.fromkeys([*kept.aliases, gone.name, *gone.aliases]))[:12]
    kept.domains = list(dict.fromkeys([*kept.domains, *gone.domains]))[:8]
    kept.flags = [f for f in kept.flags if gone.name not in f["text"]]
    kept.note = "\n".join(n for n in (kept.note, gone.note) if n) or None
    kept.updated_by_id = user.id
    for offer in list(gone.offers):
        offer.supplier = kept
    await session.flush()
    await session.refresh(gone, ["offers"])
    await session.delete(gone)
    await session.commit()
    await session.refresh(kept, ["offers"])
    return await _out(session, kept, bank)


@router.post("/offers/{offer_id}/checked", response_model=OfferOut)
async def checked(offer_id: uuid.UUID, user: CurrentUser, session: Session) -> OfferOut:
    """A person looked at the quote and its prices are right."""
    offer = await session.get(SupplierOffer, offer_id)
    if offer is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such quote in the library.")
    offer.state, offer.checked_by_id, offer.checked_at = "ok", user.id, datetime.now(UTC)
    name = (await _get(session, offer.supplier_id)).name
    await session.commit()
    return _offer(offer, name, await _people(session, [offer]))
