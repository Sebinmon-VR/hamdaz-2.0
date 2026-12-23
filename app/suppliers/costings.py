"""The costings' supplier quotes, as library records. SELECTs only.

A test costing (the word in its title) is left out. An offer is ``chosen``
only when the costing it was picked on was approved.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, noload

from app.models.comparison import SupplierQuote
from app.models.quoting import QuoteRequest, QuoteStatus
from app.quotewatch import offers as figures
from app.suppliers.library import Record

_TEST = re.compile(r"\btest(ing)?\b", re.I)


async def records(session: AsyncSession) -> list[Record]:
    requests = (await session.execute(select(
        QuoteRequest.id, QuoteRequest.comparison_id, QuoteRequest.selected_supplier_quote_id,
        QuoteRequest.status, QuoteRequest.reference, QuoteRequest.title,
    ).where(QuoteRequest.comparison_id.is_not(None)))).all()
    by_comparison = {r.comparison_id: r for r in requests}
    quotes = (await session.scalars(
        select(SupplierQuote).where(SupplierQuote.comparison_id.in_(list(by_comparison)))
        .options(defer(SupplierQuote.file_bytes), noload(SupplierQuote.comparison))
        .order_by(SupplierQuote.created_at)
    )).all()
    out: list[Record] = []
    for q in quotes:
        request = by_comparison[q.comparison_id]
        if _TEST.search(request.title or "") or _TEST.search(q.supplier_name or ""):
            continue
        offer: dict[str, Any] = {
            "quote_number": q.quote_number, "currency": q.currency, "validity": q.validity,
            "delivery_time": q.delivery_time, "payment_terms": q.payment_terms,
            "quoted_total": q.quoted_total, "discount": q.discount, "freight": q.freight,
            "tax": q.tax, "charges": q.charges or [],
            "items": [{
                "description": i.description, "part_number": i.part_number, "brand": i.brand,
                "unit": i.unit, "quantity": i.quantity, "unit_price": i.unit_price,
                "line_total": i.line_total,
            } for i in q.items],
        }
        approved = request.status == QuoteStatus.APPROVED
        # An approver has been through an approved costing's figures.
        problems = [] if approved else figures.sums(offer)
        suggested = {k: v for k, v in (q.detail_suggestions or {}).items() if not k.startswith("_")}
        out.append(Record(
            source="costing", key=f"costing:{q.id}", company=q.supplier_name, offer=offer,
            state="check" if problems else "ok", problems=problems,
            details=suggested, confirmed=dict(q.details or {}), offered_at=q.created_at,
            about={
                "supplier_quote_id": q.id, "quote_request_id": request.id,
                "reference": " · ".join(x for x in (request.reference, request.title) if x)[:300],
                "files": [q.file_name] if q.file_name else [],
                "chosen": approved and request.selected_supplier_quote_id == q.id,
            },
        ))
    return out


async def files(
    session: AsyncSession, records: list[Record]
) -> dict[str, tuple[bytes | None, str | None, str | None]]:
    """The documents kept on the given offers, by record key: only asked for
    the few whose supplier's name is doubtful."""
    ids = {r.about["supplier_quote_id"]: r.key for r in records}
    rows = (await session.execute(
        select(SupplierQuote.id, SupplierQuote.file_bytes, SupplierQuote.file_name,
               SupplierQuote.file_type).where(SupplierQuote.id.in_(list(ids)))
    )).all()
    return {ids[r.id]: (r.file_bytes, r.file_name, r.file_type) for r in rows}
