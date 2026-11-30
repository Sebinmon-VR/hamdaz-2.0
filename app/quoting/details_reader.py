"""Who the supplier is, read off their own quotation by a strong model.

The pattern reader in ``app/comparison/supplier_details.py`` finds what is
labelled — "TRN:", "IBAN:", an email — and misses or mistakes the rest: an
address split over three lines, a contact signed at the foot, our own address
in the "to" block taken for theirs. The user asked (30 Nov 2026) for a strong
model on the details alone, so Claude reads the supplier's PDF and their
emails, fills every field, and quotes the text it read each one from. Haiku
5.5 by default — it matched Opus on three real quotations at a thirtieth of
the cost — and SUPPLIER_DETAILS_MODEL takes Opus for a harder document.

**What it says is checked before anybody sees it.** An IBAN must pass its
check digits, a SWIFT code must have the shape of one, an email must be an
address, and nothing of ours — our name, address, TRN, domain — is ever the
supplier's. A value that fails is dropped, not offered. What survives is
offered beside its field to apply, exactly as the pattern reader's
suggestions were; nothing is written over details somebody confirmed.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Any, Final

from app.comparison import supplier_details
from app.comparison.documents import prepare
from app.comparison.supplier_details import LABELS, OUR_ADDRESS, OWN_COMPANY, SUPPLIER_TYPES
from app.core import llm
from app.core.config import Settings
from app.models.comparison import SupplierQuote
from app.models.quoting import DocumentKind, QuoteRequest

logger = logging.getLogger("hamdaz.quoting.details")

_SEEN_TYPES: Final = ("application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp")
_MAX_BYTES: Final = 12 * 1024 * 1024
#: Ours, in every form a supplier prints it. A value carrying one is ours.
_OURS: Final = tuple(OWN_COMPANY) + tuple(OUR_ADDRESS) + ("104219757200003", "hamdaz.com")
_EMAIL: Final = re.compile(r"^[\w.+-]+@[\w-]+(?:\.[\w-]+)+$")
_SWIFT: Final = re.compile(r"^[A-Z]{6}[A-Z0-9]{2}(?:[A-Z0-9]{3})?$")

_SYSTEM: Final = (
    "You read a supplier's quotation to Hamdaz and copy out who the supplier is. Hamdaz "
    "(Hamdaztech Technology Services LLC, Millennium Tower, Hamdan Street, Abu Dhabi, TRN "
    "104219757200003, hamdaz.com) is the BUYER: its name, address, TRN, phone and emails are "
    "on the document as the customer and are never the supplier's. Copy every value exactly "
    "as printed; never guess or complete one. Reply with one JSON object and nothing else."
)

_INSTRUCTIONS: Final = """
Find the company that issued this quotation (the letterhead, the footer, the "from" block,
the signature, the bank details) and fill each field below from the document and the
supplier's emails. Use "" for anything not printed. For every value you give, put the exact
text you read it from in "evidence".

- address: the supplier's full office address on one line (building, street, area, PO box)
- city, country: from the supplier's address
- contact_person, designation: the person who signed or sent the quotation for the supplier
- phone, mobile: the supplier's numbers as printed; emails: every supplier email address
- website: the supplier's website
- trade_licence_no: the commercial or trade licence number
- tax_id: the supplier's VAT / TRN / GST / tax registration number
- supplier_type: one of "OEM / manufacturer", "Distributor", "Reseller", "Service provider",
  only if the document says what they are (e.g. "authorised distributor"); else ""
- bank_name, account_name, account_number, iban, swift: the supplier's bank details
- payment_terms, currency (3-letter code), incoterm: as the quotation states them

Use exactly these keys:
{
 "details": {"address": "", "city": "", "country": "", "contact_person": "", "designation": "",
   "phone": "", "mobile": "", "emails": [], "website": "", "trade_licence_no": "",
   "tax_id": "", "supplier_type": "", "bank_name": "", "account_name": "",
   "account_number": "", "iban": "", "swift": "", "payment_terms": "", "currency": "",
   "incoterm": ""},
 "evidence": {"field name": "the exact text it was read from"}
}"""


def _ours(value: str) -> bool:
    folded = value.casefold()
    return any(word in folded for word in _OURS)


def _iban_ok(iban: str) -> bool:
    """The IBAN check digits: the first four characters moved to the end,
    letters as numbers (A = 10), the whole is 1 modulo 97."""
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{10,30}", iban):
        return False
    moved = iban[4:] + iban[:4]
    digits = "".join(str(int(c, 36)) for c in moved)
    return int(digits) % 97 == 1


def clean(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """The model's values that survive our checks, and what was dropped."""
    out: dict[str, Any] = {}
    dropped: list[str] = []
    for key in LABELS:
        value = raw.get(key)
        if key == "emails":
            emails = value if isinstance(value, list) else re.split(r"[,;\s]+", str(value or ""))
            good = []
            for email in emails:
                email = str(email).strip().lower().rstrip(".")
                if not email:
                    continue
                if _EMAIL.match(email) and not _ours(email) and email not in good:
                    good.append(email)
                elif email:
                    dropped.append(f"{LABELS[key]}: {email}")
            if good:
                out[key] = good[:10]
            continue
        text = re.sub(r"\s+", " ", str(value or "")).strip()
        # A letterhead's "Plot 78 | Sector M13 | Mussafah" is one address.
        text = re.sub(r"\s*\|\s*", ", ", text).strip(" ,")
        if not text:
            continue
        if _ours(text):
            dropped.append(f"{LABELS[key]}: ours, not the supplier's")
            continue
        if key == "iban":
            text = text.replace(" ", "").upper()
            if not _iban_ok(text):
                dropped.append(f"{LABELS[key]}: {text} fails its check digits")
                continue
        elif key == "swift":
            text = text.replace(" ", "").upper()
            if not _SWIFT.match(text):
                dropped.append(f"{LABELS[key]}: {text} isn't a SWIFT code")
                continue
        elif key == "currency":
            text = text.upper()
            if not re.fullmatch(r"[A-Z]{3}", text):
                dropped.append(f"{LABELS[key]}: {text}")
                continue
        elif key == "supplier_type" and text not in SUPPLIER_TYPES:
            continue
        elif key == "country":
            # "U. A. E.", "UAE", "Dubai, UAE": one name, as the pattern reader writes it.
            text = (
                supplier_details._country_in(text)
                or supplier_details._country_in(re.sub(r"[.\s]+", "", text))
                or text
            )
        out[key] = text
    # The model's values must fit the stored shape; a field that doesn't is dropped.
    try:
        supplier_details.SupplierDetails.model_validate(out)
    except ValueError:
        for key in list(out):
            try:
                supplier_details.SupplierDetails.model_validate({key: out[key]})
            except ValueError:
                dropped.append(f"{LABELS[key]}: too long or malformed")
                out.pop(key)
    return out, dropped


async def _file(
    request: QuoteRequest, quote: SupplierQuote, drive: Any
) -> tuple[str, str, bytes | str] | None:
    """The supplier's own document: kept on the offer, or read back from the
    task's folder. A PDF or a picture goes as it is, for the model to look at;
    a spreadsheet or a Word file goes as its text ("text/plain", the text)."""
    name, media, data = quote.file_name or "quotation", (quote.file_type or "").lower(), None
    if quote.file_bytes:
        data = quote.file_bytes
    else:
        for document in request.documents:
            if document.supplier_quote_id != quote.id or not document.drive_item_id:
                continue
            if (document.size or 0) > _MAX_BYTES:
                continue
            if drive is None or not getattr(drive, "enabled", False):
                return None
            try:
                data = await drive.download(document.drive_item_id)
            except Exception:  # noqa: BLE001 - said to the person instead
                logger.info("supplier file %s could not be read back", document.id)
                return None
            name, media = document.file_name, (document.content_type or "").lower()
            break
    if not data:
        return None
    if media in _SEEN_TYPES:
        return name, media, data
    try:
        readable = prepare(name, data, media or None, ocr=False)
    except Exception:  # noqa: BLE001 - a file we can't open is no file
        logger.info("supplier file %s could not be opened for its text", name)
        return None
    if readable.kind == "text" and readable.text:
        return name, "text/plain", readable.text[:60000]
    if readable.data and readable.media_type in _SEEN_TYPES:
        return name, readable.media_type, readable.data
    return None


def _emails(request: QuoteRequest, quote: SupplierQuote, alone: bool) -> list[str]:
    """The supplier's own emails on the quote, as text: their signatures name them."""
    known = supplier_details.stored(quote.details).model_dump()
    out = []
    for document in request.documents:
        if str(document.kind) != DocumentKind.SUPPLIER_EMAIL:
            continue
        email = (document.extracted or {}).get("email") or {}
        if not supplier_details.belongs_to(email, quote.supplier_name, known, alone):
            continue
        sender = email.get("from") or {}
        out.append(
            f"From: {sender.get('name') or ''} <{sender.get('address') or ''}>\n"
            f"Subject: {email.get('subject') or ''}\n{str(email.get('body') or '')[:6000]}"
        )
    return out[:3]


async def read(
    request: QuoteRequest,
    quote: SupplierQuote,
    *,
    model: llm.TextModel | None,
    settings: Settings,
    drive: Any = None,
) -> dict[str, Any]:
    """The model's reading, checked, in the shape ``detail_suggestions`` keeps:
    field values, plus ``_read_by``, ``_read_at``, ``_evidence`` and
    ``_dropped``. Raises ``ValueError`` with a sentence for the person when
    there is nothing to read or nobody to read it."""
    if model is None or not getattr(model, "can_see", False):
        raise ValueError("No Claude key is configured on this server.")
    alone = request.comparison is not None and len(request.comparison.quotes) == 1
    found = await _file(request, quote, drive)
    emails = _emails(request, quote, alone)
    if found is None and not emails:
        raise ValueError(
            "This supplier's quotation file can't be opened here, and there's no email from "
            "them, so there's nothing to read the details from."
        )
    text = [_INSTRUCTIONS, f"\nSUPPLIER AS NAMED ON OUR QUOTE: {quote.supplier_name}"]
    files: list[tuple[str, str, bytes]] = []
    if found is None:
        text.append("\nNo quotation file is attached; read the supplier's emails below.")
    elif found[1] == "text/plain":
        text.append(f"\nTHE SUPPLIER'S QUOTATION ({found[0]}), AS TEXT:\n{found[2]}")
    else:
        files = [found]
    if emails:
        text.append("\nTHE SUPPLIER'S EMAILS:\n" + "\n---\n".join(emails))
    answer = await model.look(
        system=_SYSTEM,
        text="\n".join(text),
        files=files,
        claude_model=settings.supplier_details_model,
        max_tokens=8000,
        label=f"Supplier details · {quote.supplier_name}",
        timeout_seconds=settings.quote_check_timeout_seconds,
    )
    if answer is None:
        raise ValueError("The model didn't answer this time. Try again in a minute.")
    raw = answer.payload.get("details") if isinstance(answer.payload.get("details"), dict) else {}
    values, dropped = clean(raw)
    evidence = {
        key: str(text)[:300]
        for key, text in (answer.payload.get("evidence") or {}).items()
        if key in values and text
    } if isinstance(answer.payload.get("evidence"), dict) else {}
    return {
        **values,
        "_read_by": answer.who,
        "_read_at": datetime.now(UTC).isoformat(),
        "_from": found[0] if found else "the supplier's emails",
        "_evidence": evidence,
        "_dropped": dropped[:20],
    }
