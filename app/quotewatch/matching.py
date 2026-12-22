"""Which task is a supplier's quote for?

Learned from the team's own mail, 2026-12-21: the RFQ subjects carry the
tender's last four digits ("RFP – Cable Tie … / 4346", "RFQ -9270-Megger",
"RFQ.8180.CP") and sometimes the whole tender or PR number; the supplier's
reply keeps the subject. The task is nearly always the inbox owner's own:
9161 in Nasrin's inbox is 6000159161, Nasrin's task.

The funnel, surest first (the copy of the Proposals list, read only):

1. **The thread.** An earlier mail of the same conversation already matched.
2. **A whole number** in the subject — tender, PR — carried by a task.
3. **The short reference**: a task whose tender number ends in it. The inbox
   owner's task is taken; anybody else's is only a candidate.
4. **The words**, against the inbox owners' recent tasks (many titles are
   only a number, so this is the weaker way).
5. **Haiku**, when the words or a stranger's short reference leave a close
   call: it picks one of the best five, or none.

A task that has been closed still counts: quotes often arrive after it.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.model import AgentModel, Spent
from app.enquiries.claude import LLMError
from app.mailwatch.matching import (
    Candidate,
    Match,
    by_number,
    numbers_in,
    read_task,
    title_score,
    word_weights,
)
from app.models.proposal_index import ProposalIndexItem
from app.models.quotewatch import QuoteMail
from app.proposals.sharepoint import SharePointProposals
from app.quotewatch.classify import own_part

logger = logging.getLogger("hamdaz.quotewatch.match")

#: How the task was found.
THREAD: Final = "thread"
NUMBER: Final = "number"
SHORT_REF: Final = "short_ref"
WORDS: Final = "words"
MODEL: Final = "model"

FOUND: Final = "found"
UNSURE: Final = "unsure"
NOT_FOUND: Final = "not_found"

#: Title scores, as in the mail watch.
SURE: Final = 0.85
LIKELY: Final = 0.45
LEAD: Final = 0.1
#: An RFQ is quoted within weeks; the owner's tasks older than this are not looked at.
RECENT: Final = timedelta(days=150)
#: The model's pick is taken at this confidence.
MODEL_BAR: Final = 0.7

_SHORT_AFTER_RFQ: Final = re.compile(r"\bRF[QPIT]\s*[.\-–—]*\s*[.\-–—]?\s*(\d{3,5})(?!\d)", re.I)
_SHORT_AFTER_SLASH: Final = re.compile(r"/\s*(\d{3,5})(?!\d)")


def short_refs(subject: str | None) -> list[str]:
    """The team's short references in a subject: "/ 4346", "RFQ -9270", "RFQ.8180",
    "…-0000000/6732".

    After a number, a slash is the supplier's own numbering when what follows
    is a year or goes on with another slash ("02-22216/2026/R2"); a space
    after the slash ("36X8B30/ 9161") is always ours.
    """
    s = subject or ""
    found: list[str] = [m.group(1) for m in _SHORT_AFTER_RFQ.finditer(s)]
    for m in _SHORT_AFTER_SLASH.finditer(s):
        before = s[m.start() - 1] if m.start() > 0 else " "
        spaced = s[m.start() + 1 : m.start() + 2] == " "
        value = m.group(1)
        if before.isdigit() and not spaced:
            year = len(value) == 4 and 2000 <= int(value) <= 2039
            if year or s[m.end() : m.end() + 1] == "/":
                continue
        found.append(value)
    return list(dict.fromkeys(found))


def _real(number: str) -> bool:
    """Not a filler run like 0000000: a real number has three different digits."""
    return len(set(number)) >= 3


def whole_numbers(text_value: str | None) -> list[str]:
    """Tender, PR and other long numbers (6 to 10 digits)."""
    return sorted(n for n in numbers_in(text_value) if _real(n))


def _candidate(row: ProposalIndexItem, score: float, why: str) -> Candidate:
    return Candidate(
        item_id=row.item_id, title=(row.title or "").strip(), customer=row.end_user,
        assignee=row.assigned_name, status=row.effective_status or row.status,
        created_at=row.sp_created_at.isoformat() if row.sp_created_at else None,
        score=round(score, 3), why=why,
    )


def _owned(row: ProposalIndexItem, owners: set[str]) -> bool:
    return (row.assigned_email or "").lower() in owners


async def by_short_ref(session: AsyncSession, refs: list[str]) -> list[ProposalIndexItem]:
    """Tasks whose tender number (six digits or more) ends in one of ``refs``."""
    if not refs:
        return []
    conditions = [
        ProposalIndexItem.title.op("~")(f"(^|[^0-9])[0-9]{{2,}}{ref}([^0-9]|$)") for ref in refs
    ]
    rows = await session.scalars(
        select(ProposalIndexItem)
        .where(ProposalIndexItem.deleted.is_(False), or_(*conditions))
        .order_by(ProposalIndexItem.sp_created_at.desc().nulls_last())
        .limit(10)
    )
    return list(rows.all())


async def owners_recent(
    session: AsyncSession, owners: set[str], *, before: datetime | None
) -> list[ProposalIndexItem]:
    """The inbox owners' tasks from the last few months before the mail."""
    if not owners:
        return []
    query = select(ProposalIndexItem).where(
        ProposalIndexItem.deleted.is_(False),
        func.lower(ProposalIndexItem.assigned_email).in_(owners),
    )
    if before is not None:
        query = query.where(
            ProposalIndexItem.sp_created_at >= before - RECENT,
            ProposalIndexItem.sp_created_at <= before,
        )
    rows = await session.scalars(
        query.order_by(ProposalIndexItem.sp_created_at.desc().nulls_last()).limit(200)
    )
    return list(rows.all())


async def earlier_in_thread(
    session: AsyncSession, conversation_id: str | None, exclude_key: str | None
) -> QuoteMail | None:
    if not conversation_id:
        return None
    query = select(QuoteMail).where(
        QuoteMail.conversation_id == conversation_id, QuoteMail.matched_item_id.is_not(None)
    )
    if exclude_key:
        query = query.where(QuoteMail.message_key != exclude_key)
    return await session.scalar(query.order_by(QuoteMail.received_at.asc()).limit(1))


PICK_SYSTEM: Final = """A supplier emailed a presales team in answer to one of
their requests for quotation (RFQ). Decide which of the team's tasks the email
is for. Tasks are titled by the customer's tender number (e.g. 6000159161) and
usually what is being bought; the team's RFQ subjects often end with the
tender's last four digits ("/ 9161"). Pick a task only when the email clearly
belongs to it (same items, same tender number or its last digits). If none
fits, answer -1."""

PICK_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["choice", "confidence", "reason"],
    "properties": {
        "choice": {"type": "integer", "description": "The task's number, or -1 for none."},
        "confidence": {"type": "number"},
        "reason": {"type": "string", "description": "Why, in under 15 words."},
    },
}


async def model_pick(
    model: AgentModel, *, mail: str, candidates: list[Candidate]
) -> tuple[Candidate | None, float, str, float]:
    spent = Spent()
    listing = "\n".join(
        f"{i}. {c.title} | customer: {c.customer or '-'} | holder: {c.assignee or '-'} | "
        f"created: {(c.created_at or '')[:10]}"
        for i, c in enumerate(candidates)
    )
    answer = await model.ask(
        system=PICK_SYSTEM,
        content=[{"type": "text", "text": f"Email:\n{mail}\n\nTasks:\n{listing}"}],
        schema=PICK_SCHEMA, user_key="quotewatch", spent=spent, max_tokens=2000,
    )
    cost = float(spent.cost(model.model))
    choice = int(answer.get("choice", -1))
    confidence = max(0.0, min(1.0, float(answer.get("confidence") or 0)))
    reason = str(answer.get("reason") or "")[:300]
    if 0 <= choice < len(candidates):
        return candidates[choice], confidence, reason, cost
    return None, confidence, reason, cost


async def match(
    session: AsyncSession,
    *,
    subject: str | None,
    body: str | None,
    attachments: list[str],
    owners: set[str],
    conversation_id: str | None,
    received_at: datetime | None,
    message_key: str | None,
    sharepoint: SharePointProposals | None,
    model: AgentModel | None,
    use_model: bool,
    threads: dict[str, str] | None = None,
) -> tuple[Match, list[str]]:
    """The task, and the numbers read from the subject. ``owners`` are the
    team members whose inboxes it reached (lowercase). ``threads`` (a trial,
    which stores nothing) stands in for the stored rows: conversation → task."""
    numbers = whole_numbers(subject)
    shorts = [r for r in short_refs(subject) if not any(n.endswith(r) for n in numbers)]
    refs = numbers + shorts
    found: Match | None = None

    if threads is not None:
        earlier_item = threads.get(conversation_id or "")
    else:
        earlier = await earlier_in_thread(session, conversation_id, message_key)
        earlier_item = earlier.matched_item_id if earlier is not None else None
    if earlier_item:
        found = Match(
            verdict=FOUND, method=THREAD, item_id=earlier_item, score=1.0,
            reason="an earlier mail in the same thread was matched to it",
        )

    if found is None and numbers:
        rows = await by_number(session, numbers)
        if rows:
            mine = [r for r in rows if _owned(r, owners)]
            pick = (mine or rows)[0]
            found = Match(
                verdict=FOUND, method=NUMBER, item_id=pick.item_id, score=1.0,
                reason="the subject carries the task's number" + (
                    "" if mine or len(rows) == 1 else "; the newest of the tasks carrying it"
                ),
                candidates=[_candidate(r, 1.0, "same number") for r in rows[:5]],
            )

    # The quoted RFQ under the reply may carry the tender number the subject
    # lacks ("Enquiry for Barco ClickShare CX-30"). Only the inbox owners'
    # tasks: a body has many numbers, and a stranger's task is a guess.
    if found is None:
        in_body = [n for n in whole_numbers(body) if n not in numbers]
        rows = [r for r in await by_number(session, in_body) if _owned(r, owners)]
        if rows:
            found = Match(
                verdict=FOUND, method=NUMBER, item_id=rows[0].item_id, score=0.9,
                reason="the RFQ quoted in the mail carries the number of the inbox owner's task",
                candidates=[_candidate(r, 0.9, "number in the quoted RFQ") for r in rows[:5]],
            )

    strangers: list[Candidate] = []
    if found is None and shorts:
        rows = await by_short_ref(session, shorts)
        mine = [r for r in rows if _owned(r, owners)]
        if mine:
            pick = mine[0]
            found = Match(
                verdict=FOUND, method=SHORT_REF, item_id=pick.item_id, score=0.95,
                reason=f"the subject's reference {'/'.join(shorts)} is the end of the task's "
                       "tender number, and it is the inbox owner's task",
                candidates=[_candidate(r, 0.95, "same short reference") for r in mine[:5]],
            )
        else:
            strangers = [
                _candidate(r, 0.6, "same short reference, someone else's task") for r in rows[:3]
            ]

    if found is None:
        query = " ".join([_strip_reply(subject), *attachments])
        rows = await owners_recent(session, owners, before=received_at)
        weights = word_weights(query, [r.title or "" for r in rows])
        scored = sorted(
            (_candidate(r, title_score(query, r.title or "", weights), "words") for r in rows),
            key=lambda c: c.score, reverse=True,
        )
        scored = [c for c in scored if c.score > 0][:5]
        best = scored[0] if scored else None
        second = scored[1].score if len(scored) > 1 else 0.0
        candidates = (strangers + scored)[:5]
        if best and best.score >= SURE and best.score - second >= LEAD and not strangers:
            found = Match(
                verdict=FOUND, method=WORDS, item_id=best.item_id, score=best.score,
                reason=f"the subject's words are the task's ({best.score:.2f})",
                candidates=candidates,
            )
        elif candidates and (strangers or (best and best.score >= LIKELY)):
            found = Match(
                verdict=UNSURE, method=WORDS, score=best.score if best else 0.6,
                candidates=candidates, reason="close, but not certainly this task",
            )
            if use_model and model is not None and model.configured:
                mail_text = (
                    f"Subject: {subject or ''}\nAttachments: {', '.join(attachments) or 'none'}\n"
                    f"Message: {own_part(body)[:600]}"
                )
                try:
                    pick, confidence, reason, cost = await model_pick(
                        model, mail=mail_text, candidates=candidates
                    )
                    found.model_cost_usd = cost
                    if pick is not None and confidence >= MODEL_BAR:
                        found.verdict, found.method = FOUND, MODEL
                        found.item_id, found.score = pick.item_id, confidence
                        found.reason = f"Haiku: {reason}"
                    else:
                        found.reason = f"Haiku unsure: {reason}"
                except LLMError as exc:
                    found.error = f"model: {exc}"[:500]
        else:
            found = Match(
                verdict=NOT_FOUND, candidates=candidates,
                reason="no task carries its numbers, and no task of the inbox owners is like it",
            )

    if found.item_id:
        found.task = await read_task(session, sharepoint, found.item_id)
        if found.task is None:
            found.verdict, found.item_id = NOT_FOUND, None
            found.reason = "the matched task is no longer on the list"
    return found, refs


_REPLY_PREFIX: Final = re.compile(r"^\s*((re|fw|fwd|aw|sv)\s*:\s*|\[external\]\s*)+", re.I)


def _strip_reply(subject: str | None) -> str:
    return _REPLY_PREFIX.sub("", subject or "").strip()
