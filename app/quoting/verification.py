"""The second check: the cost sheet against the supplier quotes, before approval.

**Ours.** Every figure on the cost sheet is worked out again from what the
quote stores. First the **cost build-up**: each line's cost explained as the
supplier's price as printed, before tax, plus the charge the lines share,
plus any of the supplier's other items the line covers — so a cost that is
the price plus AED 62.50 delivery a unit is explained, not called a mistake.
Then the selling price against the margin it is meant to carry, the margins
against the walk-away, quantities and units, the supplier's own rows against
their total, the exchange rate, and the quote's totals and tax.

**The model's.** Claude Haiku reads the supplier's own documents — the PDF or
picture they sent, their email — and transcribes them whole: every row's
printed price, every charge, the terms. Our code compares that reading with
ours row by row, and prices the build-up from the printed figures. Beyond
that the model is asked to check the whole quote against the documents and
say what it notices; that is advice, never a mistake on its own say-so.

A **mistake** is a figure that is wrong or a loss; **to check** is something
an approver should know before deciding; a **note** is for the record. The
quote can still be sent with mistakes open — the person sending it says so,
and the report records that they did.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from itertools import combinations
from typing import Any, Final

from app.core import llm
from app.core.config import Settings
from app.models.comparison import SupplierQuote, SupplierQuoteItem
from app.models.quoting import DocumentKind, QuoteRequest, QuoteVerification
from app.models.user import User
from app.quoting import bidpack, insights
from app.quoting import report as report_mod
from app.quoting.report import CostingReport
from app.quoting.service import (
    _in_our_currency,
    _part_key,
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
#: A margin gap: nothing is miscalculated, but the margin the approver sees is
#: not the margin on what the supplier charges, and the cost sheet does not
#: say why — a charge with no source, a line costed for items its description
#: does not name. The sender explains it before the quote goes.
GAP: Final = "gap"
WARN: Final = "warn"
INFO: Final = "info"

OK: Final = "ok"
CHECK: Final = "check"
PROBLEM: Final = "problem"
#: The verdict when there are margin gaps and no mistakes.
MARGIN_GAP: Final = "gap"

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

#: A cost explained to within this is explained: a cent, and rounding.
_EXPLAINED: Final = Decimal("0.02")
#: The most of the supplier's other rows one line may be found to cover.
_BUNDLE_MAX: Final = 4
_BUNDLE_POOL: Final = 16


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


def _number(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value).replace(",", "").strip())
    except Exception:  # noqa: BLE001 - an unreadable figure is no figure
        return None
    return number if number.is_finite() and number > 0 else None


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


# ── the supplier's prices, read twice ──────────────────────────────────


@dataclass(slots=True)
class Supply:
    """One of the supplier's rows, priced as the build-up reads it."""

    quote: SupplierQuote
    row: SupplierQuoteItem
    #: Their price for one, as our reading stored it.
    read: Decimal
    #: Their price for one, before tax, as printed on their document.
    printed: Decimal
    #: document: as the second reader saw it; less tax: our reading with the
    #: tax taken out; as read: our reading, nothing to correct it by.
    basis: str


def _common(values: list[Decimal], tolerance: Decimal) -> tuple[Decimal | None, int]:
    """The value most of ``values`` sit on, and how many — None under two."""
    best, count = None, 0
    for value in values:
        near = [w for w in values if abs(w - value) <= tolerance]
        if len(near) > count:
            best, count = sum(near, _ZERO) / len(near), len(near)
    return (best, count) if count >= 2 else (None, count)


def _tax_rates(request: QuoteRequest) -> set[Decimal]:
    rates = {Decimal("0.05")}
    if request.tax_percentage and request.tax_percentage > 0:
        rates.add(request.tax_percentage / Decimal(100))
    return rates


def _tax_in_rows(request: QuoteRequest, quote: SupplierQuote) -> Decimal | None:
    """The tax our reading left in the supplier's rows, as a fraction.

    Their rows add up to their own total plus exactly the tax when the reader
    took the amounts with tax as the prices: their total says what the goods
    are, the rows say what was read (QT-001948: 36,617.07 against 34,873.41)."""
    if not quote.quoted_total or quote.quoted_total <= 0 or not quote.items:
        return None
    rows = sum(
        (
            r.line_total if r.line_total is not None
            else (r.quantity or _ZERO) * (r.unit_price or _ZERO)
            for r in quote.items
        ),
        _ZERO,
    )
    for rate in sorted(_tax_rates(request)):
        expected = quote.quoted_total * (1 + rate)
        if abs(rows - expected) <= max(Decimal(1), rows * Decimal("0.0005")):
            return rate
    return None


def _doc_for(reading: dict[str, Any] | None, quote: SupplierQuote, count: int) -> dict | None:
    """The second reader's transcription of this supplier's document."""
    docs = [d for d in (reading or {}).get("documents") or [] if isinstance(d, dict)]
    if not docs:
        return None
    if len(docs) == 1 and count == 1:
        return docs[0]
    ours = _part_key(quote.supplier_name)[:10]
    for doc in docs:
        theirs = _part_key(str(doc.get("supplier") or ""))
        if ours and theirs and (ours in theirs or theirs[:10] in _part_key(quote.supplier_name)):
            return doc
    return None


def _match(doc: dict, rows: list[SupplierQuoteItem]) -> tuple[dict[Any, dict], list[dict]]:
    """Each of our rows with the second reader's row for it — by part number,
    then by description, then by order when there are as many of each — and
    the document's rows nobody matched."""
    theirs = [r for r in doc.get("rows") or [] if isinstance(r, dict)]
    out: dict[Any, dict] = {}
    left = list(theirs)
    for row in rows:
        key = _part_key(row.part_number)
        pick = None
        if len(key) >= 4:
            pick = next(
                (
                    d for d in left
                    if key == _part_key(str(d.get("part_number") or ""))
                    or key in _part_key(str(d.get("description") or ""))
                ),
                None,
            )
        if pick is None:
            words = _part_key((row.description or "")[:40])[:20]
            pick = next(
                (
                    d for d in left
                    if words and words == _part_key(str(d.get("description") or ""))[:20]
                ),
                None,
            )
        if pick is not None:
            out[row.id] = pick
            left.remove(pick)
    if not out and len(theirs) == len(rows):
        out = {row.id: d for row, d in zip(rows, theirs, strict=True)}
        left = []
    return out, left


def resolve(
    request: QuoteRequest, reading: dict[str, Any] | None
) -> tuple[dict[Any, Supply], list[Finding], list[dict[str, Any]]]:
    """Every supplier row the lines are priced from, at its printed price.

    Two readings of the supplier's document: ours, taken when it was
    uploaded, and the second reader's now. Where they agree, that is the
    price. Where ours is the printed price plus the tax on every row, ours
    took the amounts with tax: the printed price is used and the reading is
    called out. Where they disagree otherwise, ours stands and both are shown.
    Without a second reading, rows that add up to their total plus the tax
    are corrected by the tax alone.
    """
    used = _used_quotes(request)
    supply: dict[Any, Supply] = {}
    findings: list[Finding] = []
    documents: list[dict[str, Any]] = []
    for quote in used:
        rows = sorted(quote.items, key=lambda r: r.position or 0)
        cur = (quote.currency or "").upper()
        doc = _doc_for(reading, quote, len(used))
        seen: dict[Any, dict] = {}
        missing: list[dict] = []
        doc_tax: Decimal | None = None
        if doc is not None:
            seen, missing = _match(doc, rows)
            sub, tax = _number(doc.get("subtotal")), _number(doc.get("tax"))
            doc_tax = (
                tax / sub if sub and tax
                else (request.tax_percentage or Decimal(5)) / Decimal(100)
            )
        with_tax = bool(doc is not None and doc.get("unit_prices_include_tax"))

        def printed_of(d: dict | None, doc_tax=doc_tax, with_tax=with_tax) -> Decimal | None:
            price = _number((d or {}).get("unit_price"))
            if price is not None and with_tax and doc_tax:
                price = (price / (1 + doc_tax)).quantize(_CENT, rounding=ROUND_HALF_UP)
            return price

        ratios = [
            r.unit_price / p
            for r in rows
            if r.unit_price and (p := printed_of(seen.get(r.id))) is not None
        ]
        ratio, _ = _common(ratios, Decimal("0.002"))
        if ratio is None and len(ratios) == 1:
            ratio = ratios[0]
        reading_tax = next(
            (
                t for t in sorted(_tax_rates(request))
                if ratio is not None and abs(ratio - (1 + t)) <= Decimal("0.002")
            ),
            None,
        )
        stated_tax = _tax_in_rows(request, quote)

        table: list[dict[str, Any]] = []
        differ: list[str] = []
        for n, row in enumerate(rows, 1):
            read = row.unit_price or _ZERO
            seen_price = printed_of(seen.get(row.id))
            if seen_price is not None and not _differs(read, seen_price):
                printed, basis, status = read, "document", "agrees"
            elif (
                seen_price is not None
                and reading_tax is not None
                and not _differs(read, seen_price * (1 + reading_tax))
            ):
                printed, basis, status = seen_price, "document", "read with tax"
            elif seen_price is not None:
                printed, basis, status = read, "as read", "differs"
                differ.append(
                    f"row {n} ({row.part_number or (row.description or '')[:30]}): we read "
                    f"{cur} {_n(read)}, their document shows {_n(seen_price)}"
                )
            elif stated_tax is not None:
                printed = (read / (1 + stated_tax)).quantize(_CENT, rounding=ROUND_HALF_UP)
                basis, status = "less tax", "read with tax"
            else:
                printed, basis = read, "as read"
                status = "not on the document" if doc is not None else ""
            supply[row.id] = Supply(quote, row, read, printed, basis)
            table.append({
                "row": n,
                "part": row.part_number,
                "description": (row.description or "")[:160],
                "quantity": str(row.quantity or _ZERO),
                "unit": row.unit,
                "read": str(read),
                "printed": str(printed),
                "seen": str(seen_price) if seen_price is not None else None,
                "status": status,
            })

        tax_found = reading_tax if reading_tax is not None else stated_tax
        taxed = [t for t in table if t["status"] == "read with tax"]
        if taxed and tax_found is not None:
            example = taxed[0]
            findings.append(Finding(
                INFO, "Supplier's prices were read with VAT in them",
                f"Our reading of {quote.supplier_name}'s quote has {_pct(tax_found * 100)} tax "
                f"in its prices ({cur} {_n(Decimal(example['read']))} for the printed "
                f"{_n(Decimal(example['printed']))}). The build-up uses the printed prices. "
                f"Correct the supplier quote's rows so the comparison shows them too.",
                source="ai" if doc is not None else "system",
            ))
        for text in differ:
            findings.append(Finding(
                WARN, "Two readings of the supplier's price differ",
                f"{quote.supplier_name}, {text}. Open their quote: the build-up uses our "
                f"reading until it is corrected.", source="ai",
            ))
        for d in missing[:8]:
            findings.append(Finding(
                INFO, "On the supplier's document, not in our reading",
                f"{quote.supplier_name}: {d.get('part_number') or ''} "
                f"{str(d.get('description') or '')[:80]} — {_qty(_number(d.get('quantity')))} "
                f"at {cur} {_n(_number(d.get('unit_price')))}.".replace("  ", " "),
                source="ai",
            ))
        charges = [
            {"label": str(c.get("label") or "Charge")[:80], "amount": str(amount)}
            for c in (doc or {}).get("charges") or []
            if isinstance(c, dict) and (amount := _number(c.get("amount"))) is not None
        ]
        documents.append({
            "supplier": quote.supplier_name,
            "currency": cur,
            "tax_in_reading": str(tax_found * 100) if tax_found is not None and taxed else None,
            "read_twice": doc is not None,
            "rows": table,
            "charges": charges,
            "terms": {
                key: str((doc or {}).get(key) or getattr(quote, attr, None) or "")[:200]
                for key, attr in (
                    ("date", "quote_date"),
                    ("validity", "validity"),
                    ("delivery", "delivery_time"),
                    ("payment", "payment_terms"),
                    ("incoterms", "incoterms"),
                )
            },
            "total": str(quote.quoted_total) if quote.quoted_total is not None else None,
        })
    return supply, findings, documents


# ── the cost build-up ──────────────────────────────────────────────────
#
# A line's cost is rarely the supplier's price as it stands. Somebody adds a
# charge on top — delivery, handling, AED 62.50 a unit on every line — or
# folds three of the supplier's items into the one line the customer asked
# for. Comparing the cost with the price alone calls every such line a
# mistake (QT-001948, 30 Nov 2026: four "mistakes", none of them one). So the
# cost is explained first, and only what is left over is said to be wrong.


def _each(request: QuoteRequest, item, supply: Supply) -> Decimal | None:
    """The supplier's printed price for one of the line's units, in the
    quote's currency."""
    converted = _in_our_currency(request, supply.quote, supply.printed)
    if converted is None:
        return None
    factor = item.units_per_supplier_unit
    if factor is not None and factor > 0 and factor != 1:
        converted = converted / factor
    return converted


def _bundle(target: Decimal, pool: list[tuple[Supply, Decimal]]) -> list[tuple[Supply, Decimal]]:
    """The fewest of the supplier's other rows whose prices make ``target``."""
    pool = pool[:_BUNDLE_POOL]
    tolerance = max(Decimal("0.03"), abs(target) * Decimal("0.001"))
    for size in range(1, min(_BUNDLE_MAX, len(pool)) + 1):
        for combo in combinations(pool, size):
            if abs(sum((price for _, price in combo), _ZERO) - target) <= tolerance:
                return list(combo)
    return []


def _basis(supply: Supply) -> str:
    return {
        "document": "as printed on their quote",
        "less tax": "their price before tax",
    }.get(supply.basis, "as we read their quote")


def build_up(  # noqa: C901 - one pass over the lines, in the order it is explained
    request: QuoteRequest,
    report: CostingReport,
    supply: dict[Any, Supply],
    documents: list[dict[str, Any]],
    findings: list[Finding],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Each line's cost, explained, and its margin both ways: (lines, totals).
    Findings are appended to ``findings``."""
    cur = (request.currency or "AED").upper()
    items = _ordered(request)
    pairs = _supplier_rows_by_line(request)
    pack = bidpack.build(request)
    landed = {id(i): line for i, line in zip(items, pack.landed.lines, strict=False)}
    margins = {line.position: line for line in report.lines}

    own: dict[int, tuple[Supply, Decimal]] = {}
    for n, item in enumerate(items, 1):
        found = pairs.get(id(item))
        if found is not None and found[1].id in supply:
            each = _each(request, item, supply[found[1].id])
            if each is not None:
                own[n] = (supply[found[1].id], each)
    taken = {s.row.id for s, _ in own.values()}

    # The charge the lines share: the same amount a unit on each, or the same
    # share of the price. Whichever explains more of the lines.
    costs = {
        n: items[n - 1].cost_rate
        for n in own
        if items[n - 1].cost_rate is not None and items[n - 1].cost_rate > 0 and own[n][1] > 0
    }
    amount, by_amount = _common([costs[n] - own[n][1] for n in costs], _EXPLAINED)
    ratio, by_ratio = _common([costs[n] / own[n][1] for n in costs], Decimal("0.0005"))
    if amount is not None and abs(amount) <= _EXPLAINED:
        amount, by_amount = None, 0
    if ratio is not None and abs(ratio - 1) <= Decimal("0.0005"):
        ratio, by_ratio = None, 0
    mode = "none"
    if amount is not None and by_amount >= by_ratio:
        mode, amount = "amount", amount.quantize(_CENT, rounding=ROUND_HALF_UP)
    elif ratio is not None:
        mode = "percent"
    charge_text = (
        f"{cur} {_n(amount)} a unit" if mode == "amount"
        else f"{_pct(((ratio or Decimal(1)) - 1) * 100)} of the price" if mode == "percent"
        else ""
    )

    def expected(supplier_each: Decimal) -> Decimal:
        if mode == "amount":
            return supplier_each + amount
        if mode == "percent":
            return supplier_each * ratio
        return supplier_each

    def residual_of(cost: Decimal, supplier_each: Decimal) -> Decimal:
        if mode == "amount":
            return cost - amount - supplier_each
        if mode == "percent":
            return cost / ratio - supplier_each
        return cost - supplier_each

    lines: list[dict[str, Any]] = []
    charged_units = _ZERO
    charge_total = _ZERO
    for n, item in enumerate(items, 1):
        cost = item.cost_rate if item.cost_rate is not None and item.cost_rate > 0 else None
        qty = item.quantity or _ZERO
        rate = item.rate or _ZERO
        mine = own.get(n)
        parts: list[tuple[Supply, Decimal, str]] = []
        supplier_each: Decimal | None = None
        note = ""
        if mine is not None:
            parts.append((mine[0], mine[1], "own"))
            supplier_each = mine[1]
        if cost is not None and supplier_each is not None and mine is not None:
            if abs(cost - expected(supplier_each)) > _EXPLAINED:
                residual = residual_of(cost, supplier_each)
                if residual > _EXPLAINED:
                    pool = [
                        (s, each)
                        for s in supply.values()
                        if s.quote.id == mine[0].quote.id and s.row.id not in taken
                        and (each := _each(request, item, s)) is not None
                    ]
                    found = _bundle(residual, pool)
                    if found:
                        for s, each in found:
                            parts.append((s, each, "bundle"))
                            taken.add(s.row.id)
                        supplier_each += sum((each for _, each in found), _ZERO)
                        named = _part_key(
                            f"{item.item_code or ''} {item.name or ''} {item.description or ''}"
                        )
                        unnamed = [
                            s for s, _ in found
                            if not (
                                len(key := _part_key(s.row.part_number)) >= 4 and key in named
                            )
                        ]
                        listed = " + ".join(
                            f"{s.row.part_number or (s.row.description or '')[:30]} {_n(each)}"
                            for s, each, _ in parts
                        )
                        if unnamed:
                            shown = margins.get(n)
                            alone = (
                                (item.rate - mine[1]) / item.rate * 100
                                if item.rate and item.rate > 0 else None
                            )
                            findings.append(Finding(
                                GAP, "One line, several supplier items",
                                f"Line {n} ({item.name}) is sold as one item but costed for "
                                f"{len(parts)} of {mine[0].quote.supplier_name}'s: {listed} = "
                                f"{_n(supplier_each)} a unit. The description doesn't name "
                                + ", ".join(
                                    s.row.part_number or (s.row.description or "")[:30]
                                    for s in unnamed
                                )
                                + ". Margin shown "
                                f"{_pct(shown.margin_percent if shown else None)}; if the "
                                f"customer only gets "
                                f"{mine[0].row.part_number or 'the item named'} at "
                                f"{_n(item.rate)}, the line makes "
                                f"{_pct(alone.quantize(_CENT) if alone is not None else None)}. "
                                f"Name every item in the description, or take the others out "
                                f"of the cost.", n,
                            ))
                        else:
                            findings.append(Finding(
                                INFO, "One line covers several supplier items",
                                f"Line {n} ({item.name}) is costed for {len(parts)} of "
                                f"{mine[0].quote.supplier_name}'s items together: {listed} = "
                                f"{_n(supplier_each)} a unit.", n,
                            ))
            gap = cost - expected(supplier_each)
            if abs(gap) <= _EXPLAINED:
                if mode != "none" and abs(cost - supplier_each) > _EXPLAINED:
                    note = f"+ {charge_text}"
                    charged_units += qty
                    charge_total += (cost - supplier_each) * qty
            elif cost < supplier_each - _EXPLAINED:
                findings.append(Finding(
                    ERROR, "Costed below the supplier's price",
                    f"Line {n} ({item.name}) is costed at {cur} {_n(cost)} a unit, but "
                    f"{mine[0].quote.supplier_name} prices it at {_n(supplier_each)} "
                    f"({_basis(mine[0])}). The margin is overstated by "
                    f"{cur} {_n((supplier_each - cost) * qty)}.", n,
                ))
                note = "below the supplier's price"
            elif gap > 0:
                shown = margins.get(n)
                real = (
                    (item.rate - supplier_each) / item.rate * 100
                    if item.rate and item.rate > 0 else None
                )
                name = item.name if len(item.name) <= 45 else f"{item.name[:42].rstrip(' ,;-')}…"
                findings.append(Finding(
                    GAP, "Cost above the supplier's price",
                    f"Line {n}, {name}: costed {cur} {_n(cost)} each, supplier "
                    f"{cur} {_n(supplier_each)}"
                    f"{f' plus {charge_text}' if mode != 'none' else ''}. "
                    f"{cur} {_n(gap)} each ({cur} {_n(gap * qty)} total) has no reason. "
                    f"Margin {_pct(shown.margin_percent if shown else None)} "
                    f"({_pct(real.quantize(_CENT) if real is not None else None)} on the "
                    f"supplier's price).",
                    n,
                ))
                note = "over the price, unexplained"
            else:
                findings.append(Finding(
                    WARN, "Carries less of the charge than the other lines",
                    f"Line {n} ({item.name}) costs {cur} {_n(cost)} a unit: the supplier's "
                    f"{_n(supplier_each)} plus {charge_text} would be "
                    f"{_n(expected(supplier_each))}.", n,
                ))
                note = "less of the charge than the rest"

        line_landed = landed.get(id(item))
        landed_each = (
            line_landed.each if line_landed is not None and line_landed.each is not None
            else cost
        )
        report_line = margins.get(n)
        before = (
            (rate - supplier_each) / rate * Decimal(100)
            if supplier_each is not None and rate > 0 else None
        )
        lines.append({
            "line": n,
            "part": item.item_code or (mine[0].row.part_number if mine else None),
            "name": item.name,
            "quantity": str(qty),
            "unit": item.unit,
            "supplier": mine[0].quote.supplier_name if mine else None,
            "supplier_currency": (mine[0].quote.currency or "").upper() if mine else None,
            "supplier_items": [
                {
                    "part": s.row.part_number,
                    "description": (s.row.description or "")[:120],
                    "printed": str(s.printed),
                    "each": str(each.quantize(Decimal("0.0001"))),
                    "basis": s.basis,
                    "role": role,
                }
                for s, each, role in parts
            ],
            "supplier_each": (
                str(supplier_each.quantize(Decimal("0.0001")))
                if supplier_each is not None else None
            ),
            "charge_each": (
                str((cost - supplier_each).quantize(Decimal("0.0001")))
                if cost is not None and supplier_each is not None else None
            ),
            "charge_note": note,
            "cost": str(cost) if cost is not None else None,
            "landed": str(_money(landed_each)) if landed_each is not None else None,
            "rate": str(rate),
            "total": str(_money(item.line_total)),
            "margin_each": str(_money(rate - landed_each)) if landed_each is not None else None,
            "margin_total": (
                str(report_line.margin.amount)
                if report_line is not None and report_line.margin is not None else None
            ),
            "margin_percent": (
                str(report_line.margin_percent)
                if report_line is not None and report_line.margin_percent is not None else None
            ),
            "before_charges_percent": str(before.quantize(_CENT)) if before is not None else None,
            "before_charges_total": (
                str(_money((rate - supplier_each) * qty - (item.discount or _ZERO)))
                if supplier_each is not None else None
            ),
            "status": OK,
        })

    goods_costed = sum(
        ((i.cost_rate or _ZERO) * (i.quantity or _ZERO) for i in items if i.cost_rate), _ZERO
    )
    landed_other = report.landed_total.amount - _money(goods_costed)
    with_price = [line for line in lines if line["supplier_each"] is not None]
    supplier_goods = sum(
        (Decimal(line["supplier_each"]) * Decimal(line["quantity"]) for line in with_price),
        _ZERO,
    )
    every_line = bool(with_price) and all(
        line["supplier_each"] is not None for line in lines if line["cost"]
    )
    sale = report.quoted_price.amount
    totals = {
        "sale": str(sale),
        "supplier_goods": str(_money(supplier_goods)) if every_line else None,
        "charges_in_cost": str(_money(goods_costed - supplier_goods)) if every_line else None,
        "charge": charge_text or None,
        "goods_costed": str(_money(goods_costed)),
        "landed_other": str(_money(landed_other)),
        "before_charges": str(_money(sale - supplier_goods)) if every_line else None,
        "before_charges_percent": (
            str(((sale - supplier_goods) / sale * 100).quantize(_CENT))
            if every_line and sale > 0 else None
        ),
    }
    # The charge, said once: what it comes to, and whether anybody can see it.
    if mode != "none" and charged_units > 0:
        on_documents = [c for d in documents for c in d["charges"]]
        doc_total = sum((Decimal(c["amount"]) for c in on_documents), _ZERO)
        read_twice = any(d["read_twice"] for d in documents)
        spread = f"{cur} {_n(charge_total)} over {_qty(charged_units)} units"
        if doc_total and abs(doc_total - charge_total) <= max(Decimal(1), charge_total / 100):
            labels = ", ".join(c["label"] for c in on_documents)
            findings.append(Finding(
                INFO, "Charge added to the costs",
                f"Each line's cost is the supplier's price plus {charge_text} — {spread}. "
                f"That is the supplier's own {labels} ({cur} {_n(doc_total)}), spread over "
                f"the units.",
            ))
        else:
            twice = (
                landed_other > _EXPLAINED
                and abs(landed_other - charge_total) <= max(Decimal(1), charge_total / 100)
            )
            margin_shown = (
                f"The margin shown is {_pct(report.gross_margin_percent)} "
                f"({cur} {_n(report.gross_margin.amount)})"
            )
            real = (
                f"; on the supplier's prices it is "
                f"{_pct(Decimal(totals['before_charges_percent']))} "
                f"({cur} {_n(Decimal(totals['before_charges']))})."
                if totals.get("before_charges") and totals.get("before_charges_percent")
                else "."
            )
            findings.append(Finding(
                GAP, "Charge added to the costs, with no source",
                f"Each line's cost is the supplier's price plus {charge_text} — {spread}. "
                + (
                    "It is not a charge on the supplier's quote. "
                    if read_twice and not doc_total else ""
                )
                + (
                    f"The Landed cost tab carries {cur} {_n(landed_other)} as well, so it may "
                    f"be counted twice. "
                    if twice
                    else "It is not on the Landed cost tab either. "
                )
                + margin_shown + real
                + " Say what the charge is, or take it out of the costs.",
            ))
    owned_quotes = {s.quote.id for s, _ in own.values()}
    for s in supply.values():
        if s.row.id in taken or s.quote.id not in owned_quotes:
            continue
        findings.append(Finding(
            INFO, "Supplier item not on the quote",
            f"{s.quote.supplier_name} also quoted {s.row.part_number or ''} "
            f"{(s.row.description or '')[:60]} ({_qty(s.row.quantity)} at {_n(s.printed)}); "
            f"no line costs it.".replace("  ", " "),
        ))

    return lines, totals


# ── our recalculation ──────────────────────────────────────────────────


def analyse(  # noqa: C901 - the checks, in the order the report lists them
    request: QuoteRequest,
    report: CostingReport,
    reading: dict[str, Any] | None = None,
) -> tuple[list[Check], list[Finding], dict[str, Any]]:
    """Every figure worked out again: (checks, findings, figures). ``reading``
    is the second reader's transcription of the supplier documents, when
    there is one."""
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

    # 2. The supplier's prices, read twice where the second reader read them.
    before = len(findings)
    supply, read_findings, documents = resolve(request, reading)
    findings.extend(read_findings)
    read_twice = any(d["read_twice"] for d in documents)
    read_found = findings[before:]
    checks.append(_check(
        "reading", "Our reading of the supplier's quote matches their document",
        read_found if read_twice or any(f.severity != INFO for f in read_found) else [],
        "Every row read again by Claude Haiku from the supplier's own document, and compared "
        "by our code." if read_twice
        else "Not read a second time: the supplier's document file isn't attached, or the AI "
        "review is off. Checked against their own total instead.",
        skipped=not read_twice,
    ))

    # 3. Each cost is the supplier's price plus its charges.
    before = len(findings)
    lines, totals = build_up(request, report, supply, documents, findings)
    owned = {line["line"] for line in lines if line["supplier_each"] is not None}
    for check in cost_checks(request):
        if check.position in owned:
            continue  # explained, or called out, by the build-up
        if not check.offers:
            findings.append(Finding(
                WARN, "Cost not on any supplier quote",
                f"Line {check.position} ({check.name}) is costed at {cur} {_n(check.cost)}, "
                f"and no attached supplier quote has the part. The cost was typed in.",
                check.position,
            ))
    for n, item in enumerate(items, 1):
        if (item.cost_rate is None or item.cost_rate <= 0) and (item.rate or _ZERO) > 0:
            findings.append(Finding(
                WARN, "No cost on the line",
                f"Line {n} ({item.name}) has no supplier cost, so its margin is unknown "
                f"and the quote's margin is overstated.", n,
            ))
    checks.append(_check(
        "cost", "Each cost is the supplier's price plus its charges", findings[before:],
        f"{len(owned)} line(s) built up from the supplier's printed prices"
        + (f", with {totals['charge']} added" if totals.get("charge") else "")
        + ".",
    ))

    # 4. The selling price carries the margin it is meant to.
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

    # 5. No line, and not the quote, at a loss; none thinner than the rest.
    # A quote priced at a target under the walk-away has every line under it:
    # that is one fact about the quote, said once, and a policy, not a mistake.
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

    # 6. Quantities and units as the supplier quoted them.
    before = len(findings)
    for text in unit_warnings(request):
        findings.append(Finding(WARN, "Unit or minimum order", text, _line_of(text)))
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

    # 7. The supplier's own rows add up to their own total.
    before = len(findings)
    used = _used_quotes(request)
    for quote in used:
        findings.extend(_supplier_arithmetic(request, quote))
    checks.append(_check(
        "supplier", "Each supplier quote adds up", findings[before:],
        f"{len(used)} supplier quote(s): rows × prices against their totals."
        if used else "No supplier quote is behind the lines.",
        skipped=not used,
    ))

    # 8. The exchange rate is there when two currencies are.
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

    # 9. The totals and the tax, worked out again.
    before = len(findings)
    sub = sum((_money(i.line_total) for i in items), _ZERO)
    excl = sub - (request.discount or _ZERO) + (request.shipping_charge or _ZERO) + (
        request.adjustment or _ZERO
    )
    pct = request.tax_percentage or _ZERO
    tax = _money(excl * pct / Decimal(100)) if pct > 0 else _ZERO
    total = excl + tax
    if abs(total - _money(request.total)) > _CENT:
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

    # 10. Estimates in the landed cost, for the record.
    estimates = [row.label for row in report.cost_rows if row.is_estimate]
    if estimates:
        findings.append(Finding(
            INFO, "Estimated costs",
            f"{', '.join(estimates)} {'is an estimate' if len(estimates) == 1 else 'are estimates'}"
            f" — confirm before the PO.",
        ))

    figures = {
        "reference": report.reference,
        "title": report.title,
        "customer": report.customer.name,
        "currency": report.currency,
        "target_margin": str(margin) if margin is not None else None,
        "walk_away": str(walk_away),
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
        "build_up": totals,
        "documents": documents,
        "lines": lines,
    }
    return checks, findings, figures


def _check(
    key: str, label: str, found: list[Finding], detail: str, *, skipped: bool = False
) -> Check:
    if skipped and not found:
        return Check(key, label, SKIP, detail)
    if any(f.severity == ERROR for f in found):
        status = FAIL
    elif any(f.severity == GAP for f in found):
        status = GAP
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


def _supplier_arithmetic(request: QuoteRequest, quote: SupplierQuote) -> list[Finding]:
    """Their rows against their own totals. A row or a total that does not add
    up usually means the reading of their document went wrong somewhere —
    unless the rows are their total plus the tax, which the reading check
    has already said."""
    out: list[Finding] = []
    cur = (quote.currency or "").upper()
    rows = sorted(quote.items, key=lambda r: r.position or 0)
    worked = [_money((r.quantity or _ZERO) * (r.unit_price or _ZERO)) for r in rows]
    pairs = list(zip(rows, worked, strict=True))
    stated = [r.line_total if r.line_total is not None else w for r, w in pairs]
    goods, goods_stated = sum(worked, _ZERO), sum(stated, _ZERO)

    # Every row's total the same share above quantity × price: their rows
    # carry the tax (6 × 150 = 900, row 945: 5%). One fact, not six misreads.
    ratios = [r.line_total / w for r, w in pairs if r.line_total is not None and w > 0]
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
        for n, (row, w) in enumerate(pairs, 1):
            if row.line_total is not None and _differs(w, row.line_total):
                out.append(Finding(
                    WARN, "Supplier row doesn't add up",
                    f"{quote.supplier_name}, row {n}: {_qty(row.quantity)} × {cur} "
                    f"{_n(row.unit_price)} is {_n(w)}, but the row says "
                    f"{_n(row.line_total)}. The supplier's quote may have been misread.",
                ))
    if quote.quoted_total is not None and quote.quoted_total > 0 and rows:
        if _tax_in_rows(request, quote) is not None:
            return out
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
    "worked out every sum. Your job is to read the supplier's own documents carefully, "
    "transcribe them exactly, and check the whole quote against them. Copy figures exactly "
    "as printed; never calculate. Write in plain, short sentences a salesperson "
    "understands. Reply with one JSON object and nothing else — no prose, no code fence."
)

_INSTRUCTIONS: Final = """
Read the supplier documents attached (and the supplier emails below, if any), then the
cost sheet and our cost build-up.

1. Transcribe each supplier document whole, into "documents":
   - every item row: part number, description, quantity, the price for ONE unit exactly as
     printed, and the row amount exactly as printed. If the document only prints unit
     prices that include tax, copy them and set unit_prices_include_tax to true;
   - every charge printed on it (delivery, freight, packing, handling, installation, bank
     or card fees), with its amount;
   - its subtotal, tax and total as printed, its date, and its validity, delivery time,
     payment terms and incoterms as written.

2. Check the whole quote and list insights. Our code has worked out each line's cost
   build-up (the supplier's price, a charge added on top, supplier items bundled into one
   line) and every margin. Check against the documents:
   - a charge we add that the supplier also charges (counted twice), or a charge the
     supplier makes that is not in our cost;
   - a bundle that does not belong together, or an item the customer asked for that no
     supplier quoted;
   - the supplier's price basis (EXW, FOB, ex-stock, bare unit, accessories excluded)
     against what we are selling;
   - a validity that has run out or runs out soon (today's date is given), minimum
     orders, lead times, payment terms that tie up cash or change the cost;
   - a different model, specification or part from the one on the cost sheet.
   Leave out arithmetic and price-by-price comparisons: our code does those from your
   transcription. Leave out anything already under OUR CHECKS FOUND. Not worth saying:
   that the quote is addressed to Hamdaz (we are the buyer); exchange-rate risk between
   AED and USD (the dirham is pegged); that the customer differs from the addressee.
   If everything is in order, return no insights and say so in the summary.

Use exactly these keys:
{
 "summary": "two or three sentences: does the cost sheet stand up against the documents?",
 "documents": [{"supplier": "", "currency": "", "unit_prices_include_tax": false,
   "rows": [{"part_number": "", "description": "", "quantity": 0, "unit_price": 0,
             "amount": 0}],
   "charges": [{"label": "", "amount": 0}],
   "subtotal": 0, "tax": 0, "total": 0, "date": "",
   "validity": "", "delivery": "", "payment": "", "incoterms": ""}],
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
    out.append("COST SHEET AND OUR BUILD-UP (a unit, in " + cur + "):")
    for line in figures["lines"]:
        items = " + ".join(
            f"{s['part'] or s['description'][:30]} {s['printed']}"
            for s in line.get("supplier_items") or []
        ) or "no supplier row"
        out.append(
            f"{line['line']}. {line['part'] or ''} {line['name']} | qty {line['quantity']} "
            f"{line['unit'] or ''} | supplier: {items} | supplier price "
            f"{line['supplier_each'] or '—'}"
            f" + charge {line['charge_each'] or '—'} = our cost {line['cost'] or '—'}"
            f" ({line['charge_note'] or 'no charge'}) | landed {line['landed'] or '—'} | sell "
            f"{line['rate']} | margin {line['margin_percent'] or '—'}% as costed, "
            f"{line['before_charges_percent'] or '—'}% before charges"
        )
    totals = figures.get("build_up") or {}
    out.append(
        f"TOTALS: sale before tax {totals.get('sale')}; supplier goods "
        f"{totals.get('supplier_goods') or '—'}; charges in our costs "
        f"{totals.get('charges_in_cost') or '—'}; other landed costs {totals.get('landed_other')}"
        f"; landed {figures['landed']}; margin {figures['margin']} "
        f"({figures['margin_percent'] or '—'}%)."
    )
    pack = bidpack.build(request)
    if pack.landed.elements:
        out.append("LANDED COST TAB: " + "; ".join(
            f"{el.label} {_n(el.amount_base)}" for el in pack.landed.elements
        ))
    out.append("")
    out.append("SUPPLIER QUOTES AS OUR SYSTEM READ THEM (check them against the documents):")
    for quote in _used_quotes(request):
        terms = {
            "number": quote.quote_number, "date": quote.quote_date, "validity": quote.validity,
            "delivery": quote.delivery_time, "payment": quote.payment_terms,
            "incoterms": quote.incoterms, "warranty": quote.warranty, "notes": quote.notes,
            "quoted total": quote.quoted_total,
        }
        out.append(f"- {quote.supplier_name} ({quote.currency}): " + "; ".join(
            f"{k} {v}" for k, v in terms.items() if v not in (None, "")
        ))
        for n, row in enumerate(sorted(quote.items, key=lambda r: r.position or 0), 1):
            out.append(
                f"  row {n}: {row.part_number or ''} {(row.description or '')[:160]} | "
                f"{row.quantity} {row.unit or ''}"
            )
    emails = [d for d in request.documents if str(d.kind) == DocumentKind.SUPPLIER_EMAIL]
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


def insights_of(payload: dict[str, Any], figures: dict[str, Any]) -> list[Finding]:
    """The model's own observations, capped at "to check": advice, never a
    mistake on its say-so."""
    out: list[Finding] = []
    lines = {line["line"] for line in figures["lines"]}
    for raw in (payload.get("insights") or [])[:14]:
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
        if n is not None and n not in lines:
            n = None
        severity = WARN if str(raw.get("severity") or "").lower() == WARN else INFO
        out.append(Finding(severity, title or "From the supplier's documents", detail, n, "ai"))
    return out


async def read_documents(
    request: QuoteRequest,
    figures: dict[str, Any],
    findings: list[Finding],
    model: llm.TextModel | None,
    settings: Settings,
    drive: Any = None,
) -> tuple[dict[str, Any] | None, str | None, str | None, str | None]:
    """The model's reading: (its whole answer, its summary, who answered, why not)."""
    if not settings.quote_check_ai:
        return None, None, None, "The AI review is switched off (QUOTE_CHECK_AI)."
    if model is None or not getattr(model, "can_see", False):
        return None, None, None, "No Claude key is configured, so only our own recalculation ran."
    files = await _files(request, drive)
    text = _cost_sheet(request, figures, findings)
    if not files:
        text = (
            "No supplier document file is attached (the quotes were typed or read from a "
            "spreadsheet). Leave documents empty and check the cost sheet against the "
            "supplier rows and emails below instead.\n\n" + text
        )
    answer = await model.look(
        system=_SYSTEM,
        text=f"{_INSTRUCTIONS}\n\n{text}",
        files=files,
        claude_model=settings.quote_check_model,
        max_tokens=16000,
        label=f"Verification · {figures['reference']}",
        timeout_seconds=settings.quote_check_timeout_seconds,
    )
    if answer is None:
        return None, None, None, "The AI review did not answer this time; our own checks stand."
    summary = str(answer.payload.get("summary") or "").strip()[:900] or None
    return answer.payload, summary, answer.who, None


# ── the whole check ────────────────────────────────────────────────────


def verdict_of(findings: list[Finding]) -> str:
    if any(f.severity == ERROR for f in findings):
        return PROBLEM
    if any(f.severity == GAP for f in findings):
        return MARGIN_GAP
    if any(f.severity == WARN for f in findings):
        return CHECK
    return OK


def summary_of(findings: list[Finding]) -> str:
    errors = sum(1 for f in findings if f.severity == ERROR)
    gaps = sum(1 for f in findings if f.severity == GAP)
    warns = sum(1 for f in findings if f.severity == WARN)
    parts = []
    if errors:
        parts.append(f"{errors} mistake{'s' if errors > 1 else ''} to fix")
    if gaps:
        parts.append(f"{gaps} cost{'s need' if gaps > 1 else ' needs'} a reason")
    if parts:
        if warns:
            parts.append(f"{warns} small thing{'s' if warns > 1 else ''} to look at")
        head = ", ".join(parts[:-1]) + (", and " if len(parts) > 1 else "") + parts[-1]
        said = f"{head[0].upper()}{head[1:]}."
        return said if errors else f"No mistakes. {said}"
    if warns:
        things = f"{warns} small thing{'s' if warns > 1 else ''}"
        return f"No mistakes. {things} to look at before approving."
    return "No problems found: every cost is explained by the supplier's quote and the sums add up."


def _mark_lines(figures: dict[str, Any], findings: list[Finding]) -> None:
    worst: dict[int, str] = {}
    rank = {ERROR: 3, GAP: 2, WARN: 1, INFO: 0}
    for f in findings:
        if f.line is not None and rank[f.severity] >= rank.get(worst.get(f.line, INFO), 0):
            worst[f.line] = f.severity
    for line in figures["lines"]:
        severity = worst.get(line["line"])
        line["status"] = (
            PROBLEM if severity == ERROR
            else MARGIN_GAP if severity == GAP
            else CHECK if severity == WARN
            else OK
        )


async def run(
    request: QuoteRequest,
    report: CostingReport,
    *,
    user: User | None,
    model: llm.TextModel | None,
    settings: Settings,
    drive: Any = None,
    history: Callable[[list[dict[str, Any]]], Awaitable[dict[str, Any]]] | None = None,
) -> tuple[QuoteVerification, list[llm.ModelCall]]:
    """Check the quote as it stands. The row is returned unsaved; the caller
    adds it, with the model calls it made, to the session.

    Our recalculation runs first, so the model is shown our build-up; the
    model's transcription of the documents then prices it again from what is
    printed, and our recalculation is run once more on that reading."""
    checks, findings, figures = analyse(request, report)
    reading = ai_summary = who = None
    with llm.capture() as calls:
        try:
            reading, ai_summary, who, note = await read_documents(
                request, figures, findings, model, settings, drive
            )
        except Exception:  # noqa: BLE001 - our own checks still stand
            logger.exception("AI review of quote %s failed", request.id)
            note = "The AI review failed; our own checks stand."
    if reading is not None:
        checks, findings, figures = analyse(request, report, reading)
        findings = findings + insights_of(reading, figures)
    _mark_lines(figures, findings)
    # The approver's views: 1–6 from the quote and this check; 7–10 from our
    # quote history and Zoho's outcomes, which ``history`` reads. Neither can
    # fail the check: each says what it couldn't read instead.
    try:
        figures["insights"] = insights.build(request, report, figures, bidpack.build(request))
    except Exception:  # noqa: BLE001 - the views are extra
        logger.exception("approver views for quote %s could not be built", request.id)
    if history is not None:
        try:
            figures["history"] = await history(figures["lines"])
        except Exception:  # noqa: BLE001 - the views are extra
            logger.exception("history views for quote %s could not be built", request.id)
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


def gaps(row: QuoteVerification) -> list[dict[str, Any]]:
    return [f for f in row.findings if f.get("severity") == GAP]


def is_current(row: QuoteVerification | None, request: QuoteRequest) -> bool:
    return row is not None and row.fingerprint == fingerprint(request)


def report_for(request: QuoteRequest, **kw: Any) -> CostingReport:
    """The costing report the check reads: the same object the approvers get."""
    return report_mod.build(request, **kw)
