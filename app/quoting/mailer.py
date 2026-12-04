"""Telling the approvers a quote is waiting for them.

Sent as the person who raised it, from their own mailbox, so it arrives from a
colleague and a reply reaches them rather than a no-reply address.

**The link is the point of the message.** An approver reading it on a phone
should be one tap from the quote, not hunting for it in a list. The address it
points at is ``frontend_url``, so this follows the deployment rather than
needing a second thing to change.

A failure to send never fails the submission. The quote is already with the
approvers as far as the system is concerned; the email is a notification, not
the transaction. What went wrong is stored on the row so nobody has to guess
whether it went.
"""

from __future__ import annotations

import html
import logging
from decimal import Decimal
from typing import Any

from app.comparison import supplier_details
from app.core.mail import Attachment, GraphMailer
from app.models.quoting import QuoteComment, QuoteRequest, QuoteReview, QuoteVerification
from app.quoting import report_pdf, supplier_mail, verification_pdf, workbook
from app.quoting.report import CostingReport
from app.quoting.report_pdf import PDF_TYPE
from app.quoting.workbook import XLSX_TYPE


def _money(value: Decimal | None, currency: str) -> str:
    return f"{currency} {value:,.2f}" if value is not None else "—"


def _supplier_name(request: QuoteRequest) -> str | None:
    """The chosen supplier, out of the analysis already attached to the quote."""
    chosen = request.selected_supplier_quote_id
    if chosen is None or request.comparison is None:
        return None
    for row in (request.comparison.analysis or {}).get("suppliers", []):
        if str(row.get("quote_id")) == str(chosen):
            return row.get("supplier_name")
    return None


def _subject(request: QuoteRequest) -> str:
    what = request.reference or request.title
    return f"Quote approval needed — {what} — {request.customer_name}"


def _figure(figure, report: CostingReport) -> str:
    text = f"{report.currency} {figure.amount:,.2f}"
    if figure.base is not None:
        text += f" / {report.base_currency} {figure.base:,.2f}"
    return text


def _supplier_block(supplier: tuple[str, supplier_details.SupplierDetails] | None) -> str:
    """Who the supplier is, grouped as on the form, and what nobody filled in.

    Nothing here is mandatory, so a blank is not an error. It is said, so the
    approver knows what they are deciding without.
    """
    if supplier is None:
        return ""
    name, details = supplier
    data = details.model_dump()
    sections = []
    for title, fields in supplier_details.GROUPS:
        rows = []
        for key, label in fields:
            value = data.get(key)
            if not value:
                continue
            text = ", ".join(value) if isinstance(value, list) else str(value)
            rows.append(
                f"<tr><td style='padding:2px 12px 2px 0;color:#666;vertical-align:top;"
                f"white-space:nowrap'>{label}</td>"
                f"<td style='padding:2px 0'>{html.escape(text).replace(chr(10), '<br>')}</td></tr>"
            )
        if rows:
            sections.append(
                f"<tr><td colspan='2' style='padding:8px 0 2px;font-size:11px;color:#999;"
                f"text-transform:uppercase;letter-spacing:.04em'>{title}</td></tr>" + "".join(rows)
            )
    blank = supplier_details.missing(details)
    gaps = (
        f"<p style='margin:8px 0 0;font-size:12px;color:#8a5a00'>Not given: "
        f"{html.escape(', '.join(blank))}.</p>"
        if blank
        else ""
    )
    body = (
        f"<table cellpadding='0' cellspacing='0' style='font-size:13px'>{''.join(sections)}</table>"
        if sections
        else "<p style='margin:0;font-size:13px;color:#666'>No details were filled in.</p>"
    )
    return (
        f"<p style='margin:22px 0 4px'><b>Supplier — {html.escape(name)}</b></p>"
        "<div style='border:1px solid #e3e3e3;border-radius:8px;padding:10px 16px'>"
        f"{body}{gaps}</div>"
    )


def _emails_block(emails: list[supplier_mail.SupplierEmail]) -> str:
    """The supplier's own words, under the figures: one card per email."""
    if not emails:
        return ""
    heading = "The supplier's email" if len(emails) == 1 else "The suppliers' emails"
    attached = (
        " The original is attached." if len(emails) == 1 else " The originals are attached."
    ) if any(e.content for e in emails) else ""
    return (
        f"<p style='margin:22px 0 4px'><b>{heading}</b></p>"
        f"<p style='margin:0;color:#666;font-size:12px'>As received.{attached}</p>"
        + "".join(supplier_mail.card(e.email, link=e.link) for e in emails)
    )


def _body(
    request: QuoteRequest,
    link: str,
    report: CostingReport | None = None,
    emails: list[supplier_mail.SupplierEmail] | None = None,
    supplier: tuple[str, supplier_details.SupplierDetails] | None = None,
    verification: QuoteVerification | None = None,
) -> str:
    who = request.created_by.display_name if request.created_by else "Somebody"
    rows = [
        ("Customer", request.customer_name),
        ("Title", request.title),
    ]
    if report is not None:
        # The four figures the attached report leads with, so an approver on a
        # phone has the answer before opening anything.
        margin = _figure(report.gross_margin, report)
        if report.gross_margin_percent is not None:
            margin += f" ({report.gross_margin_percent:.1f}% of the selling price)"
        rows += [
            ("Quoted price (ex-VAT)", _figure(report.quoted_price, report)),
            ("Total landed cost", _figure(report.landed_total, report)),
            ("Gross margin", margin),
            (
                f"Walk-away ({report.walk_away_margin_percent:.0f}% margin)",
                _figure(report.walk_away_price, report),
            ),
            ("Total incl. tax", _figure(report.total_incl_tax, report)),
        ]
        if report.supplier.name:
            rows.append(("Supplier", report.supplier.name))
    else:
        rows.append(("Total", _money(request.total, request.currency)))
    rows.append(("Lines", str(len(request.items))))
    # Its own name, not ``supplier``: that is the (name, details) pair for the
    # block at the foot, and overwriting it with a bare name made every quote
    # with a chosen supplier fail to notify ("too many values to unpack").
    priced_from = _supplier_name(request)
    if priced_from and not (report and report.supplier.name):
        rows.append(("Priced from", priced_from))
    if request.win_probability is not None:
        # The probability travels with the count it came from, here as
        # everywhere else. On its own it invites more confidence than it earned.
        basis = (request.win_basis or {}).get("decided")
        seen = f" (from {basis} decided quotes)" if basis else ""
        rows.append(("Win probability", f"{request.win_probability:.0%}{seen}"))
    if request.cf_bcd:
        rows.append(("Bid closing", f"{request.cf_bcd:%A %d %B %Y}"))
    if request.revision > 1:
        rows.append(("Revision", str(request.revision)))

    cells = "".join(
        f"<tr><td style='padding:4px 12px 4px 0'><b>{label}</b></td>"
        f"<td style='padding:4px 0'>{value}</td></tr>"
        for label, value in rows
    )
    return (
        f"<p>{who} has sent a quote for your approval.</p>"
        + _verification_block(verification)
        + f"<table cellpadding='0' style='border-collapse:collapse'>{cells}</table>"
        f"<p style='margin-top:18px'>"
        f"<a href='{link}' style='background:#1a1a1a;color:#fff;padding:10px 18px;"
        f"border-radius:6px;text-decoration:none'>Open the quote</a></p>"
        f"<p style='color:#666;font-size:12px'>{link}</p>"
        + _supplier_block(supplier)
        + _emails_block(emails or [])
    )


#: (the bar down the left and the heading, what the result says). Mid-tone colours
#: on no background: a tinted box goes grey in a mail app's dark mode and leaves
#: its coloured text hard to read; these read the same in light and dark. No red
#: (the user, 2026-12-04: "the red feels bad").
_VERDICT_COLOURS = {
    "ok": ("#16a34a", "All good"),
    "check": ("#2563eb", "A few things to look at"),
    "problem": ("#ea580c", "Mistakes to fix"),
    "gap": ("#2563eb", "A cost needs a reason"),
}


def _verification_block(verification: QuoteVerification | None) -> str:
    """The second check's verdict, first thing in the mail: an approver who
    reads one line should read this one. The whole report is attached."""
    if verification is None:
        return ""
    colour, result = _VERDICT_COLOURS.get(verification.verdict, _VERDICT_COLOURS["check"])
    text = html.escape(verification.summary)
    if verification.sent_anyway_at is not None:
        who = (
            verification.sent_anyway_by.display_name
            if verification.sent_anyway_by
            else "The sender"
        )
        text += f" <b>{html.escape(who)} sent it anyway</b>: read the mistakes before approving."
    # Mistakes, then margin gaps: the two an approver must read before deciding.
    shown = [
        f for f in verification.findings if f.get("severity") in ("error", "gap")
    ][:6]
    items = "".join(
        f"<li style='margin:4px 0'><b>{html.escape(str(f.get('title') or ''))}.</b> "
        f"{html.escape(str(f.get('detail') or ''))}</li>"
        for f in shown
    )
    explained = (verification.figures or {}).get("explanation") or {}
    why = (
        f"<div style='margin-top:8px'><b>{html.escape(str(explained.get('by') or 'The sender'))}"
        f"'s reason:</b> {html.escape(str(explained.get('text') or ''))}</div>"
        if explained.get("text") else ""
    )
    return (
        f"<div style='border-left:4px solid {colour};padding:6px 0 6px 12px;margin:10px 0 16px'>"
        f"<div style='color:{colour};font-weight:bold;font-size:15px'>Quote check: {result}</div>"
        f"<div style='margin-top:4px'>{text}</div>"
        + (f"<ul style='margin:6px 0 0 18px;padding:0'>{items}</ul>" if items else "")
        + why
        + "<div style='font-size:12px;margin-top:6px;opacity:.75'>"
        "The full check report is attached (PDF).</div>"
        "</div>"
    )


#: How a decision reads in a subject line. "rework" is what the code calls it;
#: "changes requested" is what happened.
_DECISIONS = {
    "approve": "approved",
    "reject": "rejected",
    "rework": "sent back for changes",
    "negotiate": "reopened for negotiation",
}


def _what(review: QuoteReview) -> str:
    return _DECISIONS.get(str(review.action), str(review.action))


def _note_block(note: str | None, heading: str) -> str:
    if not (note or "").strip():
        return ""
    return (
        f"<p style='margin-top:16px'><b>{heading}</b></p>"
        f"<blockquote style='margin:8px 0;padding:8px 14px;border-left:3px solid #ddd;"
        f"color:#333'>{note}</blockquote>"
    )


def _link_block(link: str, label: str) -> str:
    return (
        f"<p style='margin-top:18px'>"
        f"<a href='{link}' style='background:#1a1a1a;color:#fff;padding:10px 18px;"
        f"border-radius:6px;text-decoration:none'>{label}</a></p>"
        f"<p style='color:#666;font-size:12px'>{link}</p>"
    )


logger = logging.getLogger("hamdaz.quoting")

def _is_bid(request: QuoteRequest) -> bool:
    """Whether there is a bid pack worth attaching.

    The same question the screen asks before showing the bid sheets, and asked
    the same way: a quote raised because somebody rang up and asked for a price
    has none of this, and should not arrive with five sheets of blanks.
    """
    return bool(
        request.rfp_number
        or request.line_item_ref
        or request.incoterm_required
        or request.compliance
        # A switched-off row — the bank charge every priced quote carries —
        # is not a costing anybody did.
        or any(row.is_active is not False for row in request.cost_lines)
        or request.submission_fields
    )


class QuoteMailer(GraphMailer):
    """Every message a quote sends. Approval requests and verification reports
    go from IT Support (``sender``); decisions and comments from the person who
    made them."""

    @property
    def sender(self) -> str:
        """The mailbox quote mail goes from: IT Support, unless set otherwise."""
        return (self._settings.quote_mail_from or self._settings.it_support_email or "").strip()

    async def send_for_approval(
        self,
        request: QuoteRequest,
        recipients: list[str],
        *,
        link: str,
        report: CostingReport | None = None,
        supplier_emails: list[supplier_mail.SupplierEmail] | None = None,
        supplier: tuple[str, supplier_details.SupplierDetails] | None = None,
        verification: QuoteVerification | None = None,
    ) -> dict[str, Any]:
        """Tell the approvers a quote is waiting, with a way straight to it.

        The selling & costing report goes with it as a PDF — what we are
        charging, what it costs landed, what that leaves, and how far a
        discount can go — and its four headline figures are in the body.
        Approvers read mail on phones and between meetings, and a link that
        needs a sign-in is a decision deferred; the attachment is the whole
        case, readable without logging in anywhere. The link is still the
        thing to act on, and the mail says so.

        On a bid the workbook goes too, as it always has. On an ordinary
        estimate five sheets of mostly-empty workbook would be noise, so it is
        built only when there is a bid pack to put in it.

        **Generating either never stops the mail.** If the report or the
        workbook fails to build, the approvers are still told — being notified
        matters more than the copy they could have opened, and a quote silently
        waiting because a document would not render is the worse failure by a
        distance.
        """
        attachments: list[Attachment] = []
        if report is not None:
            try:
                attachments.append(
                    Attachment(
                        name=report_pdf.filename_for(request),
                        content=report_pdf.render(report),
                        content_type=PDF_TYPE,
                    )
                )
            except Exception:  # noqa: BLE001 — see the docstring.
                logger.exception(
                    "costing report for quote %s could not be rendered; "
                    "sending the approval mail without it",
                    request.id,
                )
        if verification is not None:
            try:
                attachments.append(
                    Attachment(
                        name=verification_pdf.filename_for(request),
                        content=verification_pdf.render(verification),
                        content_type=PDF_TYPE,
                    )
                )
            except Exception:  # noqa: BLE001 — see the docstring.
                logger.exception(
                    "verification report for quote %s could not be rendered; "
                    "sending the approval mail without it",
                    request.id,
                )
        if _is_bid(request):
            try:
                attachments.append(
                    Attachment(
                        name=workbook.filename_for(request),
                        content=workbook.build(request),
                        content_type=XLSX_TYPE,
                    )
                )
            except Exception:  # noqa: BLE001 — see the docstring.
                logger.exception(
                    "bid workbook for quote %s could not be built; "
                    "sending the approval mail without it",
                    request.id,
                )

        # The supplier's own emails: formatted in the body, and the originals
        # attached so an approver can open them in Outlook, attachments and all.
        for email in supplier_emails or []:
            if email.content:
                attachments.append(
                    Attachment(
                        name=email.file_name,
                        content=email.content,
                        content_type=email.content_type,
                    )
                )

        # From IT Support, with whoever raised it copied and answering: the
        # approvers see one sender for every quote, and a reply still reaches
        # the person who can act on it.
        requester = request.created_by.email if request.created_by else None
        return await self.send(
            sender=self.sender,
            recipients=recipients,
            subject=_subject(request),
            html=_body(request, link, report, supplier_emails, supplier, verification),
            attachments=attachments or None,
            cc=[requester] if requester else None,
            reply_to=[requester] if requester else None,
        )

    async def send_verification(
        self,
        request: QuoteRequest,
        recipients: list[str],
        *,
        link: str,
        verification: QuoteVerification,
        copy_to: str | None = None,
    ) -> dict[str, Any]:
        """The verification report on its own, after a check run again.

        From IT Support, to the approvers and whoever raised the quote, with
        the person who pressed Email copied and answering. The report is
        attached and its verdict is in the body.
        """
        figures = verification.figures
        return await self.send(
            sender=self.sender,
            cc=[copy_to] if copy_to else None,
            reply_to=[copy_to] if copy_to else None,
            recipients=recipients,
            subject=(
                f"Quote verification — {request.reference or request.title} — "
                f"{request.customer_name}"
            ),
            html=(
                f"<p>The verification of the quote for "
                f"<b>{html.escape(request.customer_name)}</b> "
                f"({html.escape(str(figures.get('currency') or ''))} "
                f"{html.escape(str(figures.get('total') or ''))}, "
                f"pass {verification.revision}).</p>"
                + _verification_block(verification)
                + _link_block(link, "Open the quote")
            ),
            attachments=[
                Attachment(
                    name=verification_pdf.filename_for(request),
                    content=verification_pdf.render(verification),
                    content_type=PDF_TYPE,
                )
            ],
        )

    async def send_decision(
        self,
        request: QuoteRequest,
        recipients: list[str],
        *,
        link: str,
        review: QuoteReview,
    ) -> dict[str, Any]:
        """Tell the requester what was decided, and why if there is a why.

        Sent as the person who decided it. A rejection that arrives from a
        system address is an argument nobody can have; one that arrives from the
        approver is a conversation.
        """
        who = review.reviewer.display_name if review.reviewer else "An approver"
        what = _what(review)
        heading = "What they said" if review.action == "approve" else "Why"
        return await self.send(
            sender=review.reviewer.entra_object_id if review.reviewer else "",
            recipients=recipients,
            subject=(
                f"Quote {what} — {request.reference or request.title} — "
                f"{request.customer_name}"
            ),
            html=(
                f"<p>{who} {what} your quote for <b>{request.customer_name}</b> "
                f"({_money(request.total, request.currency)}).</p>"
                + _note_block(review.note, heading)
                + _link_block(link, "Open the quote")
            ),
        )

    async def send_comment(
        self,
        request: QuoteRequest,
        recipients: list[str],
        *,
        link: str,
        comment: QuoteComment,
    ) -> dict[str, Any]:
        """Pass a remark to the other side of the quote.

        Anchored comments are the useful ones, so the message says what it is
        attached to — a remark about a rate read out of context is just noise.
        """
        who = comment.author.display_name if comment.author else "Somebody"
        where = {
            "field": f"on {comment.target_ref}",
            "item": "on a line",
            "supplier_quote": "on a supplier quote",
        }.get(str(comment.target_type), "")
        return await self.send(
            sender=comment.author.entra_object_id if comment.author else "",
            recipients=recipients,
            subject=(
                f"Comment on quote {request.reference or request.title} — "
                f"{request.customer_name}"
            ),
            html=(
                f"<p>{who} commented {where} on the quote for "
                f"<b>{request.customer_name}</b>.</p>".replace("  ", " ")
                + _note_block(comment.body, "They said")
                + _link_block(link, "Open the quote")
            ),
        )
