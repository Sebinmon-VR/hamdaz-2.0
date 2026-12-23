"""What IT Support reads from the supplier library (``app.suppliers``).

One search for both places that need it: the supplier finder
(``distributors``) and the price and contact lookup (``lookups``'s
``past_prices``). By rules, no model, and it only ever reads.

The library holds the suppliers' quotes from the costings and the presales
inboxes. A quote put on a costing by hand since is not in it yet, so the
costings' own supplier quotes are read beside it, less those it already has.

Who sees what is the Suppliers page's rule: the library is for whoever can
open Quote requests. Bank details are never read here at all.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.comparison import SupplierQuote, SupplierQuoteItem
from app.models.quoting import QuoteRequest
from app.models.supplier import Supplier, SupplierOffer, SupplierPrice
from app.suppliers.library import name_key, part_key

if TYPE_CHECKING:
    from app.itsupport.erp import Access

#: A short word ("HP", "3M", "APC", "Poly") counts only as a whole word.
SHORT: Final = 4
#: Lines read for one question before they are scored; newest first.
MOST_LINES: Final = 1500
#: Words of a question that name no item and no supplier.
_ASKING: Final = frozenset({
    "about", "address", "and", "any", "ask", "best", "brand", "cheapest", "contact", "contacts",
    "cost", "costs", "details", "did", "distributor", "distributors", "do", "does", "email",
    "emails", "ever", "find", "for", "from", "get", "give", "has", "have", "how", "in", "is",
    "it", "item", "items", "last", "latest", "me", "much", "no", "number", "of", "on", "or",
    "our", "paid", "part", "pay", "person", "phone", "please", "price", "prices", "quote",
    "quoted", "quotes", "sell", "sells", "show", "supplied", "supplier", "suppliers",
    "supplies", "supply", "the", "to", "uae", "unit", "us", "was", "we", "what", "when",
    "which", "who", "whom", "with", "you",
})


def allowed(access: Access) -> bool:
    """The Suppliers page's own rule."""
    return access.is_admin or "quote_requests" in access.modules


@dataclass(slots=True)
class Line:
    """One priced item a supplier quoted us."""

    supplier_id: uuid.UUID | None
    supplier: str
    text: str
    part: str | None
    brand: str | None
    unit: str | None
    quantity: Decimal | None
    price: Decimal | None
    currency: str | None
    at: datetime | None
    delivery: str | None
    chosen: bool
    #: The quote's sums were not confirmed: a person should look at it.
    unchecked: bool
    reference: str | None
    quote_request_id: uuid.UUID | None
    mailbox: str | None
    details: dict[str, Any] = field(default_factory=dict)
    #: Whose inbox or costing it came from.
    got_from: list[str] = field(default_factory=list)


def says(word: str, text: str) -> bool:
    """``word`` is in ``text`` (both lower case): a short one as a whole word."""
    if len(word) > SHORT:
        return word in text
    return re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", text) is not None


def _called(word: str, name: str) -> bool:
    """``word`` is how a supplier is known: "NMK" is N M K ELECTRONICS TRADING."""
    bare = name_key(word)
    return says(word, name.lower()) or (len(bare) >= 3 and name_key(name).startswith(bare))


def _calls(word: str) -> list[Any]:
    """The same, for the database to pick from."""
    ways = [_like(Supplier.name, word)]
    if len(bare := name_key(word)) >= 3:
        ways.append(Supplier.name_key.ilike(f"{bare}%"))
    return ways


def money(price: Decimal | None, currency: str | None) -> str:
    """"USD 1,250.00"; a small price keeps its third and fourth decimal."""
    if price is None:
        return ""
    said = f"{price:,.4f}"
    whole, _, cents = said.partition(".")
    return f"{currency or ''} {whole}.{cents[:2]}{cents[2:].rstrip('0')}".strip()


def words_of(question: str) -> list[str]:
    """What a question names: brands, models, part numbers, a supplier."""
    found = re.findall(r"[A-Za-z0-9][\w\-./&+]*", question)
    kept = [w.rstrip("./-").lower() for w in found]
    return list(dict.fromkeys(w for w in kept if len(w) >= 2 and w not in _ASKING))[:6]


def _like(column: Any, word: str) -> Any:
    safe = word.replace("\\", "").replace("%", r"\%").replace("_", r"\_")
    return column.ilike(f"%{safe}%")


def _names(word: str, *columns: Any, key: Any = None) -> Any:
    ways = [_like(c, word) for c in columns]
    # "SC-0555" and "SC0555" are one part; a plain word is not a part number.
    if key is not None and re.search(r"\d", word) and (bare := part_key(word)):
        ways.append(key.ilike(f"%{bare}%"))
    return or_(*ways)


async def lines(session: AsyncSession, words: Sequence[str], *, every: bool,
                library: bool) -> list[Line]:
    """Quoted items naming these words, newest first: ``every`` one of them
    (the supplier's name counts) or any. ``library``: whether this person may
    see it; without, only the costings' own supplier quotes."""
    if not words:
        return []
    out: list[Line] = []
    if library:
        o, p = SupplierOffer, SupplierPrice
        named = [or_(_names(w, p.description, p.brand, p.part_number, key=p.part_key),
                     *(_calls(w) if every else [])) for w in words]
        rows = await session.execute(
            select(
                Supplier.id, Supplier.name, p.description, p.part_number, p.brand, p.unit,
                p.quantity, p.unit_price, o.currency, o.offered_at, o.delivery_time, o.chosen,
                o.state, o.reference, o.quote_request_id, o.mailbox,
            )
            .join(o, p.offer_id == o.id).join(Supplier, o.supplier_id == Supplier.id)
            .where(Supplier.is_supplier, *(named if every else [or_(*named)]))
            .order_by(o.offered_at.desc().nulls_last(), p.position).limit(MOST_LINES))
        out = [Line(id_, name, text or "", part, brand, unit, qty, price, currency, at, delivery,
                    chosen, state == "check", reference, request, mailbox)
               for (id_, name, text, part, brand, unit, qty, price, currency, at, delivery,
                    chosen, state, reference, request, mailbox) in rows.all()]
    q, i = SupplierQuote, SupplierQuoteItem
    named = [_names(w, i.description, i.brand, i.part_number,
                    *([q.supplier_name] if every else [])) for w in words]
    query = (
        select(q.supplier_name, i.id, i.description, i.part_number, i.brand, i.quantity,
               i.unit_price, q.currency, q.created_at, q.delivery_time, q.details, q.contact,
               QuoteRequest.id, QuoteRequest.reference)
        .join(i, i.quote_id == q.id)
        .outerjoin(QuoteRequest, QuoteRequest.comparison_id == q.comparison_id)
        .where(*(named if every else [or_(*named)]))
        .order_by(q.created_at.desc()).limit(MOST_LINES))
    if library:
        has = select(SupplierOffer.supplier_quote_id).where(
            SupplierOffer.supplier_quote_id.is_not(None))
        query = query.where(q.id.not_in(has))
    seen: set[uuid.UUID] = set()
    for (name, line_id, text, part, brand, qty, price, currency, at, delivery, details, contact,
         request, reference) in (await session.execute(query)).all():
        if line_id in seen or not (name or "").strip():
            continue
        seen.add(line_id)
        about = {k: v for k, v in (details or {}).items() if k in _CONTACT}
        about.setdefault("contact_person", contact)
        out.append(Line(None, name.strip(), text or "", part, brand, None, qty, price, currency,
                        at, delivery, False, False, reference, request, None, about))
    if every:
        out = [n for n in out if all(
            len(w) > SHORT or _called(w, n.supplier)
            or says(w, f"{n.brand or ''} {n.part or ''} {n.text}".lower()) for w in words)]
    out.sort(key=lambda n: n.at.timestamp() if n.at else 0, reverse=True)
    return out


#: What is said of a supplier in a chat; never its bank details.
_CONTACT: Final = ("contact_person", "emails", "phone", "mobile", "website", "city", "country")


async def fill_in(session: AsyncSession, found: Iterable[Line]) -> None:
    """Each line's supplier contacts and who we got it from (two or three
    short reads, for the few that are shown)."""
    from app.suppliers.router import _people

    found = list(found)
    ids = {n.supplier_id for n in found if n.supplier_id}
    if ids:
        rows = await session.execute(
            select(Supplier.id, Supplier.details).where(Supplier.id.in_(ids)))
        about = {i: {k: v for k, v in (d or {}).items() if k in _CONTACT} for i, d in rows.all()}
        for n in found:
            if n.supplier_id:
                n.details = about.get(n.supplier_id, {})
    people = await _people(session, found)  # type: ignore[arg-type]
    for n in found:
        n.got_from = people.of(n)  # type: ignore[arg-type]


async def suppliers(session: AsyncSession, words: Sequence[str], limit: int = 5) -> list[dict]:
    """The library's suppliers whose name has every word: contacts, brands,
    how often and when last they quoted us, and who we got them from."""
    from app.suppliers.router import _people

    if not words:
        return []
    aliases = func.array_to_string(Supplier.aliases, " ")
    domains = func.array_to_string(Supplier.domains, " ")
    named = [or_(*_calls(w), _like(aliases, w), _like(domains, w)) for w in words]
    rows = [r for r in (await session.execute(
        select(Supplier.id, Supplier.name, Supplier.details, aliases, domains)
        .where(Supplier.is_supplier, *named).order_by(Supplier.name).limit(60))).all()
        if all(len(w) > SHORT or _called(w, r[1]) or says(w, f"{r[3]} {r[4]}".lower())
               for w in words)][:limit]
    if not rows:
        return []
    ids = [r[0] for r in rows]
    offers = (await session.execute(
        select(SupplierOffer.supplier_id, SupplierOffer.offered_at, SupplierOffer.mailbox,
               SupplierOffer.quote_request_id, SupplierOffer.sender_email)
        .where(SupplierOffer.supplier_id.in_(ids))
        .order_by(SupplierOffer.offered_at.desc().nulls_last()))).all()
    brands = (await session.execute(
        select(SupplierOffer.supplier_id, SupplierPrice.brand, func.count())
        .join(SupplierPrice, SupplierPrice.offer_id == SupplierOffer.id)
        .where(SupplierOffer.supplier_id.in_(ids), SupplierPrice.brand.is_not(None))
        .group_by(SupplierOffer.supplier_id, SupplierPrice.brand)
        .order_by(func.count().desc()))).all()
    people = await _people(session, offers)  # type: ignore[arg-type]
    out = []
    for id_, name, details, _, _ in rows:
        about = {k: v for k in _CONTACT if (v := (details or {}).get(k))}
        theirs = [o for o in offers if o.supplier_id == id_]
        if not about.get("emails"):
            sender = next((o.sender_email for o in theirs if o.sender_email), None)
            about |= {"emails": [sender]} if sender else {}
        out.append({
            "supplier": name, **about,
            "brands": [b for s, b, _ in brands if s == id_][:8],
            "quotes": len(theirs),
            "last_quote": theirs[0].offered_at.date().isoformat()
            if theirs and theirs[0].offered_at else None,
            "got_from": list(dict.fromkeys(n for o in theirs for n in people.of(o))),
        })
    return out
