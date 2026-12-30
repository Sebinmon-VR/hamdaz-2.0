"""Zoho's rows turned into ours: plain words, dirhams beside, what is left.

No network and no clock of its own, so every rule here is tested by itself.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Final

from app.books.schemas import (
    Choice,
    Contact,
    ContactDetail,
    Group,
    Item,
    Line,
    Linked,
    Month,
    Paper,
    PaperDetail,
    PaperList,
    Sum,
    Tone,
)

BASE: Final = "AED"
_CENT: Final = Decimal("0.01")
#: Not business: never in a sum, and never "still to do".
GONE: Final = frozenset({"void", "cancelled", "declined"})


@dataclass(frozen=True, slots=True)
class Spec:
    """One kind of paper: its fields in Zoho, and its words here."""

    endpoint: str
    name: str
    many: str
    #: ``bill`` gives ``bill_id`` and ``bill_number``.
    stem: str
    #: ``customer`` or ``vendor``.
    who: str
    due: str | None
    by: str | None
    words: dict[str, tuple[str, Tone]]
    #: The statuses in which something is still to be done, and its name.
    open: frozenset[str] = frozenset()
    left_label: str | None = None


_DRAFT: Final = ("Draft", "plain")
_VOID: Final = ("Void", "plain")
SPECS: Final[dict[PaperList, Spec]] = {
    "sales-orders": Spec(
        "salesorders", "Sales order", "Sales orders", "salesorder", "customer",
        "shipment_date", "salesperson_name",
        {"draft": _DRAFT, "open": ("Open", "plain"), "overdue": ("Delivery late", "bad"),
         "partially_invoiced": ("Partly invoiced", "warn"), "invoiced": ("Invoiced", "good"),
         "void": _VOID},
        frozenset({"open", "overdue", "partially_invoiced"}), "To invoice"),
    "purchase-orders": Spec(
        "purchaseorders", "Purchase order", "Purchase orders", "purchaseorder", "vendor",
        "delivery_date", "created_by_name",
        {"draft": _DRAFT, "open": ("Open", "plain"), "overdue": ("Delivery late", "bad"),
         "partially_billed": ("Partly billed", "warn"), "billed": ("Billed", "good"),
         "cancelled": ("Cancelled", "plain"), "void": _VOID},
        frozenset({"open", "overdue", "partially_billed"}), "Not fully billed"),
    "bills": Spec(
        "bills", "Bill", "Bills", "bill", "vendor", "due_date", None,
        {"draft": _DRAFT, "open": ("Not paid", "warn"), "overdue": ("Overdue", "bad"),
         "partially_paid": ("Partly paid", "warn"), "paid": ("Paid", "good"), "void": _VOID},
        frozenset({"open", "overdue", "partially_paid"}), "To pay"),
    "quotes": Spec(
        "estimates", "Quote", "Quotes", "estimate", "customer", "expiry_date",
        "salesperson_name",
        {"draft": _DRAFT, "sent": ("Sent", "plain"), "accepted": ("Accepted", "good"),
         "declined": ("Declined", "bad"), "expired": ("Expired", "plain"),
         "invoiced": ("Invoiced", "good")}),
    "delivery-notes": Spec(
        "deliverychallans", "Delivery note", "Delivery notes", "deliverychallan", "customer",
        None, None,
        {"draft": _DRAFT, "open": ("Open", "plain"), "delivered": ("Delivered", "good"),
         "returned": ("Returned", "warn"), "partially_returned": ("Partly returned", "warn"),
         "void": _VOID}),
}
#: What a customer and a supplier have with us, in the order it happens.
OF_CONTACT: Final[dict[str, tuple[PaperList, ...]]] = {
    "customers": ("sales-orders", "quotes", "delivery-notes"),
    "suppliers": ("bills", "purchase-orders"),
}


# ── reading one value ──────────────────────────────────────────────────


def amount(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def cents(value: Decimal) -> Decimal:
    return value.quantize(_CENT, ROUND_HALF_UP)


def text(value: Any) -> str | None:
    return " ".join(str(value).split()) or None if value is not None else None


def day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def rates_of(currencies: Iterable[dict]) -> dict[str, Decimal]:
    """Each currency's rate to the dirham. One left at zero, or at the 1 Zoho
    fills in for a currency nobody gave a rate, is no rate."""
    rates = {BASE: Decimal(1)}
    for row in currencies:
        code, rate = text(row.get("currency_code")), amount(row.get("exchange_rate"))
        if code and code != BASE and rate and rate > 0 and rate != 1:
            rates[code] = rate
    return rates


def _rate(row: dict, currency: str, total: Decimal, rates: dict[str, Decimal]) -> Decimal | None:
    """The row's own rate where Zoho gives one, so our dirhams are its dirhams."""
    if currency == BASE:
        return Decimal(1)
    base = amount(row.get("bcy_total"))
    if base and total:
        return base / total
    own = amount(row.get("exchange_rate"))
    return own if own and own > 0 else rates.get(currency)


def words(spec: Spec, status: str) -> tuple[str, Tone]:
    return spec.words.get(status) or (status.replace("_", " ").capitalize() or "–", "plain")


# ── rows ───────────────────────────────────────────────────────────────


def paper(kind: PaperList, row: dict, rates: dict[str, Decimal], today: date) -> Paper:
    spec = SPECS[kind]
    status = str(row.get("status") or "").lower()
    label, tone = words(spec, status)
    currency = text(row.get("currency_code")) or BASE
    total = amount(row.get("total")) or Decimal(0)
    rate = _rate(row, currency, total, rates)
    left = Decimal(0)
    if status in spec.open:
        if kind == "bills":
            left = amount(row.get("balance")) or Decimal(0)
        elif kind == "sales-orders":
            left = max(total - (amount(row.get("total_invoiced_amount")) or Decimal(0)), Decimal(0))
        else:
            # Zoho's list doesn't say how much of a purchase order is billed.
            left = total
    due = day(row.get(spec.due)) if spec.due else None
    return Paper(
        id=str(row.get(f"{spec.stem}_id") or ""),
        number=text(row.get(f"{spec.stem}_number")) or "–",
        reference=text(row.get("reference_number")),
        who=text(row.get(f"{spec.who}_name")) or "–",
        who_id=text(row.get(f"{spec.who}_id")),
        date=day(row.get("date")), due=due,
        status=status, label=label, tone=tone,
        late=max((today - due).days, 0) if due and status in spec.open else 0,
        currency=currency, total=cents(total),
        total_aed=None if rate is None else cents(total * rate),
        left=cents(left), left_aed=None if rate is None else cents(left * rate),
        by=text(row.get(spec.by)) if spec.by else None,
    )


def contact(row: dict) -> Contact:
    side = "receivable" if row.get("contact_type") == "customer" else "payable"
    left = amount(row.get(f"outstanding_{side}_amount")) or Decimal(0)
    base = amount(row.get(f"outstanding_{side}_amount_bcy"))
    currency = text(row.get("currency_code")) or BASE
    name = text(row.get("contact_name")) or text(row.get("company_name")) or "–"
    person = text(f"{row.get('first_name') or ''} {row.get('last_name') or ''}")
    if base is None:
        base = left if currency == BASE else None
    return Contact(
        id=str(row.get("contact_id") or ""), name=name,
        person=person if person and person.casefold() != name.casefold() else None,
        email=text(row.get("email")), phone=text(row.get("phone")) or text(row.get("mobile")),
        terms=text(row.get("payment_terms_label")),
        active=str(row.get("status") or "active").lower() == "active",
        currency=currency, left=cents(left), left_aed=None if base is None else cents(base),
        credit_aed=cents(amount(row.get(f"unused_credits_{side}_amount_bcy")) or Decimal(0)),
    )


def item(row: dict) -> Item:
    percent = amount(row.get("tax_percentage"))
    return Item(
        id=str(row.get("item_id") or ""), name=text(row.get("name")) or "–",
        description=text(row.get("description")), unit=text(row.get("unit")),
        active=str(row.get("status") or "active").lower() == "active",
        sell=amount(row.get("rate")), buy=amount(row.get("purchase_rate")),
        tax=text(row.get("tax_name")) or (f"{percent.normalize():f}%" if percent else None),
    )


# ── narrowing, sorting, adding up ──────────────────────────────────────


def _has(needle: str, *fields: str | None) -> bool:
    return any(needle in f.casefold() for f in fields if f)


def matching_papers(
    rows: Iterable[Paper], q: str, since: date | None, until: date | None
) -> list[Paper]:
    k = " ".join(q.split()).casefold()
    return [
        r for r in rows
        if (not k or _has(k, r.number, r.reference, r.who, r.by))
        and (since is None or (r.date is not None and r.date >= since))
        and (until is None or (r.date is not None and r.date <= until))
    ]


def matching_contacts(rows: Iterable[Contact], q: str) -> list[Contact]:
    k = " ".join(q.split()).casefold()
    return [r for r in rows if not k or _has(k, r.name, r.person, r.email, r.phone)]


#: ``left`` is a way to narrow a list as well as the statuses are.
LEFT: Final = "left"


def pick[T: (Paper, Contact)](rows: list[T], show: str) -> list[T]:
    if not show:
        return rows
    if show == LEFT:
        return [r for r in rows if r.left > 0]
    if show == "none":
        return [r for r in rows if r.left <= 0]
    return [r for r in rows if isinstance(r, Paper) and r.status == show]


def paper_choices(kind: PaperList, rows: list[Paper]) -> list[Choice]:
    """All of them, those still to be done, then each status there is."""
    spec = SPECS[kind]
    out = [Choice(key="", label="All", count=len(rows))]
    if spec.left_label:
        out.append(Choice(key=LEFT, label=spec.left_label, count=len(pick(rows, LEFT))))
    counts: dict[str, int] = {}
    for r in rows:
        counts[r.status] = counts.get(r.status, 0) + 1
    order = [*spec.words, *sorted(counts.keys() - spec.words.keys())]
    return out + [Choice(key=s, label=words(spec, s)[0], count=counts[s])
                  for s in order if s in counts]


def contact_choices(kind: str, rows: list[Contact]) -> list[Choice]:
    left = len(pick(rows, LEFT))
    return [
        Choice(key="", label="All", count=len(rows)),
        Choice(key=LEFT, label="Owes us" if kind == "customers" else "We owe", count=left),
        Choice(key="none", label="Nothing open", count=len(rows) - left),
    ]


_KEYS: Final[dict[str, Callable[[Any], Any]]] = {
    "date": lambda r: r.date, "due": lambda r: r.due, "number": lambda r: r.number,
    "who": lambda r: r.who.casefold(), "name": lambda r: r.name.casefold(),
    "total": lambda r: r.total_aed, "left": lambda r: r.left_aed, "late": lambda r: r.late,
}
PAPER_SORTS: Final = ("date", "due", "number", "who", "total", "left", "late")
CONTACT_SORTS: Final = ("name", "left")


def ordered[T: (Paper, Contact)](rows: list[T], sort: str) -> list[T]:
    """By one column, ``-`` first for the largest first. A row with nothing in
    that column comes last either way; ties stay newest, or by name, first."""
    down, key = sort.startswith("-"), _KEYS[sort.lstrip("-")]
    if rows and isinstance(rows[0], Paper):
        rows = sorted(rows, key=lambda r: (r.date or date.min, r.number), reverse=True)
    else:
        rows = sorted(rows, key=_KEYS["name"])
    some = [r for r in rows if key(r) is not None]
    return sorted(some, key=key, reverse=down) + [r for r in rows if key(r) is None]


def add(values: Iterable[Decimal | None]) -> Decimal:
    return sum((v for v in values if v is not None), Decimal(0))


def counted(rows: Iterable[Paper], *, but: frozenset[str] = GONE) -> list[Paper]:
    return [r for r in rows if r.status not in but]


def sum_of(rows: list[Paper]) -> Sum:
    return Sum(count=len(rows), aed=add(r.total_aed for r in rows))


def left_of(rows: Iterable[Paper] | Iterable[Contact]) -> Sum:
    some = [r for r in rows if r.left > 0]
    return Sum(count=len(some), aed=add(r.left_aed for r in some))


def unpriced(rows: Iterable[Paper] | Iterable[Contact]) -> int:
    return sum(1 for r in rows
               if (r.total_aed is None if isinstance(r, Paper) else r.left_aed is None))


def by_month(lists: dict[PaperList, list[Paper]], today: date, months: int = 12) -> list[Month]:
    """The last twelve months, newest first. Drafts count only for quotes: ours
    stay drafts in Zoho after they are sent."""
    first, names = today.replace(day=1), []
    for _ in range(months):
        names.append(first.strftime("%Y-%m"))
        first = (first - timedelta(days=1)).replace(day=1)
    piles: dict[tuple[PaperList, str], list[Paper]] = {}
    for kind, rows in lists.items():
        for r in counted(rows, but=GONE if kind == "quotes" else GONE | {"draft"}):
            if r.date:
                piles.setdefault((kind, r.date.strftime("%Y-%m")), []).append(r)

    def of(kind: PaperList, month: str) -> Sum:
        return sum_of(piles.get((kind, month), []))

    return [Month(month=m, quotes=of("quotes", m), orders=of("sales-orders", m),
                  purchases=of("purchase-orders", m), bills=of("bills", m)) for m in names]


# ── one record ─────────────────────────────────────────────────────────


def _count(value: Any) -> float | None:
    number = amount(value)
    return None if number is None else float(number)


def _line(row: dict) -> Line:
    name, more = text(row.get("name")), str(row.get("description") or "").strip() or None
    done = row.get("quantity_invoiced", row.get("quantity_billed"))
    return Line(
        name=name or (more or "–").splitlines()[0], description=more if name else None,
        quantity=_count(row.get("quantity")), unit=text(row.get("unit")),
        rate=amount(row.get("rate")), amount=amount(row.get("item_total")), done=_count(done),
    )


def _linked(row: dict) -> list[Linked]:
    out: list[Linked] = []
    for kind, spec in SPECS.items():
        found = row.get(spec.endpoint)
        for one in found if isinstance(found, list) else []:
            if one_id := text(one.get(f"{spec.stem}_id")):
                status = str(one.get("status") or "").lower()
                out.append(Linked(
                    kind=kind, id=one_id, number=text(one.get(f"{spec.stem}_number")) or spec.name,
                    date=day(one.get("date")), label=words(spec, status)[0] if status else None,
                    total=amount(one.get("total"))))
    return out


def paper_detail(
    kind: PaperList, row: dict, rates: dict[str, Decimal], today: date
) -> PaperDetail:
    def extra(key: str) -> Decimal | None:
        """A charge worth a line of its own: there, and not nothing."""
        return amount(row.get(key)) or None

    return PaperDetail(
        **paper(kind, row, rates, today).model_dump(),
        lines=[_line(x) for x in row.get("line_items") or []],
        sub_total=amount(row.get("sub_total")), discount=extra("discount_total"),
        shipping=extra("shipping_charge"), adjustment=extra("adjustment"),
        tax=amount(row.get("tax_total")), paid=extra("payment_made"),
        terms=text(row.get("payment_terms_label")),
        notes=str(row.get("notes") or "").strip() or None, linked=_linked(row),
    )


#: A contact's papers of one kind shown at once; the list itself has the rest.
PER_GROUP: Final = 30


def contact_detail(
    who: Contact, papers: dict[PaperList, list[Paper]], missing: list[str]
) -> ContactDetail:
    groups = []
    for kind, rows in papers.items():
        mine = ordered([r for r in rows if r.who_id == who.id], "-date")
        if mine:
            groups.append(Group(kind=kind, label=SPECS[kind].many, count=len(mine),
                                total_aed=sum_of(counted(mine)).aed, rows=mine[:PER_GROUP]))
    return ContactDetail(**who.model_dump(), groups=groups, missing=missing)
