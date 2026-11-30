"""The quote verification report as a PDF.

Printed from the stored check (``QuoteVerification``), never from the quote
as it is now: the report says what was checked, and a quote edited since is
told apart by the check being out of date, not by a report that quietly
changed under the approver.

The same letterhead and type as the selling & costing report beside it in
the approval mail — ``report_pdf`` holds the house style — so the two read
as one pack: the verdict, what was checked, the lines, then what was found.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final
from zoneinfo import ZoneInfo

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.models.quoting import QuoteRequest, QuoteVerification
from app.quoting import report as report_mod
from app.quoting.report_pdf import (
    ADDRESS,
    AMBER,
    AMBER_TEXT,
    BOTTOM,
    BOX,
    CYAN,
    FAINT,
    FOOTER,
    INK,
    LINE,
    LOGO,
    LOSS_RED,
    LOSS_TEXT,
    MAGENTA,
    MARGIN,
    MUTED,
    NAVY,
    ORG,
    PANEL,
    PDF_TYPE,
    ROW,
    ROW_BLUE,
    TOP,
    WIDTH,
    Pill,
    SectionTitle,
    _cell,
    _esc,
    _head,
    _style,
)

__all__ = ["PDF_TYPE", "filename_for", "render"]

PAGE_W, PAGE_H = A4
GREEN = colors.HexColor("#e3f4ea")
GREEN_TEXT = colors.HexColor("#1f6b3a")
#: The office the report is read in: times are printed in its clock.
CLOCK: Final = ZoneInfo("Asia/Dubai")

_VERDICT: Final = {
    "ok": ("No problems found", GREEN, GREEN_TEXT),
    "check": ("Check before approving", AMBER, AMBER_TEXT),
    "problem": ("Mistakes found", LOSS_RED, LOSS_TEXT),
}
_STATUS: Final = {
    "pass": ("Passed", GREEN, GREEN_TEXT),
    "warn": ("To check", AMBER, AMBER_TEXT),
    "fail": ("Mistake", LOSS_RED, LOSS_TEXT),
    "skip": ("Not checked", ROW_BLUE, MUTED),
}
_SEVERITY: Final = {
    "error": ("Mistake", LOSS_RED, LOSS_TEXT),
    "warn": ("To check", AMBER, AMBER_TEXT),
    "info": ("Note", ROW_BLUE, NAVY),
}
_LINE_STATUS: Final = {
    "ok": ("OK", GREEN, GREEN_TEXT),
    "check": ("Check", AMBER, AMBER_TEXT),
    "problem": ("Mistake", LOSS_RED, LOSS_TEXT),
}


def _d(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _m(value: Any, places: int = 2) -> str:
    number = _d(value)
    return "—" if number is None else f"{number:,.{places}f}"


def _q(value: Any) -> str:
    number = _d(value)
    if number is None:
        return "—"
    if number == number.to_integral():
        return f"{number:,.0f}"
    return f"{number:,.4f}".rstrip("0").rstrip(".")


def _p(value: Any) -> str:
    number = _d(value)
    return "—" if number is None else f"{number:.1f}%"


def _when(value: datetime | None) -> str:
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(CLOCK).strftime("%d %b %Y, %H:%M")


def _model_name(who: str | None) -> str | None:
    if not who:
        return None
    model = who.split(":", 1)[-1]
    return {
        "claude-haiku-5-5": "Claude Haiku 5.5",
        "claude-sonnet-5-5": "Claude Sonnet 5.5",
        "claude-opus-5-5": "Claude Opus 5.5",
    }.get(model, model)


def _page(row: QuoteVerification):
    figures = row.figures
    logo = ImageReader(str(LOGO)) if LOGO.exists() else None
    footer = ImageReader(str(FOOTER)) if FOOTER.exists() else None

    def draw(canvas, doc) -> None:
        canvas.saveState()
        y = PAGE_H
        if logo is not None:
            canvas.drawImage(logo, MARGIN, y - 82, width=69, height=54, mask="auto")
            canvas.setFont("Helvetica", 6.6)
            canvas.setFillColor(FAINT)
            canvas.drawString(MARGIN + 3, y - 93, "w w w . h a m d a z . c o m")
        canvas.setFont("Helvetica-Bold", 9.4)
        canvas.setFillColor(NAVY)
        canvas.drawString(118, y - 41, ORG)
        canvas.setFont("Helvetica", 8.2)
        canvas.setFillColor(MUTED)
        for i, line in enumerate(ADDRESS):
            canvas.drawString(118, y - 56 - i * 12.3, line)

        canvas.setFont("Helvetica-Bold", 14)
        canvas.setFillColor(NAVY)
        canvas.drawRightString(PAGE_W - MARGIN, y - 45, "QUOTE VERIFICATION REPORT")
        rule_w, rule_h = 181.0, 2.4
        canvas.setFillColor(CYAN)
        canvas.rect(PAGE_W - MARGIN - rule_w, y - 53, rule_w * 0.62, rule_h, stroke=0, fill=1)
        canvas.setFillColor(MAGENTA)
        canvas.rect(
            PAGE_W - MARGIN - rule_w * 0.38, y - 53, rule_w * 0.38, rule_h, stroke=0, fill=1
        )
        canvas.setFont("Helvetica", 8.4)
        canvas.setFillColor(MUTED)
        canvas.drawRightString(
            PAGE_W - MARGIN, y - 68,
            f"Quote {figures.get('reference')}  |  Pass {row.revision}  |  "
            f"{figures.get('currency')}",
        )
        canvas.setFont("Helvetica-Bold", 8.4)
        canvas.setFillColor(INK)
        canvas.drawRightString(PAGE_W - MARGIN, y - 82, f"Checked {_when(row.created_at)}")
        if doc.page > 1:
            canvas.setFont("Helvetica", 7.5)
            canvas.setFillColor(FAINT)
            canvas.drawRightString(PAGE_W - MARGIN, y - 94, f"continued · page {doc.page}")
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(0.8)
        canvas.line(MARGIN, y - 100, PAGE_W - MARGIN, y - 100)

        if footer is not None:
            iw, ih = footer.getSize()
            fh = WIDTH * ih / iw
            canvas.drawImage(footer, MARGIN, 17, width=WIDTH, height=fh, mask="auto")
            canvas.setFont("Helvetica", 6.5)
            canvas.setFillColor(FAINT)
            canvas.drawString(
                MARGIN, 17 + fh + 4,
                f"Quote verification  ·  {figures.get('reference')}  ·  {figures.get('customer')}",
            )
            canvas.drawRightString(PAGE_W - MARGIN, 17 + fh + 4, f"Page {doc.page}")
        canvas.restoreState()

    return draw


def _pill(pair: tuple[str, Any, Any]) -> Pill:
    text, background, foreground = pair
    return Pill(text, background, foreground)


def _verdict_block(row: QuoteVerification) -> Table:
    figures = row.figures
    cur = figures.get("currency") or ""
    who = _model_name(row.ai_model)
    by = row.checked_by.display_name if row.checked_by else None
    facts = [
        f"<b>{_esc(figures.get('title'))}</b> for {_esc(figures.get('customer'))}",
        "Suppliers: " + _esc(", ".join(figures.get("suppliers") or []) or "none named"),
        "Checked by our recalculation"
        + (f" and {who}, reading the supplier's documents" if who else "")
        + (f" · run by {_esc(by)}" if by else ""),
    ]
    left = [
        _pill(_VERDICT.get(row.verdict, _VERDICT["check"])),
        Spacer(1, 4),
        Paragraph(_esc(row.summary), _style("v_sum", fontName="Helvetica-Bold", fontSize=9.6,
                                             leading=12.5, textColor=INK)),
        Spacer(1, 3),
        *[Paragraph(f, _style("v_fact", fontSize=7.8, leading=10, textColor=MUTED)) for f in facts],
    ]
    tiles = [
        ("Total incl. tax", f"{cur} {_m(figures.get('total'))}"),
        ("Landed cost", f"{cur} {_m(figures.get('landed'))}"),
        ("Margin", f"{_p(figures.get('margin_percent'))}  ({cur} {_m(figures.get('margin'))})"),
        (
            "Target / walk-away",
            f"{_p(figures.get('target_margin'))} / {_p(figures.get('walk_away'))}",
        ),
    ]
    right = Table(
        [[_cell(_esc(label).upper(), bold=True, colour=MUTED, size=6.4),
          _cell(_esc(value), bold=True, align="right", size=8.2)] for label, value in tiles],
        colWidths=[78, 120],
    )
    right.setStyle(TableStyle([
        ("LINEBELOW", (0, 0), (-1, -2), 0.5, LINE),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    block = Table([[left, right]], colWidths=[WIDTH - 210, 210])
    block.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.6, BOX),
        ("BACKGROUND", (0, 0), (-1, -1), PANEL),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))
    return block


def _overridden(row: QuoteVerification) -> Table | None:
    if row.sent_anyway_at is None:
        return None
    who = row.sent_anyway_by.display_name if row.sent_anyway_by else "Someone"
    count = sum(1 for f in row.findings if f.get("severity") == "error")
    text = (
        f"<b>Sent for approval with {count} mistake{'s' if count != 1 else ''} still open.</b> "
        f"{_esc(who)} chose to send it anyway on {_when(row.sent_anyway_at)}. "
        f"Read the mistakes below before approving."
    )
    box = Table([[Paragraph(text, _style("over", fontSize=8.2, leading=10.5,
                                          textColor=LOSS_TEXT))]], colWidths=[WIDTH])
    box.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), LOSS_RED),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
    ]))
    return box


def _table(rows: list[list[Any]], widths: list[float]) -> Table:
    table = Table(rows, colWidths=widths, repeatRows=1)
    style = TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), NAVY),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("LINEBELOW", (0, 1), (-1, -1), 0.5, LINE),
    ])
    for i in range(2, len(rows), 2):
        style.add("BACKGROUND", (0, i), (-1, i), ROW)
    table.setStyle(style)
    return table


def _checks_table(row: QuoteVerification) -> Table:
    rows: list[list[Any]] = [[_head("Check"), _head("Result"), _head("What was read")]]
    for check in row.checks:
        rows.append([
            _cell(_esc(check.get("label")), bold=True, size=7.8),
            _pill(_STATUS.get(check.get("status"), _STATUS["skip"])),
            _cell(_esc(check.get("detail")), colour=MUTED, size=7.4),
        ])
    return _table(rows, [190, 66, WIDTH - 256])


def _lines_table(row: QuoteVerification) -> Table:
    figures = row.figures
    cur = figures.get("currency") or ""
    rows: list[list[Any]] = [[
        _head("#"), _head("Item"), _head("Qty", "right"), _head("Supplier price", "right"),
        _head(f"Cost ({cur})", "right"), _head(f"Sell ({cur})", "right"),
        _head(f"Total ({cur})", "right"), _head("Margin", "right"), _head("Status"),
    ]]
    for line in figures.get("lines") or []:
        name = _esc(line.get("name"))
        part = line.get("part")
        item = f"{_esc(part)} · {name}" if part and part not in (line.get("name") or "") else name
        supplier_price = (
            f"{_esc(line.get('supplier_currency'))} {_m(line.get('supplier_price'))}"
            if line.get("supplier_price") is not None
            else "—"
        )
        rows.append([
            _cell(str(line.get("line")), size=7.4),
            _cell(item, size=7.4),
            _cell(f"{_q(line.get('quantity'))} {_esc(line.get('unit') or '')}".strip(),
                  align="right", size=7.4),
            _cell(supplier_price, align="right", size=7.4),
            _cell(_m(line.get("cost"), 4).rstrip("0").rstrip(".") if line.get("cost") else "—",
                  align="right", size=7.4),
            _cell(_m(line.get("rate")), align="right", size=7.4),
            _cell(_m(line.get("total")), align="right", size=7.4),
            _cell(_p(line.get("margin_percent")), align="right", size=7.4),
            _pill(_LINE_STATUS.get(line.get("status"), _LINE_STATUS["ok"])),
        ])
    return _table(rows, [14, WIDTH - 14 - 40 - 70 - 52 - 52 - 58 - 40 - 50, 40, 70, 52, 52, 58,
                         40, 50])


def _findings_table(findings: list[dict[str, Any]]) -> Table:
    rows: list[list[Any]] = [[_head(""), _head("Line"), _head("What was found")]]
    order = {"error": 0, "warn": 1, "info": 2}
    for f in sorted(findings, key=lambda f: (order.get(f.get("severity"), 3), f.get("line") or 0)):
        text = f"<b>{_esc(f.get('title'))}</b>"
        if f.get("detail"):
            text += f" — {_esc(f.get('detail'))}"
        rows.append([
            _pill(_SEVERITY.get(f.get("severity"), _SEVERITY["info"])),
            _cell(str(f.get("line") or "—"), size=7.6),
            _cell(text, size=7.6),
        ])
    return _table(rows, [58, 28, WIDTH - 86])


def _note(text: str):
    return Paragraph(_esc(text), _style("vnote", fontSize=7.4, leading=9.6, textColor=MUTED))


def filename_for(request: QuoteRequest) -> str:
    stem = report_mod.reference_of(request)
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in stem).strip("_") or "quote"
    return f"{safe}_Verification_Report.pdf"


def render(row: QuoteVerification) -> bytes:
    buffer = io.BytesIO()
    figures = row.figures
    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=MARGIN,
        rightMargin=MARGIN,
        topMargin=TOP,
        bottomMargin=BOTTOM,
        title=f"Quote verification — {figures.get('reference')}",
        author="Hamdaz",
        subject=figures.get("title") or "",
    )
    ours = [f for f in row.findings if f.get("source") != "ai"]
    theirs = [f for f in row.findings if f.get("source") == "ai"]
    story: list[Any] = [_verdict_block(row), Spacer(1, 6)]
    if (box := _overridden(row)) is not None:
        story += [box, Spacer(1, 6)]
    story += [
        SectionTitle("1. What was checked", WIDTH),
        _checks_table(row),
        Spacer(1, 7),
        SectionTitle("2. Line by line", WIDTH),
        _lines_table(row),
        Spacer(1, 7),
    ]
    section = 3
    if ours:
        story += [
            KeepTogether([SectionTitle(f"{section}. What our recalculation found", WIDTH),
                          _findings_table(ours)]),
            Spacer(1, 7),
        ]
        section += 1
    who = _model_name(row.ai_model)
    ai_title = f"{section}. Second check — {who}" if who else f"{section}. Second check"
    ai_story: list[Any] = [SectionTitle(ai_title, WIDTH)]
    if row.ai_summary:
        ai_story.append(Paragraph(_esc(row.ai_summary), _style(
            "ai_sum", fontSize=8.4, leading=11, textColor=INK)))
        ai_story.append(Spacer(1, 4))
    if theirs:
        ai_story.append(_findings_table(theirs))
    elif row.ai_model:
        ai_story.append(_note("Nothing further found on the supplier's documents."))
    if row.ai_note:
        ai_story.append(_note(row.ai_note))
    story += [KeepTogether(ai_story[:3]), *ai_story[3:], Spacer(1, 8)]
    story.append(_note(
        "Our code recalculates every figure; the AI reads the supplier's own documents and "
        "only its readings that our code confirmed are counted as mistakes. Its other "
        "observations are advice. If the quote changes after this check, run it again: this "
        "report shows the quote as it was at the time above."
    ))
    page = _page(row)
    document.build(story, onFirstPage=page, onLaterPages=page)
    return buffer.getvalue()
