"""Putting offers into the library: which supplier each belongs to.

The same company arrives as "rsuae.com" on a costing and "Installations
Middle East Co. L.L.C" in a mail. An offer goes to the supplier with the same
**tax number**, else the same **email domain** (never gmail or ours), else the
same **name** without its legal ending. Two different tax numbers are never
merged. A name that is only *like* another's is not merged either: both are
flagged for a person (the To check tab).

What a person typed is never written over; the mail and the documents only
fill what is blank, and each field says where it came from. No model here.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from difflib import SequenceMatcher
from typing import Any, Final

from app.comparison.supplier_details import is_own_company
from app.models.supplier import Supplier, SupplierOffer, SupplierPrice
from app.quotewatch import offers as figures
from app.quoting.details_reader import clean

PERSON: Final = "person"
#: Mail anybody can have, and domains that are ours or a customer's.
NOT_THEIRS: Final = frozenset({
    "126.com", "163.com", "qq.com", "vismaonline.com", "eaccounting.vismaonline.com",
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com", "icloud.com",
    "hamdaz.com", "hamdaztech.com", "adnoc.ae", "eim.ae", "emirates.net.ae",
})
#: Words half the trade uses: two names alike only in these are not alike.
_COMMON: Final = re.compile(
    r"\b(general|trading|trdg|equipments?|technolog(y|ies)|technical|electronics?|electricals?|"
    r"systems?|solutions?|services?|telecom(munications?)?|computers?|safety|supplies|supply|"
    r"industrial|international|group|middle east|gulf|uae|dubai|abu dhabi|and|the|for|of|me)\b",
    re.I)
_LEGAL: Final = re.compile(
    r"\b(l\.?\s?l\.?\s?c|fz[- ]?llc|fz[- ]?l\.?l\.?c|fze|fzco|fzc|dmcc|w\.?\s?l\.?\s?l|ltd|limited|"
    r"inc|gmbh|b\.?v|pvt|private|pte|s\.?a\.?r\.?l|s\.?a\.?s|est|establishment|co|company|"
    r"s\.?p\.?c|sole proprietorship|o\.?p\.?c|corp(oration)?)\b\.?", re.I)


@dataclass
class Record:
    """One offer, from either source, ready to be filed."""

    source: str
    key: str
    company: str | None
    offer: dict[str, Any]
    state: str
    problems: list[str] = field(default_factory=list)
    #: What the document says about them, and what a person confirmed.
    details: dict[str, Any] = field(default_factory=dict)
    confirmed: dict[str, Any] = field(default_factory=dict)
    offered_at: datetime | None = None
    #: Columns copied onto the offer as they are (mailbox, reference, ids …).
    about: dict[str, Any] = field(default_factory=dict)


def name_key(name: str | None) -> str:
    bare = _LEGAL.sub(" ", name or "")
    return re.sub(r"[^a-z0-9]", "", bare.lower())[:200]


def part_key(value: str | None) -> str | None:
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())[:120] or None


def tax_key(value: Any) -> str:
    """A tax number's own characters, without its label; nothing for "00 Rep 01"."""
    if uae := re.search(r"(?<!\d)1\d\d(?:[ -]?\d){12}(?!\d)", str(value or "")):
        return re.sub(r"\D", "", uae[0])  # whatever is printed beside it
    said = re.sub(r"\b(?:TRN|VAT|GSTIN|GST|TAX|REG|NUMBER|NO)\b", " ", str(value or "").upper())
    bare = re.sub(r"[^A-Z0-9]", "", said)
    return bare if sum(c.isdigit() for c in bare) >= 8 else ""


def _real_name(name: str | None) -> bool:
    """A company's name rather than a domain, a file or a heading."""
    said = (name or "").strip()
    if len(name_key(said)) < 3 or is_own_company(said):
        return False
    return not re.fullmatch(r"[\w-]+(\.[\w-]+)+", said) and not re.search(r"\d{5,}", said)


def own_words(name: str | None) -> str:
    """What is left of a name that is theirs alone: "athena"."""
    return re.sub(r"[^a-z0-9]", "", _COMMON.sub(" ", _LEGAL.sub(" ", name or "")).lower())


def domains_of(record: Record) -> list[str]:
    """The supplier's own email domains. A mail's sender says who they are.
    A costing's document may print several companies' addresses (a comparison
    sheet, a brand, a bank): it counts only when they are all one domain."""
    sender = record.about.get("sender_email")
    emails = [sender] if sender else (
        record.confirmed.get("emails") or record.details.get("emails") or [])
    out: list[str] = []
    for email in emails:
        domain = str(email or "").rpartition("@")[2].lower().strip(". ")
        if domain and domain not in out and not any(
            domain == d or domain.endswith(f".{d}") for d in NOT_THEIRS
        ):
            out.append(domain)
    return out if len(out) == 1 else []


def _close(a: str, b: str) -> bool:
    return len(a) >= 5 and len(b) >= 5 and SequenceMatcher(None, a, b).ratio() >= 0.88


class Library:
    """The suppliers known so far, and new offers filed among them. Works on
    plain objects, so a dry run is the same code without the saving."""

    def __init__(self, known: Iterable[Supplier] = (), ours: Iterable[str] = ()) -> None:
        #: Our own people's names: on a quote as its reader, never its contact.
        self.ours = {" ".join(n.split()).casefold() for n in ours if n}
        self.suppliers: list[Supplier] = list(known)
        self.keys = {o.source_key for s in self.suppliers for o in s.offers}
        self.added: list[Supplier] = []
        self.skipped: list[tuple[str, str]] = []
        self.filed = self.joined = 0

    def find(self, record: Record) -> Supplier | None:
        tax = tax_key(record.confirmed.get("tax_id") or record.details.get("tax_id"))
        domains, name = set(domains_of(record)), name_key(record.company)

        def clash(s: Supplier) -> bool:
            theirs = tax_key((s.details or {}).get("tax_id"))
            return bool(tax and theirs and tax != theirs)

        if tax:
            for s in self.suppliers:
                if tax_key((s.details or {}).get("tax_id")) == tax:
                    return s
        for s in self.suppliers:
            if domains & set(s.domains or []) and not clash(s):
                return s
        if len(name) >= 4:
            for s in self.suppliers:
                names = {s.name_key, *(name_key(a) for a in s.aliases or [])}
                if name in names and not clash(s):
                    return s
        return None

    def add(self, record: Record) -> Supplier | None:
        """File one offer. None when it is already in, or names nobody."""
        if record.key in self.keys:
            return None
        found = self.find(record)
        fallback = (domains_of(record) or [None])[0]
        name = record.company if _real_name(record.company) else None
        if found is None and not (name or fallback):
            self.skipped.append((record.key, "no supplier name or address on it"))
            return None
        if found is None:
            found = Supplier(name=(name or fallback)[:200], name_key=name_key(name or fallback),
                             aliases=[], domains=[], details={}, sources={}, flags=[],
                             is_supplier=True, offers=[])
            self.suppliers.append(found)
            self.added.append(found)
        self._describe(found, record, name)
        if self._same_quote(found, record):
            self.joined += 1
        else:
            found.offers.append(_offer_row(record))
            self.filed += 1
        self.keys.add(record.key)
        return found

    def _describe(self, s: Supplier, record: Record, name: str | None) -> None:
        if name and name.casefold() != s.name.casefold():
            better = s.sources.get("name") != PERSON and (
                not _real_name(s.name) or (bool(_LEGAL.search(name)) and not _LEGAL.search(s.name))
            )
            old, new = (s.name, name) if better else (name, s.name)
            s.name, s.name_key = new[:200], name_key(new)
            if old.casefold() not in {a.casefold() for a in s.aliases}:
                s.aliases = [*s.aliases, old][:12]
        s.domains = [*s.domains, *(d for d in domains_of(record) if d not in s.domains)][:8]
        details, sources = dict(s.details), dict(s.sources)
        for given, source in ((record.confirmed, PERSON), (record.details, record.key)):
            for key, value in clean(given)[0].items() if given else ():
                if key == "tax_id" and not tax_key(value):
                    continue
                have = details.get(key)
                if key in ("phone", "mobile") and _OUR_PHONE.search(re.sub(r"\D", "", str(value))):
                    continue
                if key == "contact_person" and source != PERSON:
                    value = person(value)
                    if not value or value.casefold() in self.ours:
                        continue
                if key == "emails":
                    details[key] = unglued([*(have or []), *value])[:10]
                    sources.setdefault(key, source)
                elif not have or (source == PERSON and sources.get(key) != PERSON):
                    details[key], sources[key] = value, source
                elif key == "iban" and have != value:
                    self._flag(s, "iban", f"A different IBAN was given: {value} (we have {have})")
        s.details, s.sources = details, sources

    @staticmethod
    def _flag(s: Supplier, kind: str, said: str, **more: Any) -> None:
        if said not in {f["text"] for f in s.flags}:
            s.flags = [*s.flags, {"kind": kind, "text": said, **more}]

    @staticmethod
    def _same_quote(s: Supplier, record: Record) -> bool:
        """The same quote met twice (its mail, and the costing it went into):
        one offer, with what each source knows."""
        number, total = part_key(record.offer.get("quote_number")), figures.dec(
            record.offer.get("quoted_total"))
        for o in s.offers:
            again = o.source == record.source
            if again and record.source != "mail":
                continue
            same_total = total is not None and o.total is not None and not figures.differ(
                total, o.total)
            same_number = bool(number) and part_key(o.quote_number) == number
            if again and not (same_number and same_total):
                continue  # two mails: one offer only when number and total both match
            if same_number:
                if total is not None and o.total is not None and not same_total:
                    continue  # a revision under the same number
            elif not (same_total and record.offer.get("currency") == o.currency):
                continue
            for key, value in record.about.items():
                if value and not getattr(o, key, None):
                    setattr(o, key, value)
            return True
        return False

    def flag_alike(self) -> int:
        """Suppliers whose names are close enough to be the same company."""
        found, new = 0, {id(s) for s in self.added}
        words = [own_words(s.name) for s in self.suppliers]
        sites = [{d.split(".")[0] for d in s.domains if len(d.split(".")[0]) >= 5}
                 for s in self.suppliers]
        for i, a in enumerate(self.suppliers):
            for j in range(i + 1, len(self.suppliers)):
                b = self.suppliers[j]
                if id(a) not in new and id(b) not in new:
                    continue  # looked at before: a person may have said it's fine
                short, long = sorted((words[i], words[j]), key=len)
                full = sorted((a.name_key, b.name_key), key=len)
                alike = (
                    (len(short) >= 4 and (long.startswith(short) or _close(short, long)))
                    or (len(full[0]) >= 7 and full[1].startswith(full[0]))
                    # "ADSC CCTV" and adscctv.com
                    or any(_close(a.name_key, d) for d in sites[j])
                    or any(_close(b.name_key, d) for d in sites[i])
                )
                if alike:
                    found += 1
                    self._flag(a, "alike", f"May be the same company as {b.name}")
                    self._flag(b, "alike", f"May be the same company as {a.name}")
        return found


#: Our own office number, from our signature under a supplier's reply.
_OUR_PHONE = re.compile(r"23090211$")
_WHEN = re.compile(r"\d\s*(?:-|–|to)?\s*\d*\s*(?:working|business|calendar)?\s*(?:day|week|month|"
                   r"wk|hour|hr)|\b(?:day|week|month)s?\b|stock|immediate"
                   r"|\d+[/.-]\d+[/.-]\d+", re.I)


def person(value: Any) -> str | None:
    """A contact's name alone: no phone number, job title or label after it."""
    name = re.split(r",|\+?\d|\b(?:tel|phone|mob(?:ile)?|contact|page)\b", str(value or ""),
                    maxsplit=1, flags=re.I)[0].strip(" -:.")
    return name if len(re.findall(r"[^\W\d_]", name)) >= 2 else None


def unglued(emails: Iterable[str]) -> list[str]:
    """Without a printed label run into the address: "frominfo@x.com" beside "info@x.com"."""
    given = list(dict.fromkeys(emails))
    return [e for e in given if not any(e == f"{label}{other}" for other in given
                                        for label in ("from", "to", "email", "mail"))]


#: Where an offer came from. Always all set, so rows are written in one batch.
_ABOUT = (
    "supplier_quote_id", "quote_request_id", "reference", "mailbox", "sender_email",
    "sender_name", "subject", "web_link",
)


def _offer_row(record: Record) -> SupplierOffer:
    given = record.offer

    def said(key: str) -> str | None:
        return str(given.get(key) or "").strip() or None

    delivery = said("delivery_time")
    prices = []
    for n, item in enumerate(given.get("items") or []):
        number = str(item.get("part_number") or "").strip()[:120] or None
        unit = str(item.get("unit") or "").strip()  # a price read into it is not a unit
        prices.append(SupplierPrice(
            position=n, description=str(item.get("description") or number or "Item"),
            part_number=number, part_key=part_key(number),
            brand=str(item.get("brand") or "").strip()[:120] or None,
            unit=unit[:40] if re.search(r"[^\W\d_]", unit) else None,
            quantity=figures.dec(item.get("quantity")),
            unit_price=figures.dec(item.get("unit_price")),
            line_total=figures.dec(item.get("line_total")),
        ))
    total = figures.dec(given.get("quoted_total"))
    return SupplierOffer(
        source=record.source, source_key=record.key, offered_at=record.offered_at,
        quote_number=(said("quote_number") or "")[:100] or None,
        currency=(said("currency") or "")[:3] or None,
        total=total.quantize(Decimal("0.01")) if total is not None else None,
        validity=said("validity"), 
        delivery_time=delivery if delivery and _WHEN.search(delivery) else None,
        payment_terms=said("payment_terms") or (record.details.get("payment_terms") or None),
        state=record.state, problems=list(record.problems), prices=prices,
        **(dict.fromkeys(_ABOUT) | record.about),
    )
