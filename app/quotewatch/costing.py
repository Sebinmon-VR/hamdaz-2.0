"""On a yes in Teams: the draft costing sheet from the chosen quote, and its PDF.

What presales does by hand in Quote requests, done the same way and through
the same code (as the paused agents' ``app.agents.rfqs._take`` did): the
task's costing (the one already in draft, or a new one raised from the
task), every quote offered attached from the supplier's mail so the
comparison on the sheet has them all, priced from the chosen supplier at the
margin they gave, and the selling & costing PDF filed in the task's folder
and sent back in the chat as a file.

**A draft.** Nothing is submitted: the user, 2026-12-22, "no need to send for
the approval, just need to draft it" — until its person writes "send for
approval" in Teams (approval.py). It is made in the name of the person
who said yes, with their roles; a costing somebody else already started is
not touched. The supplier's mail is only read.
"""

from __future__ import annotations

import html
import io
import logging
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final

import httpx
from fastapi import HTTPException
from starlette.datastructures import Headers, UploadFile

from app.models.quotewatch import QuoteAsk, QuoteWatchSettings
from app.models.user import User
from app.quotewatch import asks, offers
from app.quotewatch.mailbox import ReadOnlyMailbox

if TYPE_CHECKING:
    from app.itsupport.worker import Chat, ITSupportWorker

logger = logging.getLogger("hamdaz.quotewatch.costing")

#: A costing in these states can still take quotes and be priced.
EDITABLE: Final = ("draft", "changes_requested", "in_negotiation")


class NotMadeError(Exception):
    """Why the costing was not made, in words for the chat."""


def _e(value: Any) -> str:
    return html.escape(str(value or ""))


def _name(user: User | None) -> str:
    return (getattr(user, "display_name", None) or getattr(user, "email", None) or "").strip()


def _typed(option: dict[str, Any], row_offer: dict[str, Any]):
    """A quote read from the mail's own text, as the typed-in shape."""
    from app.comparison.schemas import ChargeIn
    from app.comparison.schemas import ItemIn as SupplierItemIn
    from app.comparison.schemas import QuoteIn as SupplierQuoteIn
    from app.models.comparison import QuoteSource

    def dec(v: Any) -> Decimal | None:
        return offers.dec(v)

    return SupplierQuoteIn(
        supplier_name=(row_offer.get("supplier_name") or option["supplier"])[:200],
        quote_number=row_offer.get("quote_number") or None,
        quote_date=row_offer.get("quote_date") or None,
        currency=(row_offer.get("currency") or "AED")[:3],
        validity=row_offer.get("validity") or None,
        delivery_time=row_offer.get("delivery_time") or None,
        payment_terms=row_offer.get("payment_terms") or None,
        incoterms=row_offer.get("incoterms") or None,
        contact=option.get("sender_email") or None,
        discount=dec(row_offer.get("discount")),
        freight=dec(row_offer.get("freight")),
        charges=[
            ChargeIn(
                kind="other",
                label=c.get("label") or "charge",
                amount=c.get("amount"),
                percent=c.get("percent"),
                included=bool(c.get("included")),
            )
            for c in row_offer.get("charges") or []
            if c.get("amount") or c.get("percent")
        ],
        tax=dec(row_offer.get("tax")),
        quoted_total=dec(row_offer.get("quoted_total")),
        source=QuoteSource.MANUAL,
        file_name=None,
        extraction_note="Read from the supplier's email text by the quote watch.",
        items=[
            SupplierItemIn(
                description=i.get("description") or "item",
                part_number=i.get("part_number") or None,
                unit=i.get("unit") or None,
                quantity=dec(i.get("quantity")) or 1,
                unit_price=dec(i.get("unit_price")) or 0,
                line_total=dec(i.get("line_total")),
            )
            for i in row_offer.get("items") or []
        ],
    )


async def _attach_options(
    session,
    request,
    ask_row: QuoteAsk,
    *,
    user: User,
    roles: set[str],
    state: Any,
) -> dict[int, uuid.UUID]:
    """Each option's quote on the costing: {option number: supplier quote id}.
    A mail already attached by an earlier yes for the task is not added again."""
    from sqlalchemy import select

    from app.models.quotewatch import QuoteMail
    from app.quoting import router as quote_router
    from app.quoting import service as quote_service

    # What an earlier yes for this task put on the costing already.
    done: dict[str, list[str]] = {}
    earlier_asks = await session.scalars(
        select(QuoteAsk).where(
            QuoteAsk.item_id == ask_row.item_id,
            QuoteAsk.id != ask_row.id,
            QuoteAsk.quote_request_id == request.id,
        )
    )
    for earlier in earlier_asks.all():
        for item in (earlier.result or {}).get("attached") or []:
            done.setdefault(item["mail_id"], []).append(item["quote_id"])
    on_sheet = {str(q.id) for q in (request.comparison.quotes if request.comparison else [])}
    box = ReadOnlyMailbox(state.mail_reader)
    found: dict[int, uuid.UUID] = {}
    by_mail: dict[str, list[dict[str, Any]]] = {}
    for option in ask_row.options or []:
        by_mail.setdefault(option["mail_id"], []).append(option)
    for mail_id, options in by_mail.items():
        kept = [q for q in done.get(mail_id, []) if q in on_sheet]
        if kept and len(kept) >= len(options):
            for option, quote_id in zip(options, kept, strict=False):
                found[option["n"]] = uuid.UUID(quote_id)
            continue
        before = set(on_sheet)
        mail = await session.get(QuoteMail, uuid.UUID(mail_id))
        if mail is None:
            continue
        names = {o["file_name"] for o in options if o["file_name"] != offers.MAIL_TEXT}
        try:
            if names:
                files = [
                    f
                    for f in await box.attachments(mail.mailbox, mail.graph_message_id)
                    if f[0] in names
                ]
                uploads = [
                    UploadFile(
                        file=io.BytesIO(content),
                        filename=name,
                        headers=Headers({"content-type": ctype or "application/octet-stream"}),
                    )
                    for name, ctype, content in files
                ]
                if uploads:
                    await quote_router.attach_suppliers(
                        request.id,
                        user,
                        roles,
                        session,
                        state.quote_extractor,
                        state.quote_drive,
                        state.zoho,
                        files=uploads,
                        currency=None,
                    )
            typed = [o for o in options if o["file_name"] == offers.MAIL_TEXT]
            if typed:
                read = {x.get("file_name"): x for x in (mail.offer or {}).get("offers") or []}
                quotes = [_typed(o, read.get(offers.MAIL_TEXT) or {}) for o in typed]
                await quote_router._attach(
                    session,
                    request,
                    quotes,
                    originals={},
                    failures=[],
                    extractor=state.quote_extractor,
                    drive=state.quote_drive,
                    zoho=state.zoho,
                    user=user,
                    roles=roles,
                )
        except HTTPException as exc:
            raise NotMadeError(
                f"{options[0]['supplier']}'s quote couldn't go on the costing: {exc.detail}"
            ) from exc
        request = await quote_service.get(session, request.id)
        added = [
            q
            for q in (request.comparison.quotes if request.comparison else [])
            if str(q.id) not in before
        ]
        on_sheet |= {str(q.id) for q in added}
        for option in options:
            match = next(
                (
                    q
                    for q in added
                    if (q.file_name or offers.MAIL_TEXT) == option["file_name"]
                    or (option["file_name"] == offers.MAIL_TEXT and not q.file_name)
                ),
                None,
            )
            if match is not None:
                found[option["n"]] = match.id
                added.remove(match)
    return found


async def make(w: ITSupportWorker, ask_id: uuid.UUID, user_id: uuid.UUID) -> dict[str, Any]:
    """The draft costing and its filed PDF; the figures to tell them."""
    from app.access import service as access_service
    from app.models.proposal_index import ProposalIndexItem
    from app.proposals.mirror import to_task as proposal_task
    from app.quoting import filing, report_pdf
    from app.quoting import router as quote_router
    from app.quoting import service as quote_service
    from app.quoting.fx import zoho_rate
    from app.quoting.schemas import QuoteRequestIn
    from app.quoting.storage import DriveError
    from app.roles.service import global_role_keys

    state = w._app.state
    assert w._factory is not None
    async with w._factory() as session:
        ask_row = await session.get(QuoteAsk, ask_id)
        if ask_row is None or ask_row.choice is None or ask_row.margin_percent is None:
            raise NotMadeError(
                "I lost track of which quote and margin; please answer the question again."
            )
        option = (ask_row.options or [])[ask_row.choice - 1]
        user = await session.get(User, user_id)
        if user is None:
            raise NotMadeError("I can't find your account in the ERP.")
        roles = await global_role_keys(session, user.id)
        if not await access_service.can_reach(
            session, user_id=user.id, global_roles=roles, module_key="quote_requests"
        ):
            raise NotMadeError("You don't have Quote requests, so I can't make a costing for you.")

        # 1. The task's costing: the draft already there, or a new one.
        existing = (await quote_service.quotes_for_tasks(session, [ask_row.item_id])).get(
            ask_row.item_id
        )
        if existing is not None:
            if existing.status.value not in EDITABLE:
                raise NotMadeError(
                    f"This task's costing ({existing.reference or 'already made'}) is "
                    f"{existing.status.value.replace('_', ' ')}, so I left it as it is."
                )
            mine = user.id in {existing.created_by_id, existing.assigned_to_id}
            if not mine:
                raise NotMadeError(
                    f"{_name(existing.created_by) or 'Somebody'} already has a costing for this "
                    f"task ({existing.reference or 'a draft'}); I don't change somebody "
                    "else's costing."
                )
            request = existing
        else:
            row = await session.get(ProposalIndexItem, ask_row.item_id)
            if row is None or row.deleted:
                raise NotMadeError("The task is no longer on the Proposals list.")
            task = proposal_task(row)
            payload = quote_service.payload_from_task(task)
            owner = (ask_row.owner_email or "").lower()
            if owner and owner != (user.email or "").lower():
                payload["notes"] = (
                    f"Made from a supplier quote found by the quote watch, in a test, by "
                    f"{_name(user)}; the task is {owner}'s.\n\n" + (payload.get("notes") or "")
                )
            config = await session.get(QuoteWatchSettings, 1)
            try:
                made = await quote_router._raise_quote(
                    session,
                    QuoteRequestIn(**payload),
                    user=user,
                    roles=roles,
                    team=(config.team_slug if config else "presales"),
                    zoho=state.zoho,
                    rates=state.win_rates,
                    task=task,
                )
            except HTTPException as exc:
                raise NotMadeError(f"The costing couldn't be raised: {exc.detail}") from exc
            request = await quote_service.get(session, made.id)
        ask_row.quote_request_id = request.id
        await session.commit()

        # 2. Every quote offered, from the supplier's mail.
        request = await quote_service.get(session, request.id)
        quote_ids = await _attach_options(
            session, request, ask_row, user=user, roles=roles, state=state
        )
        chosen = quote_ids.get(ask_row.choice)
        request = await quote_service.get(session, request.id)
        offer = next(
            (
                q
                for q in (request.comparison.quotes if request.comparison else [])
                if q.id == chosen
            ),
            None,
        )
        if offer is None or not offer.items:
            await session.commit()
            raise NotMadeError(
                f"{option['supplier']}'s quote went on the costing but no priced lines came "
                "with it, so I couldn't price from it. Open the costing to add them."
            )

        # 3. Priced from the chosen supplier at their margin.
        try:
            await quote_service.select_supplier(
                session,
                request,
                user=user,
                supplier_quote_id=offer.id,
                margin_percent=ask_row.margin_percent,
                rates=lambda ours, theirs: zoho_rate(
                    state.zoho, quote_currency=ours, supplier_currency=theirs
                ),
                roles=roles,
            )
            await quote_router._comparison_follows(request, state.zoho, state.quote_extractor)
        except Exception as exc:  # noqa: BLE001 - the quotes are on; pricing can be done by hand
            await session.commit()
            raise NotMadeError(
                f"The quotes are on the costing, but pricing from {option['supplier']} "
                f"failed: {exc}"
            ) from exc
        await session.commit()

        # 4. The selling & costing PDF, filed in the task's folder.
        request = await quote_service.get(session, request.id)
        report = await quote_router._report(request, state.zoho)
        pdf: dict[str, Any] = {}
        try:
            document = await filing.file_report(
                session,
                state.quote_drive,
                request,
                content=report_pdf.render(report),
                reference=report.reference,
                user=user,
            )
            if document is not None and document.drive_item_id:
                pdf = {"name": document.file_name, "url": document.drive_url or ""}
                try:
                    tag = quote_router._ETAG_GUID.search(
                        (await state.quote_drive.item(document.drive_item_id)).get("eTag") or ""
                    )
                    pdf["attachment_id"] = tag.group(0).lower() if tag else None
                except (DriveError, httpx.HTTPError) as exc:
                    logger.info("quote watch: no eTag for the filed costing: %s", exc)
            else:
                pdf = {"error": request.filing_error or "The library didn't take the PDF."}
        except DriveError as exc:
            pdf = {"error": str(exc)[:300]}
        await session.commit()

        attached = [
            {"mail_id": o["mail_id"], "quote_id": str(quote_ids[o["n"]])}
            for o in ask_row.options or []
            if o["n"] in quote_ids
        ]
        result = {
            "reference": report.reference,
            "currency": report.currency,
            "selling": str(report.quoted_price.amount),
            "cost": str(report.landed_total.amount),
            "margin": str(report.gross_margin.amount),
            "margin_percent": (
                str(report.gross_margin_percent)
                if report.gross_margin_percent is not None
                else None
            ),
            "lines": len(report.lines),
            "supplier": option["supplier"],
            "missing": quote_service.why_not_submit(request),
            "pdf": pdf,
            "attached": attached,
            "made_for": (ask_row.owner_email or "").lower() or None,
            "by": user.email,
        }
        ask_row.result = result
        ask_row.state = asks.BUILT
        ask_row.built_at = datetime.now(UTC)
        ask_row.error = None
        await session.commit()
        return result | {"request_id": str(request.id)}


def done_message(
    ask_row_title: str,
    result: dict[str, Any],
    link: str,
    *,
    margin: Decimal,
    test_owner: str | None,
) -> str:
    cur = result.get("currency") or ""
    pct = offers.dec(result.get("margin_percent"))
    lines = [
        f"Done: the draft costing for <b>{_e(ask_row_title)}</b>, from "
        f"<b>{_e(result['supplier'])}</b> at {margin.normalize():f}% margin.",
        f"Selling {cur} {offers.money(offers.dec(result['selling']))} · cost {cur} "
        f"{offers.money(offers.dec(result['cost']))} · margin {cur} "
        f"{offers.money(offers.dec(result['margin']))}"
        + (f" ({pct:.1f}%)" if pct is not None else "")
        + f" · {result['lines']} line{'s' if result['lines'] != 1 else ''}",
        "It's a draft: nothing has gone for approval."
        + (f' <a href="{_e(link)}">open costing</a>' if link else ""),
        "When it's ready, reply <b>send for approval</b>, or send it from the costing.",
    ]
    if result.get("missing"):
        lines.append(f"<i>Before it can go: {_e(result['missing'])}</i>")
    pdf = result.get("pdf") or {}
    if pdf.get("error"):
        lines.append(f"<i>The PDF couldn't be filed in the task folder: {_e(pdf['error'])}</i>")
    if test_owner:
        lines.append(f"<i>Test: made in your name; {_e(test_owner)} wasn't told.</i>")
    return "<br>".join(lines)


async def build(w: ITSupportWorker, ask_id: uuid.UUID, chat: Chat, user_id: uuid.UUID) -> None:
    """Make it, then say so in the chat with the PDF; or say why not."""
    from app.itsupport import activity
    from app.itsupport import lookups as lookups_mod

    assert w._factory is not None
    try:
        result = await make(w, ask_id, user_id)
    except Exception as exc:  # noqa: BLE001 - every failure is told, none is silent
        why = str(exc) if isinstance(exc, NotMadeError) else "something went wrong on my side"
        if not isinstance(exc, NotMadeError):
            logger.exception("quote watch: making the costing for ask %s failed", ask_id)
        async with w._factory() as session:
            row = await session.get(QuoteAsk, ask_id)
            if row is not None:
                row.state, row.error = asks.FAILED, str(exc)[:1000]
                await session.commit()
        await w._say(
            chat, f"I couldn't make the costing: {_e(why)}. Nothing was sent for approval."
        )
        await asks._then_next(w, chat)
        return
    async with w._factory() as session:
        row = await session.get(QuoteAsk, ask_id)
        title = ((row.task or {}).get("title") or row.item_id) if row else ""
        margin = row.margin_percent if row and row.margin_percent is not None else Decimal(0)
        owner = (row.owner_email or "").lower() if row else ""
    link = f"{lookups_mod.link_base(w._settings)}/quote-requests/{result['request_id']}"
    test_owner = owner if owner and owner != chat.email.lower() else None
    body = done_message(title, result, link, margin=margin, test_owner=test_owner)
    pdf = result.get("pdf") or {}
    sent = False
    if pdf.get("attachment_id") and pdf.get("url"):
        try:
            message = await w._graph.send_file(
                chat.chat_id,
                body,
                name=pdf["name"],
                url=pdf["url"],
                attachment_id=pdf["attachment_id"],
            )
            chat.seen.add(str(message.get("id")))
            sent = True
            # A Teams reply to it ("send for approval") names this costing.
            async with w._factory() as session:
                stored = await session.get(QuoteAsk, ask_id)
                if stored is not None and message.get("id"):
                    stored.result = {**(stored.result or {}), "done_message": str(message["id"])}
                    await session.commit()
        except Exception as exc:  # noqa: BLE001 - the link is sent instead
            logger.info("quote watch: the costing PDF card was refused: %s", exc)
    if not sent:
        if pdf.get("url"):
            body += f'<br>📄 <a href="{_e(pdf["url"])}">{_e(pdf.get("name") or "costing PDF")}</a>'
        await w._say(chat, body)
    await activity.record(
        w._factory,
        email=chat.email,
        kind=activity.ANSWER,
        summary=f"quote watch: draft costing {result.get('reference')} "
        f"from {result.get('supplier')}"[:200],
        detail={"ask": str(ask_id), "request": result["request_id"]},
    )
    logger.info(
        "quote watch: draft costing %s made for ask %s by %s",
        result.get("reference"),
        ask_id,
        chat.email,
    )
    # The costing is in the chat: the next quote waiting may go.
    await asks._then_next(w, chat)
