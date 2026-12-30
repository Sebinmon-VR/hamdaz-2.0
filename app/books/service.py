"""Zoho's lists, read through the cache and turned into ours."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final
from zoneinfo import ZoneInfo

from app.books import lists
from app.books.cache import BooksCache
from app.books.schemas import (
    Contact,
    ContactDetail,
    ContactList,
    Months,
    Overview,
    Paper,
    PaperDetail,
    PaperList,
)
from app.zoho.catalogue import BY_KEY
from app.zoho.client import ZohoBooks, ZohoError

logger = logging.getLogger("hamdaz.books")

_GULF: Final = ZoneInfo("Asia/Dubai")
_TYPE: Final[dict[str, str]] = {"customers": "customer", "suppliers": "vendor"}
#: The lists the first figures are made of, and the months. Quotes are by far
#: the longest list, so the figures don't wait for them.
_FIGURES: Final[tuple[PaperList, ...]] = ("sales-orders", "purchase-orders", "bills")
_MONTHS: Final[tuple[PaperList, ...]] = ("quotes", *_FIGURES)
#: How many of the largest, or the latest, the first page names.
_TOP: Final = 5


def today() -> date:
    return datetime.now(_GULF).date()


class Books:
    """One request's reading."""

    def __init__(self, zoho: ZohoBooks, cache: BooksCache, *, refresh: bool = False) -> None:
        self._zoho = zoho
        self._cache = cache
        self._refresh = refresh

    async def _sweep(self, endpoint: str) -> list[dict]:
        return await self._cache.sweep(
            endpoint, lambda page: self._zoho.page_of(BY_KEY[endpoint], page))

    async def rates(self) -> dict[str, Decimal]:
        async def read() -> dict[str, Decimal]:
            return lists.rates_of(await self._zoho.currencies())

        # Never read again on "Refresh": a rate doesn't move while somebody looks.
        return (await self._cache.get("rates", read))[0]

    async def papers(self, kind: PaperList) -> tuple[list[Paper], datetime]:
        async def read() -> list[Paper]:
            rates, rows = await asyncio.gather(
                self.rates(), self._sweep(lists.SPECS[kind].endpoint))
            now = today()
            return [lists.paper(kind, r, rates, now) for r in rows]

        return await self._cache.get(kind, read, refresh=self._refresh)

    async def contacts(self, kind: ContactList) -> tuple[list[Contact], datetime]:
        """Zoho keeps both in one list, so one reading serves both pages."""
        async def read() -> dict[str, list[Contact]]:
            rows = await self._sweep("contacts")
            return {k: [lists.contact(r) for r in rows if r.get("contact_type") == t]
                    for k, t in _TYPE.items()}

        both, at = await self._cache.get("contacts", read, refresh=self._refresh)
        return both[kind], at

    async def paper(self, kind: PaperList, paper_id: str) -> PaperDetail:
        """One record as it is now, with its lines. Never from the cache."""
        rates, row = await asyncio.gather(
            self.rates(), self._zoho.get_row(BY_KEY[lists.SPECS[kind].endpoint], paper_id))
        return lists.paper_detail(kind, row, rates, today())

    async def contact(self, kind: ContactList, contact_id: str) -> ContactDetail | None:
        rows, _ = await self.contacts(kind)
        who = next((r for r in rows if r.id == contact_id), None)
        if who is None:
            return None
        got, missing = await self._each(
            {k: self.papers for k in lists.OF_CONTACT[kind]})
        return lists.contact_detail(who, {k: v[0] for k, v in got.items()}, missing)

    async def overview(self) -> Overview:
        got, missing = await self._each(
            {k: self.papers for k in _FIGURES} | {k: self.contacts for k in _TYPE},
            all_failed=True)
        out = Overview(missing=missing, read_at=min(at for _, at in got.values()))
        rows: dict[str, Any] = {k: v[0] for k, v in got.items()}
        if (r := rows.get("customers")) is not None:
            out.owed_to_us = lists.left_of(r)
            out.customers = _largest(r)
        if (r := rows.get("suppliers")) is not None:
            out.we_owe = lists.left_of(r)
            out.suppliers = _largest(r)
        if (r := rows.get("bills")) is not None:
            late = lists.pick(r, "overdue")          # what its list shows
            out.bills_unpaid, out.bills_late = lists.left_of(r), lists.left_of(late)
            out.late_bills = lists.ordered(late, "-late")[:_TOP]
        if (r := rows.get("sales-orders")) is not None:
            out.to_invoice, out.orders = lists.left_of(r), _largest(r)
        if (r := rows.get("purchase-orders")) is not None:
            out.to_be_billed = lists.left_of(r)
        out.unpriced = sum(lists.unpriced(lists.pick(rows[k], lists.LEFT))
                           for k in _FIGURES if k in rows)
        return out

    async def months(self) -> Months:
        got, missing = await self._each({k: self.papers for k in _MONTHS}, all_failed=True)
        return Months(rows=lists.by_month({k: v[0] for k, v in got.items()}, today()),
                      missing=missing, read_at=min(at for _, at in got.values()))

    async def _each(
        self, reads: dict[Any, Callable[[Any], Awaitable[Any]]], *, all_failed: bool = False
    ) -> tuple[dict[Any, Any], list[str]]:
        """Read side by side. One Zoho won't give is named, and the rest stay;
        only when none came (and ``all_failed``) does the whole reading fail."""
        answers = await asyncio.gather(*(f(k) for k, f in reads.items()), return_exceptions=True)
        got, missing, first = {}, [], None
        for key, answer in zip(reads, answers, strict=True):
            if isinstance(answer, ZohoError):
                logger.warning("zoho list %s not read: %s", key, answer)
                missing.append(key)
                first = first or answer
            elif isinstance(answer, BaseException):
                raise answer
            else:
                got[key] = answer
        if all_failed and not got and first:
            raise first
        return got, missing


def _largest[T: (Paper, Contact)](rows: list[T]) -> list[T]:
    return lists.ordered(lists.pick(rows, lists.LEFT), "-left")[:_TOP]
