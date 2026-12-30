"""What the Zoho module answers. Amounts are strings, exact to the cent.

Every amount in another currency also comes in dirhams (``*_aed``), at Zoho's
own rate; ``None`` there means Zoho has no usable rate for it, never zero.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel

Tone = Literal["good", "warn", "bad", "plain"]
#: The lists made of dated papers, as the address names them.
PaperList = Literal["sales-orders", "purchase-orders", "bills", "quotes", "delivery-notes"]
ContactList = Literal["customers", "suppliers"]


class Paper(BaseModel):
    """One order, bill, quote or delivery note."""

    id: str
    number: str
    reference: str | None = None
    who: str
    who_id: str | None = None
    date: dt.date | None = None
    #: A bill's due date, a quote's expiry, an order's delivery date.
    due: dt.date | None = None
    status: str
    label: str
    tone: Tone = "plain"
    #: Days past ``due``, while something is still to be done about it.
    late: int = 0
    currency: str
    total: Decimal
    total_aed: Decimal | None = None
    #: Still to pay, to invoice or to be billed. Zero once it is done.
    left: Decimal = Decimal(0)
    left_aed: Decimal | None = Decimal(0)
    by: str | None = None


class Contact(BaseModel):
    """A customer or a supplier, and what is open between us."""

    id: str
    name: str
    person: str | None = None
    email: str | None = None
    phone: str | None = None
    terms: str | None = None
    active: bool = True
    currency: str
    #: A customer: what they owe us. A supplier: what we owe them.
    left: Decimal = Decimal(0)
    left_aed: Decimal | None = Decimal(0)
    #: Credit not used yet, in dirhams.
    credit_aed: Decimal = Decimal(0)


class Item(BaseModel):
    id: str
    name: str
    description: str | None = None
    unit: str | None = None
    active: bool = True
    sell: Decimal | None = None
    buy: Decimal | None = None
    tax: str | None = None


class Choice(BaseModel):
    """One way to narrow a list, and how many it leaves."""

    key: str
    label: str
    count: int


class Papers(BaseModel):
    rows: list[Paper]
    #: How many match, over all pages.
    count: int
    page: int
    pages: int
    choices: list[Choice]
    #: Over every row that matches, not only this page. Void ones are left out.
    total_aed: Decimal
    left_aed: Decimal
    #: Rows left out of the sums, as Zoho has no rate for their currency.
    unpriced: int = 0
    read_at: dt.datetime


class Contacts(BaseModel):
    rows: list[Contact]
    count: int
    page: int
    pages: int
    choices: list[Choice]
    left_aed: Decimal
    unpriced: int = 0
    read_at: dt.datetime


class Items(BaseModel):
    rows: list[Item]
    page: int
    #: Zoho doesn't say how many items match, only whether more follow.
    more: bool


class Line(BaseModel):
    name: str
    description: str | None = None
    quantity: float | None = None
    unit: str | None = None
    rate: Decimal | None = None
    amount: Decimal | None = None
    #: How many are invoiced (a sales order) or billed (a purchase order).
    done: float | None = None


class Linked(BaseModel):
    """Another paper this one led to or came from. It opens here too."""

    kind: PaperList
    id: str
    number: str
    date: dt.date | None = None
    label: str | None = None
    total: Decimal | None = None


class PaperDetail(Paper):
    lines: list[Line]
    sub_total: Decimal | None = None
    discount: Decimal | None = None
    shipping: Decimal | None = None
    adjustment: Decimal | None = None
    tax: Decimal | None = None
    paid: Decimal | None = None
    terms: str | None = None
    notes: str | None = None
    linked: list[Linked] = []


class Group(BaseModel):
    """One contact's papers of one kind, newest first."""

    kind: PaperList
    label: str
    count: int
    total_aed: Decimal
    rows: list[Paper]


class ContactDetail(Contact):
    groups: list[Group]
    #: Kinds Zoho would not give just now.
    missing: list[str] = []


class Sum(BaseModel):
    count: int = 0
    aed: Decimal = Decimal(0)


class Month(BaseModel):
    #: "2026-12"
    month: str
    quotes: Sum
    orders: Sum
    purchases: Sum
    bills: Sum


class Months(BaseModel):
    """The last twelve months, newest first."""

    rows: list[Month]
    missing: list[str] = []
    read_at: dt.datetime


class Overview(BaseModel):
    owed_to_us: Sum | None = None
    we_owe: Sum | None = None
    bills_unpaid: Sum | None = None
    bills_late: Sum | None = None
    to_invoice: Sum | None = None
    to_be_billed: Sum | None = None
    customers: list[Contact] = []
    suppliers: list[Contact] = []
    late_bills: list[Paper] = []
    orders: list[Paper] = []
    #: Lists Zoho would not give just now; their figures above are ``None``.
    missing: list[str] = []
    unpriced: int = 0
    read_at: dt.datetime
