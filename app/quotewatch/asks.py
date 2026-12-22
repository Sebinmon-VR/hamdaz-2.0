"""In Teams: make the costing sheet from the quotes found for a task?

The user, 2026-12-22: when the agent finds the task and the quote correctly,
it checks the quote's data; with several suppliers it records them and
compares prices; and it asks in Teams, as IT Support, whether it is OK to
create the costing from this supplier and these data. On a yes it makes the
costing sheet, a DRAFT that is not sent for approval, and sends the PDF back
in Teams (``app.quotewatch.costing``).

Decided with the user the same day:

* **Asked at each new quote**, listing every quote read for the task so far,
  cheapest marked. A newer ask for the task replaces the open one.
* **The margin is always asked.** A yes without one gets "what margin?".
* **Everybody sent the quote is asked** (``delivery``): the person it is
  for and any chosen people, each in their own chat; the costing is made in
  the name of whoever says yes, and a second yes for the task is told the
  first one's draft exists (costing.py).

The reply is read by rules ("yes 1 at 15%", "2 12%", "no", "wait"); what
they don't read is left to the chat as usual.

**When the task is not certain** (the user, 2026-12-22: "if it is not sure it
can ask like do you want to create costing sheet for this, and can you
confirm the task"): the quote goes with that question (``ask_task``,
``need_task``). A "yes" takes the task suggested; a tender or PR number names
another. The quote is then matched to it ("confirmed"), its files are read,
and the usual costing question follows (``follow_up``, ``reading``).
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select, update

from app.models.quotewatch import QuoteAsk, QuoteMail
from app.models.user import User
from app.quotewatch import offers
from app.quotewatch.classify import QUOTE

if TYPE_CHECKING:
    from app.itsupport.worker import Chat, ITSupportWorker

logger = logging.getLogger("hamdaz.quotewatch.asks")

ASKED: Final = "asked"
NEED_MARGIN: Final = "need_margin"
BUILDING: Final = "building"
BUILT: Final = "built"
FAILED: Final = "failed"
DECLINED: Final = "declined"
WAITING: Final = "waiting"
REPLACED: Final = "replaced"
#: Asked which task a quote is for (it wasn't certain), and the costing.
NEED_TASK: Final = "need_task"
#: The task confirmed; the quote's files being read before the costing question.
READING: Final = "reading"
#: States still waiting on an answer.
OPEN: Final = (ASKED, NEED_MARGIN, NEED_TASK)
#: Set on a quote whose task somebody confirmed in Teams.
CONFIRMED: Final = "confirmed"
#: An ask is answered within this; after it, "yes" means something else.
ANSWER_WITHIN: Final = timedelta(days=3)
#: Above this the margin is taken for a typo and asked again.
MAX_MARGIN: Final = Decimal(80)
BASE: Final = "AED"

_ZERO: Final = Decimal(0)


def _e(value: Any) -> str:
    return html.escape(str(value or ""))


# ── the quotes for a task ───────────────────────────────────────────


def _domain(email: str | None) -> str:
    return (email or "").rpartition("@")[2].lower()


_REPLY: Final = re.compile(r"^\s*((re|fw|fwd|aw|sv)\s*:\s*)+", re.I)
_TAGGED: Final = re.compile(r"\[[^\]]*\]")
#: "QUAE00499039 for RE: RFP – …": a supplier's own number put in front.
_THEIR_NUMBER: Final = re.compile(r"^\s*[a-z]*\d[\w/-]*\s+for\s+", re.I)


def rfq_key(subject: str | None) -> str:
    """Which RFQ a quote answers, from its subject: one task can carry several
    ("RFQ.8180.CP-Belden", "RFQ.8180.CP-Moxa", "RFQ.8180.CP-HPE" are three
    lots of 6000158180), and only quotes for the same one are compared.
    "RE: FW: RFP - RS Stock Nos. / 5881 - [Quotation 02-22281/2026]" and
    "RFP - RS Stock Nos. / 5881" are the same RFQ."""
    text = _TAGGED.sub(" ", subject or "")
    for _ in range(3):
        text = _THEIR_NUMBER.sub("", _REPLY.sub("", text))
    return re.sub(r"[^a-z0-9]+", "", text.lower())


async def options_for(session, item_id: str, *, rfq: str | None = None) -> list[dict[str, Any]]:
    """The quotes read for the task (for one RFQ of it, given ``rfq``), one
    option per priced file, oldest first. A supplier who sent again counts
    once: their newest mail."""
    rows = list(
        (
            await session.scalars(
                select(QuoteMail)
                .where(
                    QuoteMail.matched_item_id == item_id,
                    QuoteMail.kind == QUOTE,
                    QuoteMail.offer_state == offers.READ,
                )
                .order_by(QuoteMail.received_at.asc().nulls_last())
            )
        ).all()
    )
    if rfq:
        rows = [row for row in rows if rfq_key(row.subject) == rfq]
    newest: dict[str, QuoteMail] = {}
    for row in rows:
        newest[_domain(row.sender_email) or str(row.id)] = row
    out: list[dict[str, Any]] = []
    for row in sorted(
        newest.values(), key=lambda r: r.received_at or datetime.min.replace(tzinfo=UTC)
    ):
        for offer in (row.offer or {}).get("offers") or []:
            check = offer.get("check") or {}
            total = offers.before_tax(offer)
            out.append(
                {
                    "n": len(out) + 1,
                    "mail_id": str(row.id),
                    "mailbox": row.mailbox,
                    "graph_message_id": row.graph_message_id,
                    "file_name": offer.get("file_name"),
                    "supplier": (
                        offer.get("supplier_name") or row.supplier or _domain(row.sender_email)
                    )[:200],
                    "sender_email": row.sender_email,
                    "currency": (offer.get("currency") or "").upper() or None,
                    "before_tax": str(total) if total is not None else None,
                    "tax": str(offers.dec(offer.get("tax")) or "") or None,
                    "rows": len(offer.get("items") or []),
                    "verdict": check.get("verdict") or offers.UNCHECKED,
                    "problems": [*(check.get("sums") or []), *(check.get("differences") or [])][:4],
                    "second_reading": bool(check.get("second_reading")),
                    "received_at": row.received_at.isoformat() if row.received_at else None,
                    "web_link": row.web_link,
                }
            )
    return out


async def in_base(options: list[dict[str, Any]], zoho: Any) -> None:
    """Each option's before-tax total in AED at Zoho's rate, for comparing.
    An option whose currency Zoho can't price is compared with nobody."""
    from app.quoting.fx import zoho_rate

    rates: dict[str, Decimal | None] = {BASE: Decimal(1)}
    for option in options:
        cur, total = option.get("currency") or BASE, offers.dec(option.get("before_tax"))
        if total is None:
            continue
        if cur not in rates:
            try:
                rates[cur] = (
                    await zoho_rate(zoho, quote_currency=cur, supplier_currency=BASE)
                ).rate
            except Exception as exc:  # noqa: BLE001 - shown in its own currency instead
                logger.info("quote watch: no Zoho rate for %s: %s", cur, exc)
                rates[cur] = None
        if rates[cur] is not None:
            option["in_base"] = str((total * rates[cur]).quantize(Decimal("0.01")))


def cheapest(options: list[dict[str, Any]]) -> int | None:
    """The option to propose: the cheapest of those that read cleanly, else
    the cheapest; by the AED figure, or within one currency when that's all."""

    def figure(o: dict[str, Any]) -> Decimal | None:
        return offers.dec(o.get("in_base")) or (
            offers.dec(o.get("before_tax"))
            if len({x.get("currency") for x in options}) == 1
            else None
        )

    priced = [o for o in options if figure(o) is not None]
    clean = [o for o in priced if o["verdict"] != offers.CHECK] or priced
    if not clean:
        return options[0]["n"] if len(options) == 1 else None
    return min(clean, key=lambda o: figure(o))["n"]


# ── the message ─────────────────────────────────────────────────────


def _total_text(option: dict[str, Any]) -> str:
    cur = option.get("currency") or ""
    total = offers.dec(option.get("before_tax"))
    if total is None:
        return "no total read"
    text = f"{cur} {offers.money(total)}".strip()
    aed = offers.dec(option.get("in_base"))
    if aed is not None and cur and cur != BASE:
        text += f" (≈ {BASE} {offers.money(aed)})"
    return text + " before VAT"


def _check_text(option: dict[str, Any]) -> str:
    if option["verdict"] == offers.OK:
        return f"✅ checked: a second reading agrees, all {option['rows']} rows"
    if option["verdict"] == offers.UNCHECKED:
        return "☑️ the sums add up (no second reading this time)"
    return "⚠️ " + _e("; ".join(option["problems"][:3]))


def option_lines(options: list[dict[str, Any]], proposed: int | None) -> list[str]:
    lines = []
    for o in options:
        mark = " · <b>cheapest</b>" if o["n"] == proposed and len(options) > 1 else ""
        rows = f"{o['rows']} row{'s' if o['rows'] != 1 else ''}"
        lines.append(
            f"{o['n']}. <b>{_e(o['supplier'])}</b> · {_e(_total_text(o))} · {rows}{mark}"
            f"<br>&nbsp;&nbsp;&nbsp;{_check_text(o)}"
        )
    return lines


def question(options: list[dict[str, Any]], proposed: int | None) -> str:
    if proposed is not None:
        pick = options[proposed - 1]
        what = (
            f"from <b>{proposed} ({_e(pick['supplier'])})</b>"
            if len(options) > 1
            else f"from <b>{_e(pick['supplier'])}</b>'s quote"
        )
        example = f"yes {proposed} at 15%" if len(options) > 1 else "yes 15%"
    else:
        what, example = "from one of these", "yes 1 at 15%"
    return (
        f"➜ Shall I make the costing sheet {what}? Reply <b>{example}</b> with your "
        "margin, or <b>no</b>. It stays a draft: nothing goes for approval."
    )


# ── asking ──────────────────────────────────────────────────────────


def prices_block(
    options: list[dict[str, Any]], proposed: int | None, *, others: int = 0
) -> list[str]:
    """The prices part of the message: the quotes for this RFQ, checked and
    compared, and the question."""
    count = len(options)
    lines = [
        f"<b>{'Quotes for this RFQ so far' if count > 1 else 'Prices I read from it'}</b>",
        *option_lines(options, proposed),
    ]
    if others:
        lines.append(
            f"<i>{others} quote{'s' if others != 1 else ''} for other RFQs of this task "
            "not compared.</i>"
        )
    return [*lines, "", question(options, proposed)]


async def ask(
    w: ITSupportWorker,
    row: QuoteMail,
    *,
    target: str,
    names: dict[str, str],
    waiting: int = 0,
    owner_told: bool = False,
    owner_left_out: bool = False,
    again: bool = False,
) -> bool:
    """Send the quote's message with the costing question, and keep the ask.
    False when there is nothing to offer (the caller sends the plain notice).
    ``again``: they were sent this quote already (its task just confirmed)."""
    from app.quotewatch import teams

    assert w._factory is not None
    rfq = rfq_key(row.subject)
    async with w._factory() as session:
        options = await options_for(session, row.matched_item_id or "", rfq=rfq or None)
        every = await options_for(session, row.matched_item_id or "") if rfq else options
    if not options:
        return False
    zoho = getattr(getattr(w._app, "state", None), "zoho", None)
    if zoho is not None:
        await in_base(options, zoho)
    proposed = cheapest(options)
    count = len(options)
    body = teams.message(
        row,
        names=names,
        to=target,
        prices=prices_block(options, proposed, others=len(every) - count),
        waiting=waiting,
        asking=True,
        owner_told=owner_told,
        owner_left_out=owner_left_out,
        again=again,
    )
    email, _ = teams.recipient(row, names=names)
    chat_id = await teams._chat_id(w, target)
    sent = await w._graph.send(chat_id, body)
    async with w._factory() as session:
        await session.execute(
            update(QuoteAsk)
            .where(
                QuoteAsk.item_id == row.matched_item_id,
                # Each person's own question: Haleema's is not replaced by
                # the copy a chosen person is sent.
                QuoteAsk.asked_to == target.lower(),
                QuoteAsk.state.in_((*OPEN, WAITING)),
            )
            .values(state=REPLACED)
        )
        # An older question they never answered (the queue moved on after
        # teams.HOLD) waits for that task's next quote; a "yes" now is this one's.
        await session.execute(
            update(QuoteAsk)
            .where(QuoteAsk.asked_to == target.lower(), QuoteAsk.state.in_(OPEN))
            .values(state=WAITING)
        )
        session.add(
            QuoteAsk(
                item_id=row.matched_item_id,
                task=row.task,
                asked_to=target.lower(),
                owner_email=email or None,
                chat_id=chat_id,
                teams_message_id=str(sent.get("id") or "") or None,
                options=options,
                proposed=proposed,
            )
        )
        await session.commit()
    logger.info(
        "quote watch: asked %s about a costing for %s (%d quote(s))",
        target,
        row.matched_item_id,
        count,
    )
    return True


# ── the task not certain: ask it with the costing ──────────────────


def suggested(row: QuoteMail) -> dict[str, Any] | None:
    """The task the quote is most like, when there is one to name."""
    return next(iter(row.candidates or []), None) or None


def task_question(suggestion: dict[str, Any] | None) -> str:
    """The question sent with a quote whose task is not certain."""
    if suggestion:
        return (
            "➜ Do you want a costing sheet from this quote? Confirm its task first: reply "
            "<b>yes</b> if it is that one, or send the task's tender or PR number. Or <b>no</b>."
        )
    return (
        "➜ Do you want a costing sheet from this quote? Tell me its task: send the task's "
        "tender or PR number. Or <b>no</b>."
    )


async def ask_task(
    w: ITSupportWorker,
    row: QuoteMail,
    *,
    target: str,
    names: dict[str, str],
    waiting: int = 0,
    owner_told: bool = False,
    owner_left_out: bool = False,
) -> bool:
    """Send a quote whose task is not certain, asking for the task and
    whether to make the costing; keep the ask (``need_task``)."""
    from app.quotewatch import teams

    assert w._factory is not None
    suggestion = suggested(row)
    body = teams.message(
        row,
        names=names,
        to=target,
        waiting=waiting,
        asking=True,
        owner_told=owner_told,
        owner_left_out=owner_left_out,
        task_question=task_question(suggestion),
    )
    email, _ = teams.recipient(row, names=names)
    chat_id = await teams._chat_id(w, target)
    sent = await w._graph.send(chat_id, body)
    async with w._factory() as session:
        # As ask(): an older question they left waits; a "yes" now is this one's.
        await session.execute(
            update(QuoteAsk)
            .where(QuoteAsk.asked_to == target.lower(), QuoteAsk.state.in_(OPEN))
            .values(state=WAITING)
        )
        session.add(
            QuoteAsk(
                item_id="",
                task=None,
                asked_to=target.lower(),
                owner_email=email or None,
                chat_id=chat_id,
                teams_message_id=str(sent.get("id") or "") or None,
                options=[],
                state=NEED_TASK,
                # The quote it is about, and the task a plain "yes" takes.
                result={
                    "mail": str(row.id),
                    "suggested": (suggestion or {}).get("item_id"),
                    "suggested_title": (suggestion or {}).get("title"),
                },
            )
        )
        await session.commit()
    logger.info("quote watch: asked %s which task the quote %s is for", target, row.id)
    return True


# ── the answer ──────────────────────────────────────────────────────


@dataclass(slots=True)
class Reply:
    kind: str  # yes, no, wait, unclear
    option: int | None = None
    margin: Decimal | None = None


_NO: Final = re.compile(
    r"^\s*(no|nope|nah|don'?t|do\s+not|skip|cancel|leave\s+it|not\s+now|stop)\b", re.I
)
_WAIT: Final = re.compile(r"\b(wait|later|hold\s+on|hold\s+it|next)\b", re.I)
_QUESTION: Final = re.compile(r"^\s*(what|why|how|which|who|when|where|is|are|does|did)\b", re.I)
_YES: Final = re.compile(
    r"\b(yes|yeah|yep|yup|sure|ok(ay)?|go(\s+ahead)?|proceed|make\s+it|create|do\s+it|"
    r"confirm(ed)?|fine|correct|please|pls)\b",
    re.I,
)
_MARGIN: Final = (
    re.compile(r"(\d{1,2}(?:\.\d{1,2})?)\s*%"),
    re.compile(r"\bmargin\s*(?:of|at|is|=|:)?\s*(\d{1,2}(?:\.\d{1,2})?)\b", re.I),
    re.compile(r"\bat\s+(\d{1,2}(?:\.\d{1,2})?)\b", re.I),
)
_OPTION: Final = re.compile(r"\b(?:option|no\.?|number|#|supplier)\s*(\d{1,2})\b", re.I)
_NUMBER: Final = re.compile(r"(?<![\d.])(\d{1,2}(?:\.\d{1,2})?)(?![\d.%])")


def _named(words: str, options: list[dict[str, Any]]) -> int | None:
    """An option named by its supplier ("kempston"), when only one fits."""
    low = words.lower()
    hits = {
        o["n"]
        for o in options
        for w in re.findall(r"[a-z]{4,}", (o["supplier"] or "").lower())
        if w
        not in {
            "trading",
            "general",
            "company",
            "group",
            "llc",
            "middle",
            "east",
            "international",
            "solutions",
            "technologies",
            "services",
        }
        and re.search(rf"\b{re.escape(w)}\b", low)
    }
    return next(iter(hits)) if len(hits) == 1 else None


def read_reply(words: str, *, options: list[dict[str, Any]], state: str) -> Reply:
    """What the answer says: yes or no, which quote, what margin. Rules only."""
    text = words.strip()
    if not text:
        return Reply("unclear")
    # A question about the quotes ("is 2 cheaper?", "what's 15% of it?") is
    # the chat's to answer, not a yes.
    if _QUESTION.search(text) or (text.endswith("?") and not _YES.search(text)):
        return Reply("unclear")
    if _NO.search(text):
        return Reply("no")
    if _WAIT.search(text) and not _YES.search(text):
        return Reply("wait")
    count = len(options)
    margin: Decimal | None = None
    rest = text
    for pattern in _MARGIN:
        if (found := pattern.search(rest)) is not None:
            margin = Decimal(found.group(1))
            rest = rest[: found.start()] + " " + rest[found.end() :]
            break
    option: int | None = None
    if (found := _OPTION.search(rest)) is not None:
        option = int(found.group(1))
        rest = rest[: found.start()] + " " + rest[found.end() :]
    # A bare number: a quote's number when it can be one ("2", "yes 1"), else
    # the margin ("12", "yes 2 12"). Asked for the margin, a number is one.
    for number in (Decimal(n) for n in _NUMBER.findall(rest)):
        whole = number == number.to_integral()
        if (
            option is None
            and whole
            and 1 <= number <= count
            and state != NEED_MARGIN
            and (count > 1 or number == 1)
        ):
            option = int(number)
        elif margin is None:
            margin = number
    if option is None:
        option = _named(text, options)
    if option is not None and not 1 <= option <= count:
        option = None
    said_yes = bool(_YES.search(text))
    if said_yes or option is not None or margin is not None:
        return Reply("yes", option, margin)
    return Reply("unclear")


def referenced(batch: list[dict[str, Any]]) -> set[str]:
    """The Teams messages they replied to (Teams' "Reply" on a message)."""
    return {
        str(a.get("id"))
        for m in batch
        for a in (m.get("attachments") or [])
        if a.get("contentType") == "messageReference" and a.get("id")
    }


async def open_ask(w: ITSupportWorker, email: str, batch: list[dict[str, Any]]) -> QuoteAsk | None:
    """The ask their message answers: the one replied to, else the newest open."""
    assert w._factory is not None
    since = datetime.now(UTC) - ANSWER_WITHIN
    async with w._factory() as session:
        rows = list(
            (
                await session.scalars(
                    select(QuoteAsk)
                    .where(
                        QuoteAsk.asked_to == email.lower(),
                        QuoteAsk.state.in_(OPEN),
                        QuoteAsk.created_at >= since,
                    )
                    .order_by(QuoteAsk.created_at.desc())
                )
            ).all()
        )
    if not rows:
        return None
    replied = referenced(batch)
    return next((r for r in rows if r.teams_message_id in replied), None) or rows[0]


async def _then_next(w: ITSupportWorker, chat: Chat) -> None:
    """The quote shown is dealt with: the next one waiting goes now."""
    from app.quotewatch import teams

    try:
        await teams.settle(w, chat.email)
        await teams.send_pending(w)
    except Exception:  # noqa: BLE001 - the round sends it in a minute instead
        logger.warning("quote watch: the next quote could not be sent now", exc_info=True)


def _title(ask_row: QuoteAsk) -> str:
    return ((ask_row.task or {}).get("title") or ask_row.item_id)[:120]


async def answer(
    w: ITSupportWorker,
    chat: Chat,
    user_id: Any,
    words: str,
    batch: list[dict[str, Any]],
    *,
    chat_busy_with_plan: bool,
) -> bool:
    """Their message, read as the answer to an open costing question, or as
    "next" to a notice. True when it was (and was acted on); False leaves it
    to the chat. Answered, the next quote waiting goes (one at a time)."""
    from app.quotewatch import approval, costing, teams

    if w._factory is None or not words:
        return False
    # "send for approval": a draft costing made here goes, only when asked.
    if approval.asked_for(words) and not chat_busy_with_plan:
        return await approval.answer(w, chat, user_id, words, batch)
    try:
        row = await open_ask(w, chat.email, batch)
        if row is None:
            # An "ok" to the chat's own plan is the plan's.
            return not chat_busy_with_plan and await teams.next_please(w, chat, words)
    except Exception:  # noqa: BLE001 - the tables may not be there yet
        logger.debug("quote watch: no asks read", exc_info=True)
        return False
    # The chat's own question waiting on a yes keeps it, unless they replied
    # to this question in Teams.
    if chat_busy_with_plan and row.teams_message_id not in referenced(batch):
        return False
    if row.state == NEED_TASK:
        return await _answer_task(w, chat, row, words)
    reply = read_reply(words, options=row.options or [], state=row.state)
    if reply.kind == "unclear":
        return False
    title = _e(_title(row))
    async with w._factory() as session:
        stored = await session.get(QuoteAsk, row.id)
        if stored is None or stored.state not in OPEN:
            return False
        stored.answer = (((stored.answer or "") + " | ") if stored.answer else "") + words[:300]
        stored.answered_at = datetime.now(UTC)
        if reply.kind == "no":
            stored.state = DECLINED
            await session.commit()
            await w._say(
                chat,
                f"OK, I won't make the costing for <b>{title}</b>. "
                "I'll ask again if another quote comes in for it.",
            )
            await _then_next(w, chat)
            return True
        if reply.kind == "wait":
            stored.state = WAITING
            await session.commit()
            await w._say(
                chat,
                f"OK, I'll ask again when the next quote for <b>{title}</b> comes in.",
            )
            await _then_next(w, chat)
            return True
        options = stored.options or []
        choice = (
            reply.option or stored.choice or stored.proposed or (1 if len(options) == 1 else None)
        )
        if choice is None:
            stored.state = ASKED
            await session.commit()
            await w._say(
                chat,
                "Which quote should I use? "
                + ", ".join(f"<b>{o['n']}</b> {_e(o['supplier'])}" for o in options)
                + ". And the margin.",
            )
            return True
        stored.choice = choice
        margin = reply.margin if reply.margin is not None else stored.margin_percent
        pick = options[choice - 1]
        if margin is None or margin >= MAX_MARGIN or margin < 0:
            stored.state = NEED_MARGIN
            await session.commit()
            odd = f"{margin}% doesn't look right. " if margin is not None else ""
            await w._say(
                chat,
                f"{odd}What margin should I price it at, from "
                f"<b>{_e(pick['supplier'])}</b>? For example 15%.",
            )
            return True
        stored.margin_percent = margin
        stored.state = BUILDING
        await session.commit()
    await w._say(
        chat,
        f"On it: the draft costing for <b>{title}</b> from "
        f"<b>{_e(pick['supplier'])}</b> at {margin.normalize():f}% margin.",
    )
    w._spawn(costing.build(w, row.id, chat, user_id), "quote-watch-costing")
    return True


# ── the task confirmed in Teams ─────────────────────────────────────

#: "yes" to the task suggested. Not "ok" or "sure": a nod to a weak guess
#: must not file a costing under the wrong task.
_TASK_YES: Final = re.compile(
    r"\b(yes|yeah|yep|yup|correct|confirm(ed)?|right|that(\s+one|'?s\s+it)|same(\s+one)?)\b", re.I
)
#: A task's tender number ends this way in the team's RFQ subjects ("/ 9161").
_SHORT: Final = re.compile(r"(?<!\d)(\d{4,5})(?!\d)")


async def task_named(
    session: Any, words: str, *, email: str, suggestion: str | None, matched: str | None
) -> tuple[str | None, list[str]]:
    """The task their answer names, and the numbers they gave. A number wins;
    else "yes" takes the quote's task (somebody confirmed it meanwhile) or the
    one suggested."""
    from app.quotewatch import matching

    numbers = matching.whole_numbers(words)
    shorts = [n for n in _SHORT.findall(words) if not any(x.endswith(n) for x in numbers)]
    rows = await matching.by_number(session, numbers) if numbers else []
    if not rows and shorts:
        rows = await matching.by_short_ref(session, shorts)
    if rows:
        mine = [r for r in rows if (r.assigned_email or "").lower() == email.lower()]
        return (mine or rows)[0].item_id, numbers + shorts
    if numbers or shorts:
        return None, numbers + shorts
    if _TASK_YES.search(words):
        return matched or suggestion, []
    return None, []


async def _answer_task(w: ITSupportWorker, chat: Chat, row: QuoteAsk, words: str) -> bool:
    """Their answer to "which task, and a costing?"."""
    from app.quotewatch import teams

    assert w._factory is not None
    text = words.strip()
    if _QUESTION.search(text) or (text.endswith("?") and not _TASK_YES.search(text)):
        return False
    result = dict(row.result or {})
    # "no, it's 6000150700": not the one suggested, this one.
    if _NO.search(text) and not re.search(r"\d{4,}", text):
        await _close(w, row.id, DECLINED, words)
        await w._say(chat, "OK, no costing sheet from this quote.")
        await _then_next(w, chat)
        return True
    if (_WAIT.search(text) or teams.NEXT.match(text)) and not _TASK_YES.search(text):
        if teams.NEXT.match(text) and not _WAIT.search(text) and result.get("suggested"):
            # "ok" to a guess: not a yes to it.
            title = _e(result.get("suggested_title") or "that task")
            await w._say(
                chat,
                f"Is it <b>{title}</b>? Reply <b>yes</b>, or send the task's tender or PR "
                "number. Or <b>next</b> to leave this quote.",
            )
            return True
        await _close(w, row.id, WAITING, words)
        await w._say(chat, "OK, I'll leave this quote.")
        await _then_next(w, chat)
        return True
    mail_id = _uuid(result.get("mail"))
    sharepoint = getattr(getattr(w._app, "state", None), "sharepoint", None)
    async with w._factory() as session:
        mail = await session.get(QuoteMail, mail_id) if mail_id else None
        if mail is None:
            return False
        item_id, numbers = await task_named(
            session, text, email=chat.email,
            suggestion=result.get("suggested"), matched=mail.matched_item_id,
        )
        if item_id is None:
            if numbers:
                await w._say(
                    chat,
                    f"I couldn't find a task with {_e(', '.join(numbers))}. Send the tender or "
                    "PR number as it is in the task's title.",
                )
                return True
            return False
        from app.quotewatch import matching

        task = await matching.read_task(session, sharepoint, item_id)
        if task is None:
            await w._say(chat, "That task isn't on the list any more. Send another task's number.")
            return True
        mail.matched_item_id = item_id
        mail.task = task
        mail.match_method = CONFIRMED
        mail.match_score = 1.0
        mail.match_reason = f"confirmed in Teams by {chat.email.lower()}"[:1000]
        mail.owner_email = (task.get("assignee_email") or "").lower() or mail.owner_email
        read_already = mail.offer_state == offers.READ
        if not read_already:
            mail.offer_state, mail.offer_error = offers.PENDING, None
        stored = await session.get(QuoteAsk, row.id)
        if stored is None or stored.state != NEED_TASK:
            return False
        stored.item_id, stored.task, stored.state = item_id, task, READING
        stored.answer = words[:300]
        stored.answered_at = datetime.now(UTC)
        await session.commit()
    title = _e((task.get("title") or item_id)[:120])
    if read_already:
        await w._say(chat, f"Got it: <b>{title}</b>.")
    else:
        await w._say(
            chat,
            f"Got it: <b>{title}</b>. I'm reading the prices in the quote now; then I'll ask "
            "you about the costing sheet.",
        )
    w._spawn(_read_then_ask(w), "quote-watch-confirmed")
    return True


async def _read_then_ask(w: ITSupportWorker) -> None:
    """Read the confirmed quote now (the watch's reader), then ask."""
    from app.quotewatch import teams

    reader = getattr(getattr(w._app, "state", None), "quotewatch_worker", None)
    try:
        if reader is not None:
            await reader.read_prices()
        await teams.send_pending(w)
    except Exception:  # noqa: BLE001 - the next round asks instead
        logger.warning("quote watch: a confirmed quote could not be read now", exc_info=True)


async def follow_up(w: ITSupportWorker) -> None:
    """Quotes whose task was confirmed: once their prices are read, the
    costing question; when they can't be, why. Run before each send round."""
    from app.quotewatch import teams

    assert w._factory is not None
    since = datetime.now(UTC) - ANSWER_WITHIN
    async with w._factory() as session:
        rows = list((await session.scalars(
            select(QuoteAsk).where(QuoteAsk.state == READING, QuoteAsk.created_at >= since)
        )).all())
        if not rows:
            return
        mails: dict[Any, QuoteMail | None] = {}
        for a in rows:
            mail_id = _uuid((a.result or {}).get("mail"))
            mails[a.id] = await session.get(QuoteMail, mail_id) if mail_id else None
        people = (await session.scalars(select(User).where(User.email.is_not(None)))).all()
        names = {u.email.lower(): (u.display_name or u.email) for u in people}
    for a in rows:
        mail = mails.get(a.id)
        too_old = mail is not None and mail.created_at < datetime.now(UTC) - offers.GIVE_UP_AFTER
        if mail is not None and mail.offer_state == offers.PENDING and not too_old:
            continue
        asked = False
        why = ""
        if mail is None:
            why = "the quote is no longer kept"
        elif mail.offer_state == offers.READ:
            try:
                asked = await ask(w, mail, target=a.asked_to, names=names, again=True)
            except Exception as exc:  # noqa: BLE001 - told, and the ask closed
                logger.warning("quote watch: costing question for %s failed: %s", mail.id, exc)
                continue
            why = "" if asked else "no prices were found in it"
        elif mail.offer_state == offers.PENDING:
            why = "it came too long ago to be read now"
        else:
            why = mail.offer_error or "no prices could be read from it"
        await _close(w, a.id, REPLACED if asked else FAILED, None, error=why or None)
        if not asked:
            try:
                await w._graph.send(
                    await teams._chat_id(w, a.asked_to),
                    f"I couldn't read the prices in that quote ({_e(why[:200])}), so there's no "
                    "costing to offer. You can make it from the task as usual.",
                )
            finally:
                await teams.settle(w, a.asked_to)


async def _close(
    w: ITSupportWorker, ask_id: Any, state: str, words: str | None, *, error: str | None = None
) -> None:
    assert w._factory is not None
    async with w._factory() as session:
        stored = await session.get(QuoteAsk, ask_id)
        if stored is None:
            return
        stored.state = state
        if words:
            stored.answer = words[:300]
            stored.answered_at = datetime.now(UTC)
        if error:
            stored.error = error[:1000]
        await session.commit()


def _uuid(value: Any) -> Any:
    import uuid

    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None
