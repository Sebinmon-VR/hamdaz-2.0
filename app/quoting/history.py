"""What happened before: views 7–10 of the approver analytics plan.

7. the chance of winning, and how our past quotes did at each margin;
8. this customer's history;
9. the same items, quoted before;
10. the supplier's track record.

**Where outcomes come from.** Zoho Books' estimate history is the only record
of whether a quote was won (accepted or invoiced) or lost (declined or
expired) — see ``probability.py`` — and our quotes are matched to it by their
reference, which is the estimate number. Read-only: nothing is written to
Zoho, and the sweep is the one the win rates already cache.

**Honest numbers.** Every figure carries how many quotes it rests on. A margin
band with fewer than :data:`MIN_DECIDED` decided quotes behind the whole
chart is not drawn: a rate from four quotes is noise wearing a percent sign.

Past quotes are read as columns, not whole rows: a quote's supplier files are
megabytes, and none is needed here.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import func, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.comparison import SupplierQuote, SupplierQuoteItem
from app.models.quoting import QuoteRequest, QuoteRequestItem, QuoteReview
from app.quoting.probability import LOST, WON, WinRates
from app.quoting.service import _part_key

logger = logging.getLogger("hamdaz.quoting.history")

#: Fewer decided quotes than this behind the margin chart, and it isn't drawn.
MIN_DECIDED: Final = 10
#: Margin bands, as a share of the selling price.
BANDS: Final = ((None, 15, "under 15%"), (15, 20, "15–20%"), (20, 25, "20–25%"),
                (25, 30, "25–30%"), (30, None, "30% and over"))
_PAST_PER_ITEM: Final = 6
_ZERO: Final = Decimal(0)


def _outcome(status: str | None) -> str:
    status = (status or "").casefold()
    if status in WON:
        return "won"
    if status in LOST:
        return "lost"
    return "open"


def _band(margin: Decimal) -> str:
    for low, high, label in BANDS:
        if (low is None or margin >= low) and (high is None or margin < high):
            return label
    return BANDS[-1][2]


def _key(column):
    """A part number as ``_part_key`` writes it, in SQL: lower, alphanumerics only."""
    return func.regexp_replace(func.lower(func.coalesce(column, "")), "[^a-z0-9]", "", "g")


async def gather(
    session: AsyncSession,
    request: QuoteRequest,
    *,
    lines: list[dict[str, Any]],
    zoho,
    win_rates: WinRates | None,
) -> dict[str, Any]:
    """Views 7–10. Never raises: a part that can't be read says so instead."""
    out: dict[str, Any] = {"zoho": "ok"}
    estimates: list[dict[str, Any]] = []
    if win_rates is not None and zoho is not None:
        try:
            estimates = await win_rates.history(zoho)
        except Exception as exc:  # noqa: BLE001 - the views say so
            logger.info("estimate history unavailable for verification: %s", exc)
            out["zoho"] = f"Zoho's estimate history couldn't be read: {exc}"[:300]
    else:
        out["zoho"] = "Zoho's estimate history isn't available here."
    by_number = {e["number"].casefold(): e for e in estimates if e.get("number")}

    def outcome_of(reference: str | None) -> str | None:
        row = by_number.get((reference or "").casefold())
        return _outcome(row["status"]) if row else None

    out["chance"] = _chance(request)
    try:
        out["customer"] = await _customer(session, request, estimates)
        out["margins"] = await _margins(session, request, outcome_of)
        out["items"] = await _items(session, request, lines, outcome_of)
        out["suppliers"] = await _suppliers(session, request, lines, outcome_of)
    except Exception:  # noqa: BLE001 - history is extra; the check stands without it
        logger.exception("history views for quote %s could not be built", request.id)
        out["error"] = "The history couldn't be read this time."
    return out


def _chance(request: QuoteRequest) -> dict[str, Any] | None:
    """View 7, first half: the win chance the quote already carries."""
    if request.win_probability is None:
        return None
    basis = request.win_basis or {}
    return {
        "probability": str(request.win_probability),
        "customer_decided": basis.get("customer_decided"),
        "customer_won": basis.get("customer_won"),
        "organisation_decided": basis.get("organisation_decided"),
        "organisation_baseline": basis.get("organisation_baseline"),
        "note": basis.get("note"),
    }


async def _customer(
    session: AsyncSession, request: QuoteRequest, estimates: list[dict[str, Any]]
) -> dict[str, Any]:
    """View 8: this customer, from Zoho's estimates and our own quotes."""
    name = (request.customer_name or "").strip().casefold()
    theirs = [e for e in estimates if (e.get("customer") or "").casefold() == name]
    year_ago = (datetime.now(UTC) - timedelta(days=365)).date().isoformat()
    recent = [e for e in theirs if str(e.get("date") or "") >= year_ago]

    def counts(rows: list[dict[str, Any]]) -> dict[str, Any]:
        won = [r for r in rows if _outcome(r["status"]) == "won"]
        lost = [r for r in rows if _outcome(r["status"]) == "lost"]
        return {
            "quotes": len(rows),
            "won": len(won),
            "lost": len(lost),
            "open": len(rows) - len(won) - len(lost),
            "won_value": str(sum((Decimal(str(r.get("total") or 0)) for r in won), _ZERO)),
        }

    ours = (
        await session.execute(
            select(
                func.count(func.distinct(QuoteRequest.id)),
                func.count(func.distinct(QuoteReview.request_id)),
            )
            .select_from(QuoteRequest)
            .outerjoin(
                QuoteReview,
                (QuoteReview.request_id == QuoteRequest.id) & (QuoteReview.action == "negotiate"),
            )
            .where(
                func.lower(func.trim(QuoteRequest.customer_name)) == name,
                QuoteRequest.id != request.id,
            )
        )
    ).one()
    return {
        "name": request.customer_name,
        "all": counts(theirs),
        "last_12_months": counts(recent),
        "last_quoted": max((str(e.get("date") or "") for e in theirs), default=None),
        "ours": {"quotes": int(ours[0] or 0), "came_back_for_discount": int(ours[1] or 0)},
    }


async def _margins(session: AsyncSession, request: QuoteRequest, outcome_of) -> dict[str, Any]:
    """View 7, second half: how our past quotes did at each margin.

    The margin is the goods margin — the selling price against what the lines
    cost — on quotes whose every line was costed: the landed cost of an old
    quote is not worth rebuilding for a band it would rarely change."""
    rows = (
        await session.execute(
            select(
                QuoteRequest.reference,
                func.sum(QuoteRequestItem.quantity * QuoteRequestItem.rate
                         - QuoteRequestItem.discount),
                func.sum(QuoteRequestItem.quantity * func.coalesce(QuoteRequestItem.cost_rate, 0)),
                func.bool_and(QuoteRequestItem.cost_rate > 0),
            )
            .join(QuoteRequestItem, QuoteRequestItem.request_id == QuoteRequest.id)
            .where(QuoteRequest.id != request.id, QuoteRequest.reference.is_not(None))
            .group_by(QuoteRequest.id, QuoteRequest.reference)
        )
    ).all()
    bands: dict[str, list[int]] = {label: [0, 0] for _, _, label in BANDS}
    decided = 0
    for reference, sale, cost, all_costed in rows:
        outcome = outcome_of(reference)
        if outcome not in ("won", "lost") or not all_costed or not sale or sale <= 0:
            continue
        margin = (Decimal(sale) - Decimal(cost)) / Decimal(sale) * 100
        band = bands[_band(margin)]
        band[1] += 1
        band[0] += 1 if outcome == "won" else 0
        decided += 1
    goods = sum((i.quantity or _ZERO) * (i.rate or _ZERO) for i in request.items)
    costs = sum((i.quantity or _ZERO) * (i.cost_rate or _ZERO) for i in request.items)
    this_band = _band((goods - costs) / goods * 100) if goods > 0 else None
    return {
        "decided": decided,
        "enough": decided >= MIN_DECIDED,
        "this_band": this_band,
        "bands": [
            {"band": label, "won": won, "decided": total}
            for label, (won, total) in bands.items()
        ],
    }


async def _items(
    session: AsyncSession, request: QuoteRequest, lines: list[dict[str, Any]], outcome_of
) -> list[dict[str, Any]]:
    """View 9: each line's part number, on our earlier quotes."""
    keys = {
        key: line for line in lines
        if len(key := _part_key(line.get("part") or "")) >= 4
    }
    if not keys:
        return []
    rows = (
        await session.execute(
            select(
                _key(QuoteRequestItem.item_code),
                QuoteRequest.reference,
                QuoteRequest.customer_name,
                QuoteRequest.created_at,
                QuoteRequest.currency,
                QuoteRequestItem.quantity,
                QuoteRequestItem.cost_rate,
                QuoteRequestItem.rate,
            )
            .join(QuoteRequest, QuoteRequest.id == QuoteRequestItem.request_id)
            .where(
                _key(QuoteRequestItem.item_code).in_(list(keys)),
                QuoteRequest.id != request.id,
            )
            .order_by(QuoteRequest.created_at.desc())
        )
    ).all()
    past: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for key, reference, customer, created, currency, qty, cost, rate in rows:
        if len(past[key]) >= _PAST_PER_ITEM:
            continue
        margin = (
            str(((rate - cost) / rate * 100).quantize(Decimal("0.1")))
            if rate and cost and rate > 0 else None
        )
        past[key].append({
            "date": created.date().isoformat() if created else None,
            "reference": reference,
            "customer": customer,
            "currency": currency,
            "quantity": str(qty),
            "cost": str(cost) if cost is not None else None,
            "sell": str(rate),
            "margin_percent": margin,
            "outcome": outcome_of(reference),
        })
    return [
        {"line": line["line"], "part": line.get("part"), "name": line["name"], "past": past[key]}
        for key, line in keys.items()
        if past.get(key)
    ]


async def _suppliers(
    session: AsyncSession, request: QuoteRequest, lines: list[dict[str, Any]], outcome_of
) -> list[dict[str, Any]]:
    """View 10: each supplier the lines come from, on our earlier quotes —
    how often they quoted, were chosen, and won; and what they charged before
    for the same parts."""
    names = {line["supplier"] for line in lines if line.get("supplier")}
    if not names:
        return []
    this = request.comparison_id
    keys = {_part_key(line.get("part") or "") for line in lines} - {""}
    out = []
    for name in sorted(names):
        rows = (
            await session.execute(
                select(
                    SupplierQuote.id,
                    SupplierQuote.created_at,
                    QuoteRequest.reference,
                    QuoteRequest.selected_supplier_quote_id,
                )
                .join(QuoteRequest, QuoteRequest.comparison_id == SupplierQuote.comparison_id)
                .where(
                    func.lower(func.trim(SupplierQuote.supplier_name)) == name.strip().casefold(),
                    SupplierQuote.comparison_id != this if this else true(),
                )
            )
        ).all()
        chosen = [r for r in rows if r.selected_supplier_quote_id == r.id]
        results = [outcome_of(r.reference) for r in chosen]
        prices = []
        if rows and keys:
            price_rows = (
                await session.execute(
                    select(
                        _key(SupplierQuoteItem.part_number),
                        SupplierQuoteItem.unit_price,
                        SupplierQuote.currency,
                        SupplierQuote.created_at,
                    )
                    .join(SupplierQuote, SupplierQuote.id == SupplierQuoteItem.quote_id)
                    .where(
                        SupplierQuote.id.in_([r.id for r in rows]),
                        _key(SupplierQuoteItem.part_number).in_(list(keys)),
                    )
                    .order_by(SupplierQuote.created_at)
                )
            ).all()
            prices = [
                {"part": key, "price": str(price), "currency": currency,
                 "date": created.date().isoformat() if created else None}
                for key, price, currency, created in price_rows
            ]
        out.append({
            "name": name,
            "quoted": len(rows),
            "chosen": len(chosen),
            "won": results.count("won"),
            "lost": results.count("lost"),
            "earlier_prices": prices[-12:],
        })
    return out

