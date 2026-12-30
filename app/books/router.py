"""``/zoho``: the company's Zoho figures in our own pages, to read only.

Every route is a GET and carries the same guard. Lists come a page at a time,
already searched, sorted and added up, so a phone is never sent all of them.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Final

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status

from app.books import lists
from app.books.access import BOOKS_ROLES
from app.books.cache import BooksCache
from app.books.schemas import (
    ContactDetail,
    ContactList,
    Contacts,
    Items,
    Months,
    Overview,
    PaperDetail,
    PaperList,
    Papers,
)
from app.books.service import Books
from app.roles.deps import require_roles
from app.zoho.client import ZohoError, ZohoRateLimitError

router = APIRouter(prefix="/zoho", tags=["zoho"],
                   dependencies=[Depends(require_roles(*BOOKS_ROLES))])

PER_PAGE: Final = 50


def get_cache(request: Request) -> BooksCache:
    return request.app.state.books_cache


def get_books(
    request: Request, cache: Annotated[BooksCache, Depends(get_cache)],
    refresh: Annotated[bool, Query(description="Read Zoho again now")] = False,
) -> Books:
    return Books(request.app.state.zoho, cache, refresh=refresh)


Reader = Annotated[Books, Depends(get_books)]
Search = Annotated[str, Query(max_length=100)]
Page = Annotated[int, Query(ge=1, le=1000)]
#: Zoho's ids are digits. Anything else must not reach its address.
ZohoId = Annotated[str, Path(pattern=r"^\d{1,30}$")]


def _refused(exc: ZohoError) -> HTTPException:
    if isinstance(exc, ZohoRateLimitError):
        return HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc),
            headers={"Retry-After": str(exc.retry_after)} if exc.retry_after else None)
    return HTTPException(status.HTTP_502_BAD_GATEWAY, detail=str(exc))


def _sort(sort: str, allowed: tuple[str, ...]) -> str:
    if sort.removeprefix("-") not in allowed:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail=f"Sort by one of: {', '.join(allowed)}")
    return sort


def _page[T](rows: list[T], page: int) -> tuple[list[T], int, int]:
    """That page's rows, the page (the last one, if asked for one past it) and
    how many there are."""
    pages = max((len(rows) + PER_PAGE - 1) // PER_PAGE, 1)
    page = min(page, pages)
    return rows[(page - 1) * PER_PAGE: page * PER_PAGE], page, pages


@router.get("/overview")
async def overview(books: Reader) -> Overview:
    """What is owed both ways and what is still to do."""
    try:
        return await books.overview()
    except ZohoError as exc:
        raise _refused(exc) from exc


@router.get("/months")
async def months(books: Reader) -> Months:
    """Quotes, orders received, orders placed and bills, month by month."""
    try:
        return await books.months()
    except ZohoError as exc:
        raise _refused(exc) from exc


@router.get("/items")
async def items(request: Request, q: Search = "", page: Page = 1) -> Items:
    try:
        rows, more = await request.app.state.zoho.items_page(
            " ".join(q.split()), page=page, per_page=PER_PAGE)
    except ZohoError as exc:
        raise _refused(exc) from exc
    return Items(rows=[lists.item(r) for r in rows], page=page, more=more)


@router.get("/contacts/{kind}")
async def contacts(
    kind: ContactList, books: Reader, q: Search = "", show: Search = "",
    sort: Search = "-left", page: Page = 1,
) -> Contacts:
    """Customers and what they owe us, or suppliers and what we owe them."""
    _sort(sort, lists.CONTACT_SORTS)
    try:
        every, at = await books.contacts(kind)
    except ZohoError as exc:
        raise _refused(exc) from exc
    found = lists.matching_contacts(every, q)
    shown = lists.pick(found, show)
    rows, page, pages = _page(lists.ordered(shown, sort), page)
    return Contacts(
        rows=rows, count=len(shown), page=page, pages=pages,
        choices=lists.contact_choices(kind, found), left_aed=lists.left_of(shown).aed,
        unpriced=lists.unpriced(shown), read_at=at)


@router.get("/contacts/{kind}/{contact_id}")
async def contact(kind: ContactList, contact_id: ZohoId, books: Reader) -> ContactDetail:
    try:
        found = await books.contact(kind, contact_id)
    except ZohoError as exc:
        raise _refused(exc) from exc
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Not in Zoho any more.")
    return found


@router.get("/papers/{kind}")
async def papers(
    kind: PaperList, books: Reader, q: Search = "", show: Search = "",
    since: date | None = None, until: date | None = None,
    sort: Search = "-date", page: Page = 1,
) -> Papers:
    """Orders, bills, quotes or delivery notes."""
    _sort(sort, lists.PAPER_SORTS)
    try:
        every, at = await books.papers(kind)
    except ZohoError as exc:
        raise _refused(exc) from exc
    found = lists.matching_papers(every, q, since, until)
    shown = lists.pick(found, show)
    # Void ones are in the list but not in its sum, unless they are what was asked for.
    summed = shown if show in lists.GONE else lists.counted(shown)
    rows, page, pages = _page(lists.ordered(shown, sort), page)
    return Papers(
        rows=rows, count=len(shown), page=page, pages=pages,
        choices=lists.paper_choices(kind, found), total_aed=lists.sum_of(summed).aed,
        left_aed=lists.left_of(shown).aed, unpriced=lists.unpriced(summed), read_at=at)


@router.get("/papers/{kind}/{paper_id}")
async def paper(kind: PaperList, paper_id: ZohoId, books: Reader) -> PaperDetail:
    """One of them with its lines, as Zoho has it now."""
    try:
        return await books.paper(kind, paper_id)
    except ZohoError as exc:
        raise _refused(exc) from exc
