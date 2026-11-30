"""The second check: the cost sheet against the supplier quotes, before approval.

Two passes, in this order.

**Ours.** Every figure on the cost sheet is worked out again from what the
quote stores: each line's cost against the supplier's price, its selling
price against the margin it is meant to carry, its margin against the
walk-away, its quantity and unit against what the supplier quoted, the
supplier's own rows against their own total, and the quote's totals and tax.
Nothing here is trusted because it was saved; each is recomputed.

**The model's.** Claude Haiku is shown the supplier's own documents — the PDF
or picture they sent, their email — beside the cost sheet, and asked what the
supplier actually wrote: each line's price and quantity as printed, and
anything that changes the cost (freight excluded, a price basis, an expired
validity, a minimum order). It transcribes; we compare. A price it reads off
the document that differs from the one the quote was costed at is a mistake
found by two readers disagreeing, and is said as such. What it notices beyond
that is advice, never a mistake on its own say-so.

A **mistake** is a figure that is wrong or a loss; **to check** is something
an approver should know before deciding; a **note** is for the record. The
quote can still be sent with mistakes open — the person sending it says so,
and the report records that they did.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final

from app.core import llm
from app.core.config import Settings
from app.models.comparison import SupplierQuote
from app.models.quoting import DocumentKind, QuoteRequest, QuoteVerification
from app.models.user import User
from app.quoting import bidpack
from app.quoting import report as report_mod
from app.quoting.report import CostingReport
from app.quoting.service import (
    _in_our_currency,
    _supplier_rows_by_line,
    cost_checks,
    sell_at,
    sell_step,
    unit_warnings,
    units_differ,
    zoho_price,
)

logger = logging.getLogger("hamdaz.quoting.verification")

ERROR: Final = "error"
WARN: Final = "warn"
INFO: Final = "info"

OK: Final = "ok"
CHECK: Final = "check"
PROBLEM: Final = "problem"

#: A check's outcome on the report.
PASS: Final = "pass"
FAIL: Final = "fail"
SKIP: Final = "skip"

_CENT: Final = Decimal("0.01")
_ZERO: Final = Decimal(0)
#: How far a reading may differ before two readers are said to disagree:
#: half a percent, or a cent.
_READ_TOLERANCE: Final = Decimal("0.005")
#: Files shown to the model: enough for a quote priced from a few suppliers,
#: few enough to keep a check well under a cent.
_MAX_FILES: Final = 4
_MAX_FILE_BYTES: Final = 8 * 1024 * 1024
_SEEN_TYPES: Final = ("application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp")
_EMAIL_CHARS: Final = 4000


@dataclass(frozen=True, slots=True)
class Finding:
    severity: str
    title: str
    detail: str
    #: The quote's line number, when it is about one line.
    line: int | None = None
    #: system: our recalculation; ai: the model's reading, compared by us
    #: or offered as advice.
    source: str = "system"


@dataclass(frozen=True, slots=True)
class Check:
    key: str
    label: str
    status: str
    detail: str


def _money(value: Decimal | None) -> Decimal:
    return (value or _ZERO).quantize(_CENT, rounding=ROUND_HALF_UP)


def _n(value: Decimal | None, places: int = 2) -> str:
    return f"{(value or _ZERO):,.{places}f}"


def _qty(value: Decimal | None) -> str:
    value = value or _ZERO
    if value == value.to_integral():
        return f"{value:,.0f}"
    return f"{value:,.4f}".rstrip("0").rstrip(".")


def _pct(value: Decimal | None) -> str:
    if value is None:
        return "—"
    text = f"{value:,.2f}".rstrip("0").rstrip(".")
    return f"{text}%"


def _differs(a: Decimal, b: Decimal) -> bool:
    return abs(a - b) > max(_CENT, abs(b) * _READ_TOLERANCE)


def _ordered(request: QuoteRequest):
    return sorted(request.items, key=lambda i: i.position or 0)


# ── what the check reads ───────────────────────────────────────────────


def fingerprint(request: QuoteRequest) -> str:
    """A hash of every figure the check reads. A change to any of them — a
    rate, a cost, a margin, a charge, a supplier's row — is a new hash, and
    the check before it is out of date."""
    pack = bidpack.build(request)
    parts: dict[str, Any] = {
        "currency": request.currency,
        "supplier_currency": request.supplier_currency,
        "fx": str(request.fx_rate),
        "margin": str(request.target_markup_percent),
        "walk_away": str(request.walk_away_margin_percent),
        "tax": str(request.tax_percentage),
        "discount": str(request.discount),
        "shipping": str(request.shipping_charge),
        "adjustment": str(request.adjustment),
        "landed": str(pack.landed.total),
        "lines": [
            [
                i.name,
                str(i.quantity),
                i.unit,
                str(i.rate),
                str(i.cost_rate),
                str(i.discount),
                str(i.units_per_supplier_unit),
                str(i.source_supplier_quote_id),
            ]
            for i in _ordered(request)
        ],
        "suppliers": [
            [
                str(q.id),
                q.currency,
                str(q.fx_rate),
                str(q.quoted_total),
                [
                    [r.part_number, str(r.quantity), r.unit, str(r.unit_price), str(r.line_total)]
                    for r in sorted(q.items, key=lambda r: r.position or 0)
                ],
            ]
            for q in (request.comparison.quotes if request.comparison is not None else [])
        ],
    }
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _figures(request: QuoteRequest, report: CostingReport) -> dict[str, Any]:
    """The cost sheet as the check read it, for the report printed from it."""
    rows = _supplier_rows_by_line(request)
    margins = {line.position: line for line in report.lines}
    lines = []
    for position, item in enumerate(_ordered(request), 1):
        found = rows.get(id(item))
        row, quote = (found[1], found[2]) if found else (None, None)
        theirs = margins.get(position)
        lines.append({
            "line": position,
            "part": item.item_code or (row.part_number if row else None),
            "name": item.name,
            "quantity": str(item.quantity or _ZERO),
            "unit": item.unit,
            "supplier": quote.supplier_name if quote else None,
            "supplier_price": str(row.unit_price) if row else None,
            "supplier_quantity": str(row.quantity) if row else None,
            "supplier_unit": row.unit if row else None,
            "supplier_currency": (quote.currency or "").upper() if quote else None,
            "cost": str(item.cost_rate) if item.cost_rate is not None else None,
            "landed": str(theirs.landed.amount) if theirs and theirs.landed else None,
            "rate": str(item.rate or _ZERO),
            "total": str(_money(item.line_total)),
            "margin_percent": (
                str(theirs.margin_percent)
                if theirs and theirs.margin_percent is not None
                else None
            ),
            "status": OK,
        })
    return {
        "reference": report.reference,
        "title": report.title,
        "customer": report.customer.name,
        "currency": report.currency,
        "target_margin": (
            str(request.target_markup_percent)
            if request.target_markup_percent is not None
            else None
        ),
        "walk_away": str(report.walk_away_margin_percent),
        "fx_rate": str(request.fx_rate) if request.fx_rate else None,
        "supplier_currency": request.supplier_currency,
        "sub_total": str(report.sub_total.amount),
        "tax_label": report.tax_label,
        "tax": str(report.tax_total.amount),
        "total": str(report.total_incl_tax.amount),
        "landed": str(report.landed_total.amount),
        "margin": str(report.gross_margin.amount),
        "margin_percent": (
            str(report.gross_margin_percent) if report.gross_margin_percent is not None else None
        ),
        "suppliers": [s.name for s in report.suppliers if s.name] or (
            [report.supplier.name] if report.supplier.name else []
        ),
        "lines": lines,
    }


# ── our recalculation ──────────────────────────────────────────────────


def recalculate(request: QuoteRequest, report: CostingReport) -> tuple[list[Check], list[Finding]]:
    """Every figure worked out again. See the module docstring for the order."""
    cur = (request.currency or "AED").upper()
    findings: list[Finding] = []
    checks: list[Check] = []
    items = _ordered(request)
    report_lines = {line.position: line for line in report.lines}
    rows = _supplier_rows_by_line(request)
    pack = bidpack.build(request)
    landed_lines = {id(i): line for i, line in zip(items, pack.landed.lines, strict=False)}
    margin = request.target_markup_percent
    walk_away = report.walk_away_margin_percent

    # 1. Each line has a price and a quantity.
    before = len(findings)
    for n, item in enumerate(items, 1):
        if (item.rate or _ZERO) <= 0:
            findings.append(Finding(ERROR, "No selling price", f"Line {n} ({item.name}) is "
                                    f"priced at nothing.", n))
        if (item.quantity or _ZERO) <= 0:
            findings.append(Finding(ERROR, "No quantity", f"Line {n} ({item.name}) has a "
                                    f"quantity of nothing.", n))
    checks.append(_check("lines", "Every line has a price and a quantity", findings[before:],
                         f"{len(items)} line(s) read."))

    # 2. The cost is what the supplier quoted.
    before = len(findings)
    costed = 0
    for check in cost_checks(request):
        if check.offers:
            quoted = "; ".join(
                f"{who} quoted {theirs} {_n(unit)} = {cur} {_n(converted)}"
                for who, unit, theirs, converted in check.offers
            )
            findings.append(Finding(
                ERROR, "Cost differs from the supplier's price",
                f"Line {check.position} ({check.name}) is costed at {cur} {_n(check.cost)}, "
                f"but {quoted}.", check.position,
            ))
        else:
            findings.append(Finding(
                WARN, "Cost not on any supplier quote",
                f"Line {check.position} ({check.name}) is costed at {cur} {_n(check.cost)}, "
                f"and no attached supplier quote has the part. The cost was typed in.",
                check.position,
            ))
    for n, item in enumerate(items, 1):
        if item.cost_rate is not None and item.cost_rate > 0:
            costed += 1
        elif (item.rate or _ZERO) > 0:
            findings.append(Finding(
                WARN, "No cost on the line",
                f"Line {n} ({item.name}) has no supplier cost, so its margin is unknown "
                f"and the quote's margin is overstated.", n,
            ))
    checks.append(_check("cost", "Each cost matches the supplier's price", findings[before:],
                         f"{costed} costed line(s) compared with the supplier quotes."))

    # 3. The selling price carries the margin it is meant to.
    before = len(findings)
    if margin is not None and margin < Decimal(100):
        step = sell_step(cur)
        for n, item in enumerate(items, 1):
            line = landed_lines.get(id(item))
            if item.cost_rate is None or item.cost_rate <= 0 or (item.rate or _ZERO) <= 0:
                continue
            each = line.each if line is not None and line.each is not None else item.cost_rate
            zoho = zoho_price(request, item, each, margin)
            expected = (
                zoho.rate if zoho is not None
                else sell_at(each, margin).quantize(step, rounding=ROUND_HALF_UP)
            )
            rate = item.rate
            # One rounding step either way is the rounding, not a decision.
            if abs(rate - expected) <= step:
                continue
            actual = (rate - each) / rate * Decimal(100)
            below = rate < expected
            findings.append(Finding(
                WARN if below else INFO,
                "Priced below the target margin" if below else "Priced above the target margin",
                f"Line {n} ({item.name}) sells at {cur} {_n(rate)}; at the {_pct(margin)} "
                f"target on a landed cost of {_n(each)} it would be {_n(expected)}. "
                f"It makes {_pct(actual.quantize(_CENT))}.", n,
            ))
        detail = f"Selling price = landed cost ÷ (1 − {_pct(margin)}), line by line."
    else:
        detail = "No target margin is set on the quote, so there is nothing to price against."
    checks.append(_check("price", "Selling prices carry the target margin", findings[before:],
                         detail, skipped=margin is None))

    # 4. No line, and not the quote, below the walk-away. A quote priced at a
    # target under the walk-away has every line under it: that is one fact
    # about the quote, said once, and a policy rather than a mistake. A line
    # is called out on its own only when it is thinner than the quote it is
    # in — priced by hand below the rest — or sold at a loss.
    before = len(findings)
    total_margin = report.gross_margin_percent
    floor = margin if margin is not None else walk_away
    for n, item in enumerate(items, 1):
        line = report_lines.get(n)
        if line is None or line.margin_percent is None:
            continue
        if line.margin_percent < 0:
            findings.append(Finding(
                ERROR, "Sold at a loss",
                f"Line {n} ({item.name}) sells below its landed cost: a margin of "
                f"{_pct(line.margin_percent)}.", n,
            ))
        elif line.margin_percent < walk_away and line.margin_percent < floor - Decimal("0.5"):
            findings.append(Finding(
                WARN, "Thinner than the rest of the quote",
                f"Line {n} ({item.name}) makes {_pct(line.margin_percent)}, under the "
                f"{_pct(walk_away)} walk-away and below the quote's "
                f"{_pct(margin) if margin is not None else 'walk-away'}"
                f"{' target' if margin is not None else ''}.", n,
            ))
    if total_margin is not None and report.landed_total.amount > 0:
        if total_margin < 0:
            findings.append(Finding(
                ERROR, "The quote loses money",
                f"The total before tax ({cur} {_n(report.quoted_price.amount)}) is below the "
                f"landed cost ({cur} {_n(report.landed_total.amount)}).",
            ))
        elif total_margin < walk_away:
            findings.append(Finding(
                INFO, "Below the walk-away margin",
                f"The quote makes {_pct(total_margin)} overall, under the {_pct(walk_away)} "
                f"walk-away, so it needs management approval.",
            ))
    checks.append(_check(
        "margin", "No loss, and no line thinner than the rest", findings[before:],
        f"Quote margin {_pct(total_margin)} against a {_pct(walk_away)} walk-away"
        + (
            " — a loss."
            if total_margin is not None and total_margin < 0
            else " — below it, so it needs management approval."
            if total_margin is not None and total_margin < walk_away
            else "."
        ),
    ))

    # 5. Quantities and units as the supplier quoted them.
    before = len(findings)
    for text in unit_warnings(request):
        n = _line_of(text)
        findings.append(Finding(WARN, "Unit or minimum order", text, n))
    warned = {f.line for f in findings[before:]}
    for n, item in enumerate(items, 1):
        found = rows.get(id(item))
        if found is None or n in warned:
            continue
        _, row, quote, _ = found
        factor = item.units_per_supplier_unit
        if factor is not None and factor > 0:
            continue  # converted: ``unit_warnings`` already read it
        if units_differ(item.unit, row.unit):
            continue
        ours, theirs = item.quantity or _ZERO, row.quantity or _ZERO
        if theirs > 0 and ours > theirs:
            findings.append(Finding(
                WARN, "More than the supplier quoted",
                f"Line {n} ({item.name}) sells {_qty(ours)}, but {quote.supplier_name} "
                f"quoted {_qty(theirs)}. Confirm their price holds for {_qty(ours)}.", n,
            ))
        elif theirs > 0 and ours < theirs:
            findings.append(Finding(
                INFO, "Fewer than the supplier quoted",
                f"Line {n} ({item.name}) sells {_qty(ours)}, and {quote.supplier_name} "
                f"quoted {_qty(theirs)}. Their price may be for the larger quantity.", n,
            ))
    checks.append(_check("quantity", "Quantities and units match the supplier's",
                         findings[before:], "Our quantities against each supplier row."))

    # 6. The supplier's own rows add up to their own total.
    before = len(findings)
    used = _used_quotes(request)
    for quote in used:
        findings.extend(_supplier_arithmetic(quote))
    checks.append(_check(
        "supplier", "Each supplier quote adds up", findings[before:],
        f"{len(used)} supplier quote(s): rows × prices against their totals."
        if used else "No supplier quote is behind the lines.",
        skipped=not used,
    ))

    # 7. The exchange rate is there when two currencies are.
    before = len(findings)
    foreign = {
        (q.currency or "").upper() for q in used if (q.currency or "").upper() not in ("", cur)
    }
    no_rate = not (request.fx_rate and request.fx_rate > 0)
    if foreign and no_rate and any(_in_our_currency(request, q, Decimal(1)) is None for q in used):
        findings.append(Finding(
            ERROR, "No exchange rate",
            f"The supplier prices in {', '.join(sorted(foreign))} and the quote is in "
            f"{cur}, but no rate converts between them.",
        ))
    checks.append(_check(
        "fx", "The exchange rate is set", findings[before:],
        f"1 {cur} = {request.fx_rate} {request.supplier_currency}." if request.fx_rate
        and request.supplier_currency and request.supplier_currency.upper() != cur
        else f"Everything is in {cur}." if not foreign
        else "Each supplier quote carries its own rate.",
    ))

    # 8. The totals and the tax, worked out again.
    before = len(findings)
    sub = sum((_money(i.line_total) for i in items), _ZERO)
    excl = sub - (request.discount or _ZERO) + (request.shipping_charge or _ZERO) + (
        request.adjustment or _ZERO
    )
    pct = request.tax_percentage or _ZERO
    tax = _money(excl * pct / Decimal(100)) if pct > 0 else _ZERO
    total = excl + tax
    if _differs(total, _money(request.total)) or abs(total - _money(request.total)) > _CENT:
        findings.append(Finding(
            WARN, "Totals differ by the rounding",
            f"Adding the lines rounded to the cent gives {cur} {_n(total)}; the quote shows "
            f"{cur} {_n(request.total)}. Zoho rounds each line, so its estimate will show "
            f"{cur} {_n(total)}.",
        ))
    checks.append(_check(
        "totals", "Totals and tax add up", findings[before:],
        f"Lines {_n(sub)} → before tax {_n(excl)} → {report.tax_label} {_n(tax)} → "
        f"total {cur} {_n(total)}.",
    ))

    # 9. Estimates in the landed cost, for the record.
    estimates = [row.label for row in report.cost_rows if row.is_estimate]
    if estimates:
        findings.append(Finding(
            INFO, "Estimated costs",
            f"{', '.join(estimates)} {'is an estimate' if len(estimates) == 1 else 'are estimates'}"
            f" — confirm before the PO.",
        ))
    return checks, findings


def _check(
    key: str, label: str, found: list[Finding], detail: str, *, skipped: bool = False
) -> Check:
    if skipped and not found:
        return Check(key, label, SKIP, detail)
    if any(f.severity == ERROR for f in found):
        status = FAIL
    elif any(f.severity == WARN for f in found):
        status = WARN
    else:
        status = PASS
    return Check(key, label, status, detail)


def _line_of(text: str) -> int | None:
    if text.startswith("Line "):
        head = text[5:].split(":", 1)[0]
        if head.isdigit():
            return int(head)
    return None


def _used_quotes(request: QuoteRequest) -> list[SupplierQuote]:
    """The supplier quotes the lines are priced from, the chosen one first."""
    if request.comparison is None:
        return []
    ids = {i.source_supplier_quote_id for i in request.items if i.source_supplier_quote_id}
    if request.selected_supplier_quote_id:
        ids.add(request.selected_supplier_quote_id)
    quotes = [q for q in request.comparison.quotes if q.id in ids]
    quotes.sort(key=lambda q: q.id != request.selected_supplier_quote_id)
    return quotes


def _supplier_arithmetic(quote: SupplierQuote) -> list[Finding]:
    """Their rows against their own totals. A row or a total that does not add
    up usually means the reading of their document went wrong somewhere."""
    out: list[Finding] = []
    cur = (quote.currency or "").upper()
    rows = sorted(quote.items, key=lambda r: r.position or 0)
    worked = [_money((r.quantity or _ZERO) * (r.unit_price or _ZERO)) for r in rows]
    pairs = list(zip(rows, worked, strict=True))
    stated = [r.line_total if r.line_total is not None else w for r, w in pairs]
    goods, goods_stated = sum(worked, _ZERO), sum(stated, _ZERO)

    # Every row's total the same share above quantity × price: their rows
    # carry the tax (6 × 150 = 900, row 945: 5%). One fact, not six misreads.
    ratios = [
        r.line_total / w for r, w in pairs if r.line_total is not None and w > 0
    ]
    uplift = ratios[0] if ratios else None
    constant = (
        uplift is not None
        and abs(uplift - 1) > _READ_TOLERANCE
        and all(abs(x - uplift) <= Decimal("0.002") for x in ratios)
    )
    if constant and len(ratios) > 1:
        share = ((uplift - 1) * 100).quantize(_CENT)
        out.append(Finding(
            INFO, "Supplier's row totals include a charge",
            f"{quote.supplier_name}'s row totals are {_pct(share)} above quantity × price on "
            f"every row — their tax, most likely. The cost was taken from the unit price.",
        ))
    else:
        for n, (row, w) in enumerate(zip(rows, worked, strict=True), 1):
            if row.line_total is not None and _differs(w, row.line_total):
                out.append(Finding(
                    WARN, "Supplier row doesn't add up",
                    f"{quote.supplier_name}, row {n}: {_qty(row.quantity)} × {cur} "
                    f"{_n(row.unit_price)} is {_n(w)}, but the row says "
                    f"{_n(row.line_total)}. The supplier's quote may have been misread.",
                ))
    if quote.quoted_total is not None and quote.quoted_total > 0 and rows:
        less, more, tax = quote.discount or _ZERO, quote.freight or _ZERO, quote.tax or _ZERO
        expected = goods - less + more
        candidates = {
            _money(expected),
            _money(expected + tax),
            _money(goods_stated - less + more),
            _money(goods_stated - less + more + tax),
        }
        if all(_differs(c, quote.quoted_total) for c in candidates):
            out.append(Finding(
                WARN, "Supplier total doesn't add up",
                f"{quote.supplier_name}'s rows come to {cur} {_n(expected)}"
                f"{f' ({_n(expected + quote.tax)} with their tax)' if quote.tax else ''}, "
                f"but their quote totals {cur} {_n(quote.quoted_total)}. A row may be missing "
                f"or misread.",
            ))
    return out


# ── the model's reading ────────────────────────────────────────────────

_SYSTEM: Final = (
    "You are the second checker on a sales quote before it goes to management for "
    "approval. A procurement system has priced the quote from supplier quotations and "
    "already recalculated every sum. Your job is to read the supplier's own documents "
    "and compare them with the cost sheet. Copy figures exactly as printed; never "
    "calculate a total or a margin. Write in plain, short sentences a salesperson "
    "understands. Reply with one JSON object and nothing else — no prose, no code fence."
)

_INSTRUCTIONS: Final = """
Read the supplier documents attached (and the supplier emails below, if any), then the
cost sheet.

1. For every line of the cost sheet, find that item on the supplier's own document and copy
   the unit price, quantity and currency exactly as printed there. If the item is not on any
   attached document, set found_on_document to false and leave the numbers 0. Say whether
   the part number or description on the document matches the line.

2. List insights: things on the supplier's documents that make our cost, price or margin
   wrong or risky. For example:
   - a price on the document that differs from the cost sheet's supplier price
   - charges the supplier excludes or adds (freight, installation, licences, packing, bank
     charges) that are not in our landed cost
   - the supplier's price basis (EXW, FOB, ex-stock) against how we deliver
   - a validity that has run out, or runs out soon, as of today's date
   - minimum order quantities, lead times, payment terms that change the cost
   - an item on the cost sheet the supplier did not quote, or a different model or part
   Leave out anything already listed under OUR CHECKS FOUND. Leave out sums: they are
   checked. If everything matches, return no insights and say so in the summary.
   Not worth saying: that the supplier's quote is addressed to Hamdaz (we are the buyer,
   it always is); exchange-rate risk between AED and USD (the dirham is pegged to the
   dollar); that the customer differs from the supplier's addressee.

Use exactly these keys:
{
 "summary": "one or two sentences: does the cost sheet match what the supplier wrote?",
 "lines": [{"line": 1, "found_on_document": true, "unit_price": 0, "quantity": 0,
            "currency": "", "description_matches": true, "note": ""}],
 "insights": [{"severity": "warn or info", "line": 0, "title": "under 8 words",
               "detail": "one or two sentences"}]
}
Use line 0 for an insight about the whole quote. Use severity "warn" for something an
approver must know before deciding, "info" for the record."""


def _cost_sheet(request: QuoteRequest, figures: dict[str, Any], findings: list[Finding]) -> str:
    cur = figures["currency"]
    out = [
        f"TODAY: {date.today().isoformat()}",
        f"QUOTE {figures['reference']}: {figures['title']} for {figures['customer']}. "
        f"Priced in {cur}.",
    ]
    if figures.get("target_margin"):
        out.append(
            f"Target margin {figures['target_margin']}% of the selling price "
            f"(selling price = landed cost ÷ (1 − margin)). Walk-away {figures['walk_away']}%."
        )
    if figures.get("fx_rate") and figures.get("supplier_currency"):
        out.append(f"Exchange rate: 1 {cur} = {figures['fx_rate']} {figures['supplier_currency']}.")
    out.append("")
    out.append("COST SHEET (line: our item | supplier row we costed from | our figures):")
    for line in figures["lines"]:
        supplier = (
            f"{line['supplier']}: {line['supplier_quantity']} {line['supplier_unit'] or ''} @ "
            f"{line['supplier_currency']} {line['supplier_price']}"
            if line["supplier"]
            else "no supplier row"
        )
        out.append(
            f"{line['line']}. {line['part'] or ''} {line['name']} | qty {line['quantity']} "
            f"{line['unit'] or ''} | {supplier} | our cost {line['cost'] or '—'} {cur} each, "
            f"landed {line['landed'] or '—'} {cur} (line), sell {line['rate']} {cur} each, "
            f"line total {line['total']}, margin {line['margin_percent'] or '—'}%"
        )
    out.append(
        f"TOTALS: before tax {figures['sub_total']}, {figures['tax_label']} {figures['tax']}, "
        f"total {figures['total']} {cur}; landed cost {figures['landed']}; margin "
        f"{figures['margin']} ({figures['margin_percent'] or '—'}%)."
    )
    pack = bidpack.build(request)
    if pack.landed.elements:
        out.append("LANDED COST ROWS: " + "; ".join(
            f"{el.label} {_n(el.amount_base)}" for el in pack.landed.elements
        ))
    out.append("")
    out.append("SUPPLIER QUOTES (as our system read them):")
    for quote in _used_quotes(request):
        terms = {
            "number": quote.quote_number, "date": quote.quote_date, "validity": quote.validity,
            "delivery": quote.delivery_time, "payment": quote.payment_terms,
            "incoterms": quote.incoterms, "warranty": quote.warranty, "notes": quote.notes,
            "quoted total": quote.quoted_total, "discount": quote.discount,
            "freight": quote.freight, "tax": quote.tax,
        }
        out.append(f"- {quote.supplier_name} ({quote.currency}): " + "; ".join(
            f"{k} {v}" for k, v in terms.items() if v not in (None, "")
        ))
        if quote.charges:
            out.append(f"  charges: {json.dumps(quote.charges, default=str)[:800]}")
        for n, row in enumerate(sorted(quote.items, key=lambda r: r.position or 0), 1):
            out.append(
                f"  row {n}: {row.part_number or ''} {row.description[:160]} | {row.quantity} "
                f"{row.unit or ''} @ {row.unit_price}"
                + (f" = {row.line_total}" if row.line_total is not None else "")
            )
    emails = [
        d for d in request.documents if str(d.kind) == DocumentKind.SUPPLIER_EMAIL
    ]
    if emails:
        out.append("")
        out.append("SUPPLIER EMAILS:")
        for document in emails[:3]:
            email = (document.extracted or {}).get("email") or {}
            body = str(email.get("body") or "")[:_EMAIL_CHARS]
            out.append(f"- {email.get('subject') or document.file_name}: {body}")
    out.append("")
    out.append("OUR CHECKS FOUND:")
    if findings:
        out.extend(f"- {f.title}: {f.detail}" for f in findings)
    else:
        out.append("- nothing")
    return "\n".join(out)


async def _files(request: QuoteRequest, drive: Any) -> list[tuple[str, str, bytes]]:
    """The supplier's own documents the model can see: PDFs and pictures.

    Kept on the supplier quote when it was read from an upload long ago;
    otherwise the quote document it was read from, read back from the task's
    folder. A file that cannot be had is left out — the rows we read from it
    still go to the model as text.
    """
    out: list[tuple[str, str, bytes]] = []
    total = 0
    documents = {
        d.supplier_quote_id: d
        for d in request.documents
        if d.supplier_quote_id is not None and d.drive_item_id
    }
    for quote in _used_quotes(request):
        if len(out) >= _MAX_FILES:
            break
        name = quote.file_name or f"{quote.supplier_name} quote"
        media = (quote.file_type or "").lower()
        data = quote.file_bytes
        document = documents.get(quote.id)
        if not data and document is not None and drive is not None:
            media = (document.content_type or "").lower()
            name = document.file_name or name
            if media in _SEEN_TYPES and (document.size or 0) <= _MAX_FILE_BYTES:
                try:
                    if getattr(drive, "enabled", False):
                        data = await drive.download(document.drive_item_id)
                except Exception:  # noqa: BLE001 - the rows still go as text
                    logger.info("supplier file %s could not be read back", document.id)
        if not data or media not in _SEEN_TYPES:
            continue
        if total + len(data) > _MAX_FILE_BYTES:
            continue
        total += len(data)
        out.append((name, media, data))
    return out


def _number(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value).replace(",", "").strip())
    except Exception:  # noqa: BLE001 - an unreadable figure is no figure
        return None
    return number if number.is_finite() and number > 0 else None


def compare_reading(
    request: QuoteRequest, payload: dict[str, Any], figures: dict[str, Any]
) -> list[Finding]:
    """What the model read, measured by us against what the quote was costed
    from, and its advice, capped at "to check"."""
    out: list[Finding] = []
    by_line = {line["line"]: line for line in figures["lines"]}
    for raw in payload.get("lines") or []:
        if not isinstance(raw, dict):
            continue
        try:
            n = int(raw.get("line") or 0)
        except (TypeError, ValueError):
            continue
        ours = by_line.get(n)
        if ours is None or not raw.get("found_on_document"):
            continue
        name = ours["name"]
        seen_price = _number(raw.get("unit_price"))
        held = _number(ours.get("supplier_price"))
        seen_cur = str(raw.get("currency") or "").strip().upper()
        same_cur = not seen_cur or seen_cur == (ours.get("supplier_currency") or "")
        if seen_price is not None and held is not None and same_cur and _differs(seen_price, held):
            out.append(Finding(
                ERROR, "Supplier's document shows another price",
                f"Line {n} ({name}): the supplier's document shows {seen_cur or ''} "
                f"{_n(seen_price)} each, but the quote was costed from {_n(held)}. Open the "
                f"supplier quote and correct whichever is wrong.".replace("  ", " "),
                n, "ai",
            ))
        seen_qty = _number(raw.get("quantity"))
        held_qty = _number(ours.get("supplier_quantity"))
        if seen_qty is not None and held_qty is not None and _differs(seen_qty, held_qty):
            out.append(Finding(
                WARN, "Supplier's document shows another quantity",
                f"Line {n} ({name}): the supplier's document shows a quantity of "
                f"{_qty(seen_qty)}; the quote read {_qty(held_qty)}.", n, "ai",
            ))
        if raw.get("description_matches") is False:
            note = str(raw.get("note") or "").strip()[:300]
            out.append(Finding(
                WARN, "Item may not be what was quoted",
                f"Line {n} ({name}): the part or description on the supplier's document "
                f"does not match.{(' ' + note) if note else ''}", n, "ai",
            ))
    for raw in (payload.get("insights") or [])[:12]:
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or "").strip()[:120]
        detail = str(raw.get("detail") or "").strip()[:600]
        if not title and not detail:
            continue
        try:
            n = int(raw.get("line") or 0) or None
        except (TypeError, ValueError):
            n = None
        if n is not None and n not in by_line:
            n = None
        severity = WARN if str(raw.get("severity") or "").lower() == WARN else INFO
        out.append(Finding(severity, title or "From the supplier's documents", detail, n, "ai"))
    return out


async def review(
    request: QuoteRequest,
    figures: dict[str, Any],
    findings: list[Finding],
    model: llm.TextModel | None,
    settings: Settings,
    drive: Any = None,
) -> tuple[list[Finding], str | None, str | None, str | None]:
    """The model's reading: (findings, its summary, who answered, why not)."""
    if not settings.quote_check_ai:
        return [], None, None, "The AI review is switched off (QUOTE_CHECK_AI)."
    if model is None or not getattr(model, "can_see", False):
        return [], None, None, "No Claude key is configured, so only our own recalculation ran."
    files = await _files(request, drive)
    text = _cost_sheet(request, figures, findings)
    if not files:
        text = (
            "No supplier document file is attached (the quotes were typed or read from a "
            "spreadsheet). Compare the supplier rows and emails below with the cost sheet "
            "instead, and set found_on_document to false.\n\n" + text
        )
    answer = await model.look(
        system=_SYSTEM,
        text=f"{_INSTRUCTIONS}\n\n{text}",
        files=files,
        claude_model=settings.quote_check_model,
        max_tokens=8000,
        label=f"Verification · {figures['reference']}",
        timeout_seconds=settings.quote_check_timeout_seconds,
    )
    if answer is None:
        return [], None, None, "The AI review did not answer this time; our own checks stand."
    summary = str(answer.payload.get("summary") or "").strip()[:800] or None
    return compare_reading(request, answer.payload, figures), summary, answer.who, None


# ── the whole check ────────────────────────────────────────────────────


def verdict_of(findings: list[Finding]) -> str:
    if any(f.severity == ERROR for f in findings):
        return PROBLEM
    if any(f.severity == WARN for f in findings):
        return CHECK
    return OK


def summary_of(findings: list[Finding]) -> str:
    errors = sum(1 for f in findings if f.severity == ERROR)
    warns = sum(1 for f in findings if f.severity == WARN)
    if errors:
        head = f"{errors} mistake{'s' if errors > 1 else ''} found"
        return head + (f", and {warns} thing{'s' if warns > 1 else ''} to check." if warns else ".")
    if warns:
        return f"No mistakes. {warns} thing{'s' if warns > 1 else ''} to check before approving."
    return "No problems found: the cost sheet matches the supplier quotes and the sums add up."


def _mark_lines(figures: dict[str, Any], findings: list[Finding]) -> None:
    worst: dict[int, str] = {}
    rank = {ERROR: 2, WARN: 1, INFO: 0}
    for f in findings:
        if f.line is not None and rank[f.severity] >= rank.get(worst.get(f.line, INFO), 0):
            worst[f.line] = f.severity
    for line in figures["lines"]:
        severity = worst.get(line["line"])
        line["status"] = PROBLEM if severity == ERROR else CHECK if severity == WARN else OK


async def run(
    request: QuoteRequest,
    report: CostingReport,
    *,
    user: User | None,
    model: llm.TextModel | None,
    settings: Settings,
    drive: Any = None,
) -> tuple[QuoteVerification, list[llm.ModelCall]]:
    """Check the quote as it stands. The row is returned unsaved; the caller
    adds it, with the model calls it made, to the session."""
    checks, findings = recalculate(request, report)
    figures = _figures(request, report)
    with llm.capture() as calls:
        try:
            more, ai_summary, who, note = await review(
                request, figures, findings, model, settings, drive
            )
        except Exception:  # noqa: BLE001 - our own checks still stand
            logger.exception("AI review of quote %s failed", request.id)
            more, ai_summary, who = [], None, None
            note = "The AI review failed; our own checks stand."
    if who is not None:
        checks.append(_check(
            "reading", "The supplier's documents say what the quote was costed from",
            [f for f in more if f.source == "ai" and f.title.startswith("Supplier's document")],
            "Read by Claude Haiku from the supplier's own documents, and compared by our code.",
        ))
    findings = findings + more
    _mark_lines(figures, findings)
    cost = sum((c.cost_usd for c in calls), Decimal(0))
    row = QuoteVerification(
        request_id=request.id,
        revision=request.revision or 1,
        fingerprint=fingerprint(request),
        verdict=verdict_of(findings),
        summary=summary_of(findings),
        checks=[asdict(c) for c in checks],
        findings=[asdict(f) for f in findings],
        figures=figures,
        ai_summary=ai_summary,
        ai_model=who,
        ai_note=note,
        cost_usd=cost.quantize(Decimal("0.000001")),
        checked_by_id=user.id if user else None,
        checked_by=user,
    )
    # Set here rather than left to the database, so the response can read it
    # without a refresh.
    row.created_at = datetime.now(UTC)
    return row, list(calls)


def errors(row: QuoteVerification) -> list[dict[str, Any]]:
    return [f for f in row.findings if f.get("severity") == ERROR]


def is_current(row: QuoteVerification | None, request: QuoteRequest) -> bool:
    return row is not None and row.fingerprint == fingerprint(request)


def report_for(request: QuoteRequest, **kw: Any) -> CostingReport:
    """The costing report the check reads: the same object the approvers get."""
    return report_mod.build(request, **kw)
