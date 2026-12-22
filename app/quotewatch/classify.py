"""Is this mail a supplier's quote? Rules first, Haiku only for what they leave.

Read from the presales inboxes, 2026-12-21: supplier replies come in the
team's own RFQ threads ("RE: RFP – Cable Tie … / 4346", "Re: RFQ -9270-Megger"),
and a quote nearly always says so somewhere — a file called "QUO-2026-00410",
"QTN 2686", "mouser_quote_…", a subject "[Quotation 02-22245/2026]" or
"Techno-Commercial Offer", or a line "please find attached our quotation".
The rest of an inbox is newsletters, auto-replies, recalls, regrets and
questions.

The order:

1. **Automatic** mail — out of office, recalls, bounces, read receipts — is
   set aside by its subject.
2. **Not about an RFQ** — no RFQ or quote word in the subject, no quote-like
   file, no quoting line in the message — is set aside without the model.
3. **A quote** by its files, its subject or its own words (not the quoted
   history underneath, which is our own RFQ).
4. **A regret** ("regret to quote", "not our product") when nothing says quote.
5. Whatever is left is an answer in an RFQ thread that the rules cannot
   name: Haiku reads the top of it and says quote, regret, question, reply
   or other, or, with the model off, it stays a "reply" and nobody is told.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final

from app.agents.model import AgentModel, Spent
from app.enquiries.claude import LLMError

logger = logging.getLogger("hamdaz.quotewatch.classify")

QUOTE: Final = "quote"
REGRET: Final = "regret"
QUESTION: Final = "question"
REPLY: Final = "reply"
AUTOMATIC: Final = "automatic"
NOT_RFQ: Final = "not_rfq"
#: What a mail can be. Only a quote is sent on.
KINDS: Final = (QUOTE, REGRET, QUESTION, REPLY, AUTOMATIC, NOT_RFQ)

#: Our own addresses: mail from these is the team talking, not a supplier.
OWN_DOMAINS: Final = ("hamdaz.com", "hamdaztech.com")

_AUTOMATIC_SUBJECT: Final = re.compile(
    r"^\s*(automatic reply|auto(matic)?[- ]?reply|auto:|out of (the )?office|ooo\b|"
    r"undeliverable|delivery status notification|delivery has failed|"
    r"recall:|message recall|read:|not read:|accepted:|declined:|tentative:|"
    r"returned mail|mail delivery (failed|subsystem))",
    re.I,
)
_AUTOMATIC_SENDER: Final = re.compile(
    r"^(postmaster|mailer-daemon|no-?reply|do-?not-?reply|noreply)@|"
    r"@(teams\.mail\.microsoft|microsoft\.com|email\.teams\.microsoft\.com)$",
    re.I,
)

#: The subject is about an RFQ or a price at all.
_RFQ_WORDS: Final = re.compile(
    r"\b(rf[qpit]|enquiry|inquiry|request for (quotation|quote|proposal|price)|"
    r"quotation|quote|qtn|offer|proforma|price|pricing|tender)\b",
    re.I,
)
#: Our own request's words, taken out before the subject is asked whether the
#: supplier is quoting ("RE: Request for Quotation – …" is our subject).
_OUR_REQUEST: Final = re.compile(
    r"\b(request for (quotation|quote|proposal|price)|quote request|price request|"
    r"rf[qpit])\b",
    re.I,
)
#: The supplier saying, in the subject, that this is their quote.
_QUOTE_SUBJECT: Final = re.compile(
    r"\b(quotation|qtn|techno[- ]?commercial offer|commercial offer|price offer|"
    r"our (best )?offer|best price|proforma|quote\s*(no\.?|#|:)?\s*[A-Z]{0,4}\d)",
    re.I,
)
#: A quote number in the subject: "Quote Q2BA652", "[Quotation 02-22245/2026]".
_QUOTE_NUMBER_SUBJECT: Final = re.compile(
    r"\b(quotation|qtn|quote)\s*(no\.?|#|:|ref\.?)?\s*[A-Z]{0,5}[-_ ]?\d", re.I
)
#: Our purchase order, in the subject: the mail is after the sale's buying.
_ORDER_SIDE: Final = re.compile(
    r"\b(l?po|p\.o\.|purchase\s+order)\b\s*(no\.?|#|:|-)?\s*[A-Z]*[-/]?\d", re.I
)
#: A reply, or a mail about one of our requests: the thread a quote comes in.
_REPLY: Final = re.compile(r"^\s*((re|fw|fwd|aw|sv|antw)\s*:\s*)+", re.I)
_ENQUIRY: Final = re.compile(r"\b(enquiry|inquiry|rf[qpit])\b", re.I)
#: A file that is a quote by its name. "Unpriced Schedule" is not a price.
_QUOTE_FILE: Final = re.compile(
    r"(quot|qtn|offer|proforma|pro[- ]forma|(^|[^a-z])price|estimate|"
    r"(^|[^a-z])(qt|quo|q)[\s_-]*\d|(^|[^a-z])qt[\s_-])",
    re.I,
)
#: A file that is something else, even when sent in answer to an RFQ.
_NOT_A_QUOTE_FILE: Final = re.compile(
    r"(datasheet|data[\s_-]sheet|techdata|(^|[^a-z])ds([^a-z]|$)|declaration|"
    r"(^|[^a-z])doc([^a-z]|$)|conformity|brochure|catalog|catalogue|manual|certificate|"
    r"(^|[^a-z])cert([^a-z]|$)|profile|(^|[^a-z])spec|drawing|"
    r"\.(png|jpe?g|gif)$|^image\d*\.)",
    re.I,
)
#: The supplier's own words, above the quoted history.
_QUOTE_WORDS: Final = re.compile(
    r"(please|kindly|pls)\s+(find|see)\s+(the\s+)?(attached|enclosed|below|herewith)"
    r"[^.\n]{0,60}\b(quot|offer|price|proposal|proforma)|"
    r"\b(attached|enclosed)\s+(is|are|please find)?\s*(our|the)\s+(best\s+)?(quot|offer|price)|"
    r"\bour\s+(best|lowest|final|revised)?\s*(quot|offer|price)\w*\s+(is|for|as)\b|"
    r"\bhere\s+is\s+(our|the)\s+(quot|offer|price)",
    re.I,
)
_PRICE_TERMS: Final = re.compile(
    r"\b(unit\s+price|total\s+(price|amount)|price\s+validity|validity\s*:|"
    r"lead\s*time\s*:|delivery\s*(time|period)?\s*:|ex[- ]?stock|incoterms?|"
    r"(aed|usd|eur|gbp)\s*[\d,]+(\.\d+)?)",
    re.I,
)
_REGRET: Final = re.compile(
    r"\b(regret(fully)?|unable\s+to\s+(quote|offer|supply|support|participate)|"
    r"not\s+able\s+to\s+(quote|offer|supply|support)|can\s*not\s+(quote|offer|supply)|"
    r"can'?t\s+(quote|offer|supply)|do\s+not\s+(deal|stock|supply|carry|offer)|"
    r"don'?t\s+(deal|stock|supply|carry|offer)|not\s+(in\s+)?our\s+(scope|range|portfolio)|"
    r"decline\s+to\s+quote|no\s+quote|not\s+quoting|out\s+of\s+our\s+scope|discontinued)\b",
    re.I,
)
#: Where the quoted history starts in a reply.
_HISTORY: Final = re.compile(
    r"^\s*(from:\s|sent:\s|-{2,}\s*original message|_{5,}|on .{6,80} wrote:|"
    r"de\s*:\s|von\s*:\s)",
    re.I | re.M,
)

#: A quote number in a subject, a file name or the message.
_REF_IN_TEXT: Final = re.compile(
    r"\b(?:quotation|quote|qtn|qt|quo|offer|proforma|ref(?:erence)?)\b\.?\s*"
    r"(?:no\.?|number|#|:)?\s*#?\s*([A-Z]{0,5}[-_ ]?\d[\w/-]{3,30})",
    re.I,
)
_REF_IN_FILE: Final = re.compile(
    r"(?:^|[^a-z])((?:quo|qtn|qt|q)[-_ ]*[A-Z]{0,5}[-_ ]?\d[\w-]{2,30})", re.I
)


@dataclass
class Reading:
    kind: str
    decided_by: str
    reason: str
    confidence: float
    supplier: str | None = None
    quote_ref: str | None = None
    model_cost_usd: Decimal = Decimal(0)
    error: str | None = None

    @property
    def is_quote(self) -> bool:
        return self.kind == QUOTE


def is_own(sender_email: str | None) -> bool:
    domain = (sender_email or "").rpartition("@")[2].lower()
    return any(domain == d or domain.endswith(f".{d}") for d in OWN_DOMAINS)


def own_part(body: str | None) -> str:
    """The supplier's own words: the message above the quoted history."""
    text_value = body or ""
    found = _HISTORY.search(text_value)
    return (text_value[: found.start()] if found else text_value).strip()


#: A company's legal ending, as a signature writes it.
_LEGAL: Final = re.compile(
    r"(\bL\.?\s?L\.?\s?C\b|\bFZ[- ]?LLC\b|\bFZE\b|\bFZCO\b|\bDMCC\b|\bW\.?L\.?L\b|\bLtd\b\.?|"
    r"\bLimited\b|\bInc\b\.?|\bGmbH\b|\bB\.V\b\.?|\bPvt\b|\bS\.?A\.?R\.?L\b|\bEst\b\.?|"
    r"\bEstablishment\b|\bTrading\b|\bCo\.)",
    re.I,
)
_NOT_A_COMPANY_LINE: Final = re.compile(
    r"(@|https?:|www\.|hamdaz|p\.?\s?o\.?\s?box|\btel\b|\bmob|\bphone|\bfax\b|\+\d|"
    r"^(dear|hi|hello|regards|thanks|thank you)\b|confidential|disclaimer|intended|"
    # A tagline, not the sender: "Sole Authorised Distributors of RS Components Ltd".
    r"distributors?\b|dealers?\b|authori[sz]ed|partners? (of|for)|member of|certified)",
    re.I,
)


def company_in(body: str | None) -> str | None:
    """The supplier's company as their signature names it ("Zener Equipment And
    Spare Parts Trading LLC"): a short line with a legal ending, in the
    supplier's own part of the mail. None when there is no such line."""
    lines = [ln.strip(" \t*|-–,;") for ln in own_part(body).splitlines()]
    found = [
        ln for ln in lines
        if 4 <= len(ln) <= 70 and _LEGAL.search(ln) and not _NOT_A_COMPANY_LINE.search(ln)
        and sum(c.isdigit() for c in ln) <= 3
    ]
    # The signature is at the end of their part.
    return found[-1] if found else None


def supplier_from(sender_name: str | None, sender_email: str | None) -> str | None:
    """The supplier when no signature names it: their address's domain
    ("symbolnetwork.com"), which anybody can place."""
    domain = (sender_email or "").rpartition("@")[2].lower()
    return domain or sender_name


def quote_ref(subject: str | None, attachments: list[str], body: str) -> str | None:
    """The supplier's quote number, when a file name or the mail gives one."""
    for name in attachments:
        if _NOT_A_QUOTE_FILE.search(name):
            continue
        stem = name.rsplit(".", 1)[0]
        if found := _REF_IN_FILE.search(stem):
            return found.group(1).strip(" -_")[:120]
    for source in (_OUR_REQUEST.sub(" ", subject or ""), body[:1500]):
        if found := _REF_IN_TEXT.search(source):
            return found.group(1).strip(" -_")[:120]
    return None


def _quote_files(attachments: list[str]) -> list[str]:
    return [n for n in attachments if _QUOTE_FILE.search(n) and not _NOT_A_QUOTE_FILE.search(n)]


def by_rules(
    *, subject: str | None, body: str | None, attachments: list[str],
    sender_email: str | None, sender_name: str | None,
) -> Reading | None:
    """The kind when the rules are sure, else None (for the model)."""
    s = subject or ""
    top = own_part(body)
    supplier = company_in(body) or supplier_from(sender_name, sender_email)

    def reading(kind: str, reason: str, confidence: float) -> Reading:
        return Reading(
            kind=kind, decided_by="rules", reason=reason, confidence=confidence,
            supplier=supplier,
            quote_ref=quote_ref(s, attachments, top) if kind == QUOTE else None,
        )

    if _AUTOMATIC_SUBJECT.search(s) or _AUTOMATIC_SENDER.search(sender_email or ""):
        return reading(AUTOMATIC, "an automatic message (out of office, recall, bounce)", 0.95)

    files = _quote_files(attachments)
    supplier_subject = _OUR_REQUEST.sub(" ", s)
    numbered = bool(_QUOTE_NUMBER_SUBJECT.search(supplier_subject))
    # In a thread about one of our requests: a reply, or our RFQ or enquiry
    # words in the subject. A newsletter's "best price" is not in one.
    in_thread = bool(_REPLY.match(s) or _ENQUIRY.search(s) or _OUR_REQUEST.search(s))

    # After the order: a proforma or confirmation for one of our POs is the
    # buying side, not a quote for a task ("Hamdaz PO-HTS-2026/PO-00413").
    if _ORDER_SIDE.search(s) and not _ENQUIRY.search(s):
        return reading(REPLY, "about one of our purchase orders, not a quote", 0.85)

    if not in_thread:
        if numbered:
            return reading(QUOTE, "the subject carries their quote number", 0.9)
        if files or _RFQ_WORDS.search(s):
            return None
        return reading(NOT_RFQ, "not in an RFQ thread and nothing says quote", 0.9)

    if files:
        return reading(QUOTE, f"a quote file: {files[0]}", 0.92)
    if numbered or _QUOTE_SUBJECT.search(supplier_subject):
        return reading(QUOTE, "the subject says it is their quotation or offer", 0.9)
    if _QUOTE_WORDS.search(top):
        return reading(QUOTE, "the message says the quote is attached or below", 0.88)
    if _REGRET.search(top) or _REGRET.search(supplier_subject):
        return reading(REGRET, "the supplier regrets or does not supply it", 0.85)
    return None


SYSTEM: Final = """You sort emails that suppliers send to a presales team at
an IT and industrial supply company in the UAE. The team emails suppliers
requests for quotation (RFQs) and the suppliers answer.

Say what this email is:
- quote: the supplier gives prices (in a file or in the message) for what was asked,
  including a revised quote.
- regret: the supplier will not quote, does not supply it, or the item is discontinued.
- question: the supplier asks something before they can quote (quantity, model, specs).
- reply: any other answer about the RFQ (acknowledgement, datasheets only, lead-time note
  with no price, "we will revert").
- other: not about an RFQ at all (marketing, introduction, newsletter, invoice, payment).

Also give the supplier's company name (from the signature or the address) and the
supplier's own quote number if the email or a file name shows it, else an empty string."""

SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind", "supplier", "quote_ref", "confidence", "reason"],
    "properties": {
        "kind": {"type": "string", "enum": ["quote", "regret", "question", "reply", "other"]},
        "supplier": {"type": "string"},
        "quote_ref": {"type": "string"},
        "confidence": {"type": "number"},
        "reason": {"type": "string", "description": "Why, in under 15 words."},
    },
}


async def by_model(
    model: AgentModel, *, subject: str | None, body: str | None, attachments: list[str],
    sender_email: str | None, sender_name: str | None,
) -> Reading:
    spent = Spent()
    text_value = (
        f"From: {sender_name or ''} <{sender_email or ''}>\n"
        f"Subject: {subject or ''}\n"
        f"Attachments: {', '.join(attachments) or 'none'}\n\n"
        f"Message (the supplier's own part, quoted history removed):\n{own_part(body)[:2500]}"
    )
    answer = await model.ask(
        system=SYSTEM, content=[{"type": "text", "text": text_value}], schema=SCHEMA,
        user_key="quotewatch", spent=spent, max_tokens=2000,
    )
    kind = str(answer.get("kind") or "reply")
    return Reading(
        kind=NOT_RFQ if kind == "other" else kind if kind in KINDS else REPLY,
        decided_by="model",
        reason=f"Haiku: {str(answer.get('reason') or '')[:280]}",
        confidence=max(0.0, min(1.0, float(answer.get("confidence") or 0))),
        supplier=(
            str(answer.get("supplier") or "").strip()
            or company_in(body) or supplier_from(sender_name, sender_email) or ""
        )[:200],
        quote_ref=(str(answer.get("quote_ref") or "").strip() or None),
        model_cost_usd=spent.cost(model.model),
    )


async def classify(
    *, subject: str | None, body: str | None, attachments: list[str],
    sender_email: str | None, sender_name: str | None,
    model: AgentModel | None, use_model: bool,
) -> Reading:
    """What the mail is. Never raises: a model that fails leaves a "reply"."""
    ruled = by_rules(
        subject=subject, body=body, attachments=attachments,
        sender_email=sender_email, sender_name=sender_name,
    )
    if ruled is not None:
        return ruled
    fallback = Reading(
        kind=REPLY, decided_by="rules", confidence=0.5,
        reason="an answer in an RFQ thread the rules could not name",
        supplier=company_in(body) or supplier_from(sender_name, sender_email),
    )
    if not use_model or model is None or not model.configured:
        fallback.reason += " (the model is off)"
        return fallback
    try:
        return await by_model(
            model, subject=subject, body=body, attachments=attachments,
            sender_email=sender_email, sender_name=sender_name,
        )
    except LLMError as exc:
        logger.warning("quote watch: the model could not sort a mail: %s", exc)
        fallback.error = f"model: {exc}"[:500]
        return fallback
