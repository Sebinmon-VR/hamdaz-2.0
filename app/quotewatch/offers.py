"""A supplier quote's prices, read off what they sent, and checked.

For a quote whose task was found. The user, 2026-12-22: before a costing is
offered, "the agent must confirm whether the quote data is correct or not,
i.e. extracted from the supplier mail".

**System first.** The files go through the reader the Quote requests page
uses (``QuoteExtractor``): no model for a PDF with text or a spreadsheet, a
free text model for what the rules leave, Claude only for a scan. A mail with
no quote file is read from its text.

**Then the check**, in two parts, and the person asked decides on it:

1. *Their own sums.* Each row's quantity x price against the row total they
   printed, and the rows (with charges, less discount, with tax) against
   their grand total.
2. *A second, separate reading.* Claude Haiku copies the same document's rows
   and totals as printed, and our code compares the two readings row by row.
   The model never corrects the reading: a difference is listed and shown.

Read only: the files are downloaded with GETs (``ReadOnlyMailbox``).
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.comparison import supplier_details
from app.comparison.documents import DocumentError, Readable, prepare
from app.comparison.extraction import (
    ExtractedQuote,
    ExtractionError,
    NoPricesError,
    QuoteExtractor,
)
from app.core import llm
from app.core.config import Settings
from app.intake.graph_mail import summarise_message
from app.models.quotewatch import QuoteMail
from app.quotewatch.classify import QUOTE
from app.quotewatch.mailbox import ReadOnlyMailbox

logger = logging.getLogger("hamdaz.quotewatch.offers")

PENDING: Final = "pending"
READ: Final = "read"
UNREADABLE: Final = "unreadable"

#: The check's verdicts.
OK: Final = "ok"  # the sums add up and the second reading agrees
CHECK: Final = "check"  # something differs: listed for the person asked
UNCHECKED: Final = "unchecked"  # the sums add up; no second reading this time

#: Files a supplier's quote comes as.
QUOTE_FILES: Final = (".pdf", ".xlsx", ".xls", ".xlsm", ".csv", ".docx", ".png", ".jpg", ".jpeg")
MAX_FILES: Final = 6
#: The name a quote read from the mail's own text goes by.
MAIL_TEXT: Final = "(the mail itself)"
#: Rows read per round, and how old a pending row may be before it is left.
PER_ROUND: Final = 4
#: After a look back, all of them at once (it is a test someone is waiting on).
LOOK_BACK_LIMIT: Final = 60
GIVE_UP_AFTER: Final = timedelta(days=2)

_ZERO: Final = Decimal(0)
_PRICE_IN_TEXT: Final = re.compile(r"\d[\d,]*\.\d{2}\b|\b(?:AED|USD|EUR|GBP|SAR|INR)\s*\d", re.I)


# ── numbers ─────────────────────────────────────────────────────────


def dec(value: Any) -> Decimal | None:
    """A figure as a Decimal; ``None`` for nothing, a blank or a zero
    (the reader's way of saying "not on the document")."""
    if value is None or value == "":
        return None
    try:
        out = Decimal(str(value).replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    return out if out != 0 else None


def money(value: Decimal | None) -> str:
    return f"{value:,.2f}" if value is not None else "-"


def _qty(value: Decimal | None) -> str:
    if value is None:
        return "-"
    return f"{value.normalize():f}" if value == value.to_integral() else f"{value:,.3f}"


def differ(a: Decimal, b: Decimal) -> bool:
    """More apart than rounding explains: 5 fils, or 0.1% of the larger."""
    return abs(a - b) > max(Decimal("0.05"), max(abs(a), abs(b)) * Decimal("0.001"))


# ── what was read ───────────────────────────────────────────────────


def offer_from(result: ExtractedQuote, file_name: str) -> dict[str, Any]:
    """The reader's result as a plain, storable offer."""
    return {
        "file_name": file_name,
        "supplier_name": (result.supplier_name or "").strip()[:200],
        "quote_number": (result.quote_number or "").strip()[:100],
        "quote_date": (result.quote_date or "").strip()[:40],
        "currency": (result.currency or "").strip().upper()[:3],
        "validity": (result.validity or "").strip()[:200],
        "delivery_time": (result.delivery_time or "").strip()[:200],
        "payment_terms": (result.payment_terms or "").strip()[:200],
        "incoterms": (result.incoterms or "").strip()[:60],
        "discount": result.discount or 0,
        "freight": result.freight or 0,
        "tax": result.tax or 0,
        "quoted_total": result.quoted_total or 0,
        "charges": [
            {"label": c.label, "amount": c.amount, "percent": c.percent, "included": c.included}
            for c in result.charges
        ],
        "items": [
            {
                "description": (i.description or "").strip()[:300],
                "part_number": (i.part_number or "").strip()[:120],
                "unit": (i.unit or "").strip()[:40],
                "quantity": i.quantity or 0,
                "unit_price": i.unit_price or 0,
                "line_total": i.line_total or 0,
            }
            for i in result.items
        ],
        "note": (result.note or "").strip()[:500],
    }


def goods(offer: dict[str, Any]) -> Decimal:
    """The rows: each as printed, or quantity x price where none is."""
    total = _ZERO
    for item in offer.get("items") or []:
        printed = dec(item.get("line_total"))
        if printed is None:
            printed = (dec(item.get("quantity")) or _ZERO) * (dec(item.get("unit_price")) or _ZERO)
        total += printed
    return total


def charges(offer: dict[str, Any]) -> Decimal:
    """Charges they add on top, given as an amount (a percentage is left to
    the costing, which knows what it is a percentage of)."""
    return sum(
        (
            dec(c.get("amount")) or _ZERO
            for c in offer.get("charges") or []
            if not c.get("included")
        ),
        _ZERO,
    )


def before_tax(offer: dict[str, Any]) -> Decimal | None:
    """What they ask before VAT: the rows, freight and charges, less discount.
    Their grand total less tax when there are no rows to add."""
    rows = goods(offer)
    if rows > 0:
        return (
            rows
            + (dec(offer.get("freight")) or _ZERO)
            + charges(offer)
            - (dec(offer.get("discount")) or _ZERO)
        )
    total = dec(offer.get("quoted_total"))
    if total is None:
        return None
    return total - (dec(offer.get("tax")) or _ZERO)


# ── check 1: their own sums ─────────────────────────────────────────


def sums(offer: dict[str, Any]) -> list[str]:
    """Where the rows and totals read do not add up. Usually a misread."""
    problems: list[str] = []
    off: list[tuple[int, Decimal, Decimal]] = []
    for n, item in enumerate(offer.get("items") or [], 1):
        qty, unit, printed = (
            dec(item.get("quantity")),
            dec(item.get("unit_price")),
            dec(item.get("line_total")),
        )
        if qty is None or unit is None or printed is None:
            continue
        if differ(qty * unit, printed):
            off.append((n, qty * unit, printed))
    ratios = {(p / w).quantize(Decimal("0.001")) for _, w, p in off if w > 0}
    if len(off) >= 3 and len(ratios) == 1 and len(off) == len(offer.get("items") or []):
        share = (next(iter(ratios)) - 1) * 100
        problems.append(
            f"every row is {share:.1f}% above quantity x price (their rows may include VAT)"
        )
    else:
        problems += [
            f"row {n}: {money(w)} by quantity x price, the row says {money(p)}"
            for n, w, p in off[:4]
        ]
        if len(off) > 4:
            problems.append(f"{len(off) - 4} more rows don't add up")
    total = dec(offer.get("quoted_total"))
    rows = goods(offer)
    if total is not None and rows > 0:
        tax = dec(offer.get("tax")) or _ZERO
        extra = (dec(offer.get("freight")) or _ZERO) + charges(offer)
        less = dec(offer.get("discount")) or _ZERO
        ways = {rows + extra - less + tax, rows + extra - less, rows + tax, rows, rows - less + tax}
        if not any(not differ(w, total) for w in ways):
            problems.append(
                f"the rows come to {money(rows)}"
                + (f" (+{money(extra)} charges)" if extra else "")
                + (f" (+{money(tax)} VAT)" if tax else "")
                + f", but their total says {money(total)}"
            )
    if not offer.get("items"):
        problems.append("no priced rows were read")
    return problems


# ── check 2: a second, separate reading ─────────────────────────────

_SYSTEM: Final = (
    "You copy figures off supplier quotations exactly as printed. Never correct, "
    "work out or guess a figure: copy what is on the page, or null when it is not "
    "there. Answer with one JSON object and nothing else."
)
_ASK: Final = """Copy this supplier quotation's prices as printed.

Shape:
{"currency": "ISO code, e.g. AED, or null",
 "rows": [{"description": "first words of the item", "part_number": "or null",
           "quantity": number or null, "unit_price": number or null,
           "row_total": number or null}],
 "tax": number or null,
 "grand_total": number or null}

Every priced row, in the order printed. Leave out headings, notes, and rows
with no price. Numbers without thousands separators."""


def _files_for_look(
    readable: Readable, raw: tuple[str | None, bytes] | None
) -> tuple[list[tuple[str, str, bytes]], str]:
    """What the model is shown: a PDF or a picture as it came; a sheet or a
    mail as its text."""
    if raw is not None and (
        readable.media_type == "application/pdf" or readable.media_type.startswith("image/")
    ):
        return [(readable.file_name, readable.media_type, raw[1])], ""
    text = (readable.text or "")[:60_000]
    return [], f"The quotation, as text:\n\n{text}"


async def second_reading(
    readable: Readable,
    raw: tuple[str | None, bytes] | None,
    *,
    model: llm.TextModel | None,
    settings: Settings,
) -> dict[str, Any] | None:
    if model is None or not settings.quote_check_ai or not model.can_see:
        return None
    files, text = _files_for_look(readable, raw)
    answer = await model.look(
        system=_SYSTEM,
        text=f"{_ASK}\n\n{text}".strip(),
        files=files,
        claude_model=settings.quote_check_model,
        max_tokens=8000,
        label=f"Quote watch · second reading · {readable.file_name[:80]}",
        timeout_seconds=settings.quote_check_timeout_seconds,
    )
    return answer.payload if answer is not None else None


def _part(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _pairs(ours: list[dict], theirs: list[dict]) -> list[tuple[int, dict, dict]]:
    """Rows of the two readings side by side: by part number where both
    give one, the rest in order."""
    used: set[int] = set()
    out: list[tuple[int, dict, dict]] = []
    by_part = {
        _part(t.get("part_number")): j
        for j, t in enumerate(theirs)
        if len(_part(t.get("part_number"))) >= 4
    }
    left: list[tuple[int, dict]] = []
    for n, row in enumerate(ours, 1):
        j = by_part.get(_part(row.get("part_number")))
        if j is not None and j not in used:
            used.add(j)
            out.append((n, row, theirs[j]))
        else:
            left.append((n, row))
    rest = [t for j, t in enumerate(theirs) if j not in used]
    out += [(n, row, t) for (n, row), t in zip(left, rest, strict=False)]
    return sorted(out, key=lambda p: p[0])


def agree(offer: dict[str, Any], second: dict[str, Any]) -> list[str]:
    """Where the second reading differs from ours, in words."""
    out: list[str] = []
    ours = offer.get("items") or []
    theirs = [r for r in second.get("rows") or [] if isinstance(r, dict)]
    if theirs and len(theirs) != len(ours):
        out.append(f"{len(ours)} rows read, the second reading found {len(theirs)}")
    for n, row, other in _pairs(ours, theirs):
        for mine, its, label, show in (
            ("quantity", "quantity", "quantity", _qty),
            ("unit_price", "unit_price", "unit price", money),
            ("line_total", "row_total", "row total", money),
        ):
            a, b = dec(row.get(mine)), dec(other.get(its))
            if a is not None and b is not None and differ(a, b):
                out.append(f"row {n} {label}: read {show(a)}, the document says {show(b)}")
    a, b = dec(offer.get("quoted_total")), dec(second.get("grand_total"))
    if a is not None and b is not None and differ(a, b):
        out.append(f"total: read {money(a)}, the document says {money(b)}")
    cur, other_cur = (
        (offer.get("currency") or "").upper(),
        str(second.get("currency") or "").upper(),
    )
    if cur and len(other_cur) == 3 and other_cur.isalpha() and cur != other_cur:
        out.append(f"currency: read {cur}, the document says {other_cur}")
    return out[:8]


def verdict(problems: list[str], differences: list[str], second_ran: bool) -> str:
    if problems or differences:
        return CHECK
    return OK if second_ran else UNCHECKED


# ── one mail ────────────────────────────────────────────────────────


async def _sources(
    box: ReadOnlyMailbox, row: QuoteMail
) -> tuple[list[Readable], dict[str, tuple[str | None, bytes]], list[str]]:
    """The mail's quote files, prepared for reading; the mail's own text when
    it has none and looks priced."""
    readables: list[Readable] = []
    raws: dict[str, tuple[str | None, bytes]] = {}
    failures: list[str] = []
    files = [
        f
        for f in await box.attachments(row.mailbox, row.graph_message_id)
        if f[0].lower().endswith(QUOTE_FILES)
    ]
    for name, ctype, content in files[:MAX_FILES]:
        try:
            readables.append(await asyncio.to_thread(prepare, name, content, ctype))
            raws[name] = (ctype, content)
        except DocumentError as exc:
            failures.append(f"{name}: {exc}")
    if not readables:
        body = summarise_message(await box.message(row.mailbox, row.graph_message_id))["body"]
        if body and _PRICE_IN_TEXT.search(body):
            readables.append(
                Readable(
                    kind="text", media_type="text/plain", file_name=MAIL_TEXT, text=body[:60_000]
                )
            )
    return readables, raws, failures


async def read(
    row: QuoteMail,
    *,
    box: ReadOnlyMailbox,
    extractor: QuoteExtractor,
    model: llm.TextModel | None,
    settings: Settings,
) -> tuple[str, dict[str, Any] | None, str | None, float]:
    """(state, offer, error, model cost in USD) for one quote mail."""
    readables, raws, failures = await _sources(box, row)
    if not readables:
        why = "; ".join(failures) or "no quote file, and the mail's text has no prices"
        return UNREADABLE, None, why[:1000], 0.0
    offers: list[dict[str, Any]] = []
    with llm.capture() as calls:
        results = await extractor.read_all(readables)
        for readable, result in zip(readables, results, strict=True):
            if isinstance(result, NoPricesError):
                continue  # a datasheet or a covering letter
            if isinstance(result, ExtractionError):
                failures.append(f"{readable.file_name}: {result}")
                continue
            if supplier_details.is_our_quotation(readable.text):
                continue  # our own quotation, quoted back
            offer = offer_from(result, readable.file_name)
            problems = sums(offer)
            second = await second_reading(
                readable, raws.get(readable.file_name), model=model, settings=settings
            )
            differences = agree(offer, second) if second is not None else []
            offer["check"] = {
                "verdict": verdict(problems, differences, second is not None),
                "sums": problems,
                "differences": differences,
                "second_reading": second is not None,
            }
            offers.append(offer)
    cost = float(sum((c.cost_usd or 0) for c in calls))
    if not offers:
        why = "; ".join(failures) or "no prices could be read from it"
        return UNREADABLE, None, why[:1000], cost
    return READ, {"offers": offers, "failed": failures}, None, cost


def should_read(columns: dict[str, Any], *, notify: bool) -> bool:
    """A quote whose task was found, that somebody is to be told about."""
    return bool(notify and columns.get("kind") == QUOTE and columns.get("matched_item_id"))


async def read_pending(
    factory: async_sessionmaker[AsyncSession],
    *,
    box: ReadOnlyMailbox,
    extractor: QuoteExtractor,
    model: llm.TextModel | None,
    settings: Settings,
    limit: int = PER_ROUND,
) -> int:
    """Read the quotes waiting to be read, a few at a time, oldest first.
    Each is committed on its own: a slow one does not hold the rest."""
    done = 0
    try:
        async with factory() as session:
            ids = list(
                (
                    await session.scalars(
                        select(QuoteMail.id)
                        .where(
                            QuoteMail.offer_state == PENDING,
                            QuoteMail.created_at >= datetime.now(UTC) - GIVE_UP_AFTER,
                        )
                        .order_by(QuoteMail.received_at.asc().nulls_last())
                        .limit(limit)
                    )
                ).all()
            )
    except ProgrammingError:
        return 0
    for mail_id in ids:
        async with factory() as session:
            row = await session.get(QuoteMail, mail_id)
            if row is None or row.offer_state != PENDING:
                continue
            try:
                state, offer, error, cost = await read(
                    row, box=box, extractor=extractor, model=model, settings=settings
                )
            except Exception as exc:  # noqa: BLE001 - one mail must not stop the rest
                logger.exception("quote watch: reading the quote %s failed", mail_id)
                state, offer, error, cost = UNREADABLE, None, f"{exc}"[:1000] or "failed", 0.0
            row.offer_state, row.offer, row.offer_error = state, offer, error
            row.offer_read_at = datetime.now(UTC)
            row.model_cost_usd = (row.model_cost_usd or _ZERO) + Decimal(str(round(cost, 6)))
            await session.commit()
            done += 1
            logger.info(
                "quote watch: quote %s from %s read: %s%s",
                mail_id,
                row.supplier,
                state,
                f" ({error})" if error else "",
            )
    return done
