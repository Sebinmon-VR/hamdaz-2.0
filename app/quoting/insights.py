"""What the approver sees at a glance, from the quote and its check.

Views 1–6 of the approver analytics plan (30 Nov 2026), each worked out here
from what the verification has already read — nothing is looked up, nothing
costs anything:

1. where the money goes — the sale, down through what the supplier charges and
   what was added, to the margin;
2. each line's margin two ways — already on the lines, drawn by the report;
3. what the landed cost is made of;
4. how far a discount can go before the walk-away and before a loss;
5. the chosen supplier against the other offers, line by line;
6. the risks and dates — validity, the bid closing date, delivery, payment.

Everything is decimal strings in a dict, stored with the check, so the report
printed from it later draws what was true when it ran.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final

from app.models.quoting import QuoteRequest
from app.quoting.report import CostingReport
from app.quoting.service import _in_our_currency, _part_key

_CENT: Final = Decimal("0.01")
_ZERO: Final = Decimal(0)

_DATE_FORMATS: Final = (
    "%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d.%m.%Y", "%d %b %Y", "%d %B %Y",
    "%d-%b-%Y", "%b %d, %Y", "%B %d, %Y", "%d/%m/%y",
)


def _money(value: Decimal | None) -> str:
    return str((value or _ZERO).quantize(_CENT, rounding=ROUND_HALF_UP))


def _pct(part: Decimal, whole: Decimal) -> str | None:
    return str((part / whole * 100).quantize(_CENT)) if whole else None


def parse_day(text: str | None) -> date | None:
    """A date as suppliers write it: 27/11/2026, 2026-11-27, 27 Nov 2026."""
    raw = (text or "").strip()
    if not raw:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw[:20].strip(), fmt).date()
        except ValueError:
            continue
    found = re.search(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})", raw)
    if found:
        d, m, y = (int(x) for x in found.groups())
        y = y + 2000 if y < 100 else y
        try:
            return date(y, m, d)
        except ValueError:
            return None
    return None


def valid_until(quote_date: str | None, validity: str | None) -> date | None:
    """When a supplier's price runs out: their date plus "7 days", "30 days",
    "2 weeks", or a date written in the validity itself."""
    text = (validity or "").strip()
    if not text:
        return None
    stated = parse_day(text)
    if stated is not None:
        return stated
    start = parse_day(quote_date)
    found = re.search(r"(\d+)\s*(day|days|week|weeks|month|months)", text, re.I)
    if start is None or found is None:
        return None
    count, unit = int(found.group(1)), found.group(2).lower()
    if unit.startswith("week"):
        return start + timedelta(weeks=count)
    if unit.startswith("month"):
        return start + timedelta(days=30 * count)
    return start + timedelta(days=count)


def waterfall(report: CostingReport, built: dict[str, Any]) -> list[dict[str, str]]:
    """View 1: the sale before tax, less each part of the cost, to the margin."""
    steps = [{"label": "Sale before tax", "amount": built.get("sale") or _money(
        report.quoted_price.amount), "kind": "total"}]
    if built.get("supplier_goods") is not None:
        steps.append({"label": "Supplier's prices", "amount": f"-{built['supplier_goods']}",
                      "kind": "cost"})
        if Decimal(built.get("charges_in_cost") or 0) > _CENT:
            steps.append({"label": "Charges added to the costs",
                          "amount": f"-{built['charges_in_cost']}", "kind": "charge"})
    else:
        steps.append({"label": "Goods as costed", "amount": f"-{built.get('goods_costed')}",
                      "kind": "cost"})
    other = Decimal(built.get("landed_other") or 0)
    if other > _CENT:
        steps.append({"label": "Freight, duty and other landed costs",
                      "amount": f"-{_money(other)}", "kind": "landed"})
    steps.append({"label": "Margin", "amount": _money(report.gross_margin.amount),
                  "kind": "total"})
    return steps


def cost_mix(report: CostingReport, built: dict[str, Any], pack) -> list[dict[str, str]]:
    """View 3: the landed cost by what it is made of."""
    total = report.landed_total.amount
    parts: list[tuple[str, Decimal, str]] = []
    if built.get("supplier_goods") is not None:
        parts.append(("Supplier's prices", Decimal(built["supplier_goods"]), "cost"))
        added = Decimal(built.get("charges_in_cost") or 0)
        if added > _CENT:
            parts.append(("Charges added to the costs", added, "charge"))
    else:
        parts.append(("Goods as costed", Decimal(built.get("goods_costed") or 0), "cost"))
    for element in pack.landed.elements:
        if (element.label or "").startswith("Goods"):
            continue
        if element.amount_base and abs(element.amount_base) > _CENT:
            parts.append((element.label, element.amount_base, "landed"))
    return [
        {"label": label, "amount": _money(amount), "share": _pct(amount, total), "kind": kind}
        for label, amount, kind in parts
    ]


def headroom(report: CostingReport) -> dict[str, Any]:
    """View 4: how far the price can fall — to the walk-away, and to a loss."""
    sale = report.quoted_price.amount
    landed = report.landed_total.amount
    walk = report.walk_away_price.amount
    return {
        "sale": _money(sale),
        "landed": _money(landed),
        "walk_away_price": _money(walk),
        "walk_away_percent": str(report.walk_away_margin_percent),
        "to_loss_percent": _pct(sale - landed, sale) if sale > 0 else None,
        "to_walk_away_percent": _pct(sale - walk, sale) if sale > 0 else None,
        "ladder": [
            {
                "discount": str(step.discount_percent),
                "margin_percent": str(step.margin_percent) if step.margin_percent is not None
                else None,
                "status": step.status,
            }
            for step in report.negotiation
        ],
    }


def offers(request: QuoteRequest, lines: list[dict[str, Any]]) -> dict[str, Any] | None:
    """View 5: each line's chosen price against every other offer for the same
    part, in the quote's currency. None with fewer than two offers."""
    quotes = list(request.comparison.quotes) if request.comparison is not None else []
    if len(quotes) < 2:
        return None
    out = []
    saving = _ZERO
    for line in lines:
        key = _part_key(line.get("part") or "")
        if len(key) < 4 or line.get("supplier_each") is None:
            continue
        found: list[tuple[str, Decimal]] = []
        for quote in quotes:
            for row in quote.items:
                theirs = _part_key(row.part_number) or _part_key(row.description)
                if row.unit_price and (key == _part_key(row.part_number) or key in theirs):
                    price = _in_our_currency(request, quote, row.unit_price)
                    if price is not None:
                        found.append((quote.supplier_name, price))
                    break
        if len(found) < 2:
            continue
        chosen = Decimal(line["supplier_each"])
        low = min(found, key=lambda f: f[1])
        high = max(found, key=lambda f: f[1])
        if low[1] < chosen:
            saving += (chosen - low[1]) * Decimal(line["quantity"])
        out.append({
            "line": line["line"],
            "name": line["name"],
            "chosen": _money(chosen),
            "chosen_supplier": line.get("supplier"),
            "cheapest": _money(low[1]),
            "cheapest_supplier": low[0],
            "dearest": _money(high[1]),
            "dearest_supplier": high[0],
            "offers": len(found),
        })
    return {"suppliers": len(quotes), "lines": out, "saving": _money(saving)} if out else None


def risks(
    request: QuoteRequest, documents: list[dict[str, Any]], *, today: date | None = None
) -> list[dict[str, str]]:
    """View 6: the dates and terms an approver scans — each as a flag, "high"
    when it should hold the decision up."""
    today = today or datetime.now(UTC).date()
    out: list[dict[str, str]] = []
    used = {q.supplier_name: q for q in (request.comparison.quotes if request.comparison else [])}
    for doc in documents:
        quote = used.get(doc.get("supplier"))
        terms = doc.get("terms") or {}
        until = valid_until(
            terms.get("date") or (quote.quote_date if quote else None), terms.get("validity")
        )
        who = doc.get("supplier") or "Supplier"
        if until is not None:
            left = (until - today).days
            out.append({
                "label": (
                    f"{who}: price expired {until:%d %b}" if left < 0
                    else f"{who}: price valid {left} more day{'s' if left != 1 else ''}"
                ),
                "level": "high" if left <= 5 else "normal",
            })
        elif terms.get("validity"):
            out.append({"label": f"{who}: validity {terms['validity']}", "level": "normal"})
        if terms.get("delivery"):
            out.append({"label": f"Delivery {terms['delivery']}", "level": "normal"})
        out.append({
            "label": f"Payment {terms['payment']}" if terms.get("payment")
            else "Payment terms not stated",
            "level": "normal" if terms.get("payment") else "high",
        })
        if not terms.get("incoterms"):
            out.append({"label": "No incoterms stated", "level": "normal"})
    if request.cf_bcd:
        closing = request.cf_bcd.date() if isinstance(request.cf_bcd, datetime) else request.cf_bcd
        left = (closing - today).days
        out.append({
            "label": (
                f"Bid closed {closing:%d %b}" if left < 0
                else f"Bid closes in {left} day{'s' if left != 1 else ''}"
            ),
            "level": "high" if left <= 2 else "normal",
        })
    return out


def build(
    request: QuoteRequest,
    report: CostingReport,
    figures: dict[str, Any],
    pack,
) -> dict[str, Any]:
    built = figures.get("build_up") or {}
    return {
        "waterfall": waterfall(report, built),
        "cost_mix": cost_mix(report, built, pack),
        "headroom": headroom(report),
        "offers": offers(request, figures.get("lines") or []),
        "risks": risks(request, figures.get("documents") or []),
    }
