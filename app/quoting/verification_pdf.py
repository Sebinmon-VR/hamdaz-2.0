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

import contextlib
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
from app.quoting import verification_charts as charts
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
GAP_PINK = colors.HexColor("#fdf0f6")
GAP_TEXT = colors.HexColor("#b8226a")
#: The office the report is read in: times are printed in its clock.
CLOCK: Final = ZoneInfo("Asia/Dubai")

_VERDICT: Final = {
    "ok": ("No problems found", GREEN, GREEN_TEXT),
    "check": ("Check before approving", AMBER, AMBER_TEXT),
    "problem": ("Mistakes found", LOSS_RED, LOSS_TEXT),
    "gap": ("Margin gap — explain before approving", GAP_PINK, GAP_TEXT),
}
_STATUS: Final = {
    "pass": ("Passed", GREEN, GREEN_TEXT),
    "warn": ("To check", AMBER, AMBER_TEXT),
    "fail": ("Mistake", LOSS_RED, LOSS_TEXT),
    "gap": ("Margin gap", GAP_PINK, GAP_TEXT),
    "skip": ("Not checked", ROW_BLUE, MUTED),
}
_SEVERITY: Final = {
    "error": ("Mistake", LOSS_RED, LOSS_TEXT),
    "gap": ("Margin gap", GAP_PINK, GAP_TEXT),
    "warn": ("To check", AMBER, AMBER_TEXT),
    "info": ("Note", ROW_BLUE, NAVY),
}
_LINE_STATUS: Final = {
    "ok": ("OK", GREEN, GREEN_TEXT),
    "check": ("Check", AMBER, AMBER_TEXT),
    "problem": ("Mistake", LOSS_RED, LOSS_TEXT),
    "gap": ("Margin gap", GAP_PINK, GAP_TEXT),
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
    built = figures.get("build_up") or {}
    tiles = [
        ("Sale before tax", f"{cur} {_m(built.get('sale') or figures.get('sub_total'))}"),
        ("Total incl. tax", f"{cur} {_m(figures.get('total'))}"),
    ]
    if built.get("supplier_goods") is not None:
        tiles += [
            ("Supplier's prices", f"{cur} {_m(built.get('supplier_goods'))}"),
            ("+ Charges in our costs", f"{cur} {_m(built.get('charges_in_cost'))}"),
        ]
    tiles += [
        ("Landed cost", f"{cur} {_m(figures.get('landed'))}"),
        (
            "Margin as costed",
            f"{_p(figures.get('margin_percent'))}  ({cur} {_m(figures.get('margin'))})",
        ),
    ]
    if built.get("before_charges") is not None:
        tiles.append((
            "Margin before charges",
            f"{_p(built.get('before_charges_percent'))}  "
            f"({cur} {_m(built.get('before_charges'))})",
        ))
    tiles.append((
        "Target / walk-away",
        f"{_p(figures.get('target_margin'))} / {_p(figures.get('walk_away'))}",
    ))
    right = Table(
        [[_cell(_esc(label).upper(), bold=True, colour=MUTED, size=6.4),
          _cell(_esc(value), bold=True, align="right", size=8.2)] for label, value in tiles],
        colWidths=[92, 126],
    )
    right.setStyle(TableStyle([
        ("LINEBELOW", (0, 0), (-1, -2), 0.5, LINE),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    block = Table([[left, right]], colWidths=[WIDTH - 228, 228])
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


def _explained(row: QuoteVerification) -> Table | None:
    """The sender's answer to the margin gaps, where the approver reads first."""
    explained = (row.figures or {}).get("explanation") or {}
    if not explained.get("text"):
        return None
    when = None
    with contextlib.suppress(TypeError, ValueError):
        when = _when(datetime.fromisoformat(str(explained.get("at"))))
    text = (
        f"<b>Margin gap explained by {_esc(explained.get('by') or 'the sender')}"
        f"{f' on {when}' if when else ''}:</b> {_esc(explained.get('text'))}"
    )
    box = Table([[Paragraph(text, _style("why", fontSize=8.2, leading=10.5,
                                          textColor=GAP_TEXT))]], colWidths=[WIDTH])
    box.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), GAP_PINK),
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


def _legacy_lines_table(row: QuoteVerification) -> Table:
    """The line table of a check stored before the cost build-up."""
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


def _item(line: dict[str, Any]) -> str:
    name = _esc(line.get("name"))
    part = line.get("part")
    return f"{_esc(part)} · {name}" if part and part not in (line.get("name") or "") else name


def _total_style(table: Table) -> Table:
    table.setStyle(TableStyle([
        ("LINEABOVE", (0, -1), (-1, -1), 1.0, NAVY),
        ("BACKGROUND", (0, -1), (-1, -1), PANEL),
    ]))
    return table


def _build_up_table(row: QuoteVerification) -> Table:
    """Each line's cost, explained: the supplier's printed price (and the
    other items it covers), the charge on top, and what we costed."""
    figures = row.figures
    cur = figures.get("currency") or ""
    built = figures.get("build_up") or {}
    rows: list[list[Any]] = [[
        _head("#"), _head("Item"), _head("Qty", "right"),
        _head("Supplier's items (printed, before tax)"), _head("Supplier", "right"),
        _head("+ Charge", "right"), _head(f"= Cost ({cur})", "right"),
        _head("Landed", "right"), _head("Status"),
    ]]
    for line in figures.get("lines") or []:
        supplied = line.get("supplier_items") or []
        if supplied:
            parts = "<br/>".join(
                f"{_esc(s.get('part') or str(s.get('description') or '')[:28])} "
                f"{_esc(line.get('supplier_currency') or '')} {_m(s.get('printed'))}"
                + (" <font color='#8593a1'>(bundled)</font>" if s.get("role") == "bundle" else "")
                for s in supplied
            )
        else:
            parts = "<font color='#8593a1'>no supplier row</font>"
        note = line.get("charge_note") or ""
        charge = _m(line.get("charge_each"))
        if note and not note.startswith("+"):
            charge += f"<br/><font size='6' color='#a32d2d'>{_esc(note)}</font>"
        rows.append([
            _cell(str(line.get("line")), size=7.2),
            _cell(_item(line), size=7.2),
            _cell(f"{_q(line.get('quantity'))} {_esc(line.get('unit') or '')}".strip(),
                  align="right", size=7.2),
            _cell(parts, size=7.0),
            _cell(_m(line.get("supplier_each")), align="right", size=7.2),
            _cell(charge, align="right", size=7.2),
            _cell(_m(line.get("cost")), align="right", size=7.2, bold=True),
            _cell(_m(line.get("landed")), align="right", size=7.2),
            _pill(_LINE_STATUS.get(line.get("status"), _LINE_STATUS["ok"])),
        ])
    rows.append([
        _cell("", size=7.2), _cell("<b>Totals</b> (for the quantities)", size=7.2), "", "",
        _cell(f"<b>{_m(built.get('supplier_goods'))}</b>", align="right", size=7.2),
        _cell(f"<b>{_m(built.get('charges_in_cost'))}</b>", align="right", size=7.2),
        _cell(f"<b>{_m(built.get('goods_costed'))}</b>", align="right", size=7.2),
        _cell(f"<b>{_m(figures.get('landed'))}</b>", align="right", size=7.2), "",
    ])
    widths = [14, 100, 36, 124, 50, 48, 56, 52, 0]
    widths[-1] = WIDTH - sum(widths[:-1])
    return _total_style(_table(rows, widths))


def _margins_table(row: QuoteVerification) -> Table:
    """What each line makes: on its landed cost, as the quote is costed, and
    on the supplier's price alone, before any charge we added."""
    figures = row.figures
    cur = figures.get("currency") or ""
    built = figures.get("build_up") or {}
    rows: list[list[Any]] = [[
        _head("#"), _head("Item"), _head(f"Sell ({cur})", "right"),
        _head("Line total", "right"), _head("Margin / unit", "right"),
        _head("Line margin", "right"), _head("Margin %", "right"),
        _head("Before charges", "right"), _head("Before charges %", "right"),
    ]]
    for line in figures.get("lines") or []:
        rows.append([
            _cell(str(line.get("line")), size=7.2),
            _cell(_item(line), size=7.2),
            _cell(_m(line.get("rate")), align="right", size=7.2),
            _cell(_m(line.get("total")), align="right", size=7.2),
            _cell(_m(line.get("margin_each")), align="right", size=7.2),
            _cell(_m(line.get("margin_total")), align="right", size=7.2, bold=True),
            _cell(_p(line.get("margin_percent")), align="right", size=7.2, bold=True),
            _cell(_m(line.get("before_charges_total")), align="right", size=7.2),
            _cell(_p(line.get("before_charges_percent")), align="right", size=7.2),
        ])
    sale = built.get("sale") or figures.get("sub_total")
    rows.append([
        _cell("", size=7.2), _cell("<b>Quote</b>", size=7.2), "",
        _cell(f"<b>{_m(sale)}</b>", align="right", size=7.2),
        "",
        _cell(f"<b>{_m(figures.get('margin'))}</b>", align="right", size=7.2),
        _cell(f"<b>{_p(figures.get('margin_percent'))}</b>", align="right", size=7.2),
        _cell(f"<b>{_m(built.get('before_charges'))}</b>", align="right", size=7.2),
        _cell(f"<b>{_p(built.get('before_charges_percent'))}</b>", align="right", size=7.2),
    ])
    widths = [14, 0, 56, 60, 56, 62, 48, 62, 62]
    widths[1] = WIDTH - sum(widths)
    return _total_style(_table(rows, widths))


_READ_STATUS: Final = {
    "agrees": ("Agrees", GREEN, GREEN_TEXT),
    "read with tax": ("Tax taken out", AMBER, AMBER_TEXT),
    "differs": ("Differs", LOSS_RED, LOSS_TEXT),
    "not on the document": ("Not seen", ROW_BLUE, MUTED),
}


def _documents(row: QuoteVerification) -> list[Any]:
    """Each supplier's document as it was read: our reading, the second
    reader's, the price used, and the document's charges and terms."""
    out: list[Any] = []
    for doc in row.figures.get("documents") or []:
        cur = doc.get("currency") or ""
        heading = f"<b>{_esc(doc.get('supplier'))}</b> ({_esc(cur)})"
        if doc.get("total"):
            heading += f" · their total before tax {_esc(cur)} {_m(doc.get('total'))}"
        if doc.get("tax_in_reading"):
            heading += f" · our reading had {_p(doc.get('tax_in_reading'))} tax in its prices"
        out.append(Paragraph(heading, _style("doc_h", fontSize=8, leading=10.5, textColor=INK)))
        out.append(Spacer(1, 2))
        rows: list[list[Any]] = [[
            _head("Row"), _head("Part / description"), _head("Qty", "right"),
            _head("Our reading", "right"), _head("Their document", "right"),
            _head("Used", "right"), _head(""),
        ]]
        for r in doc.get("rows") or []:
            desc = _esc(r.get("part") or "")
            if r.get("description"):
                desc += f" {_esc(str(r.get('description'))[:70])}"
            status = r.get("status") or ""
            rows.append([
                _cell(str(r.get("row")), size=7.0),
                _cell(desc.strip(), size=7.0),
                _cell(_q(r.get("quantity")), align="right", size=7.0),
                _cell(_m(r.get("read")), align="right", size=7.0),
                _cell(_m(r.get("seen")), align="right", size=7.0),
                _cell(_m(r.get("printed")), align="right", size=7.0, bold=True),
                _pill(_READ_STATUS[status]) if status in _READ_STATUS else "",
            ])
        widths = [28, 0, 34, 62, 66, 58, 66]
        widths[1] = WIDTH - sum(widths)
        out.append(_table(rows, widths))
        extra = []
        charges = doc.get("charges") or []
        if charges:
            listed = ", ".join(f"{_esc(c['label'])} {_m(c['amount'])}" for c in charges)
        else:
            listed = "none" if doc.get("read_twice") else "not read"
        extra.append(f"Charges on their document: {listed}")
        terms = {k: v for k, v in (doc.get("terms") or {}).items() if v}
        if terms:
            extra.append(" · ".join(f"{k.capitalize()}: {_esc(v)}" for k, v in terms.items()))
        for text in extra:
            out.append(Paragraph(text, _style("doc_x", fontSize=7.2, leading=9.4,
                                              textColor=MUTED)))
        out.append(Spacer(1, 6))
    return out


def _glance(row: QuoteVerification) -> list[Any]:
    """Views 1–6: where the money goes, the margins two ways, the cost mix,
    the discount headroom, the other offers, and the risks — drawn."""
    figures = row.figures
    views = figures.get("insights") or {}
    if not views:
        return []
    cur = figures.get("currency") or ""
    half = (WIDTH - 14) / 2
    out: list[Any] = []
    if views.get("waterfall"):
        out += [
            Paragraph("<b>Where the money goes</b>", _style("g_h", fontSize=8.2, leading=11)),
            charts.waterfall(views["waterfall"], WIDTH, cur),
            Spacer(1, 4),
        ]
    left: list[Any] = [
        Paragraph("<b>Margin by line, two ways</b>", _style("g_h", fontSize=8.2, leading=11)),
        charts.margins(figures.get("lines") or [], figures.get("walk_away"), half),
    ]
    right: list[Any] = []
    if views.get("cost_mix"):
        right += [
            Paragraph("<b>What the landed cost is made of</b>",
                      _style("g_h", fontSize=8.2, leading=11)),
            charts.cost_mix(views["cost_mix"], half),
            Spacer(1, 6),
        ]
    if views.get("headroom"):
        right += [
            Paragraph("<b>How far a discount can go</b>", _style("g_h", fontSize=8.2, leading=11)),
            charts.headroom(views["headroom"], half, cur),
        ]
    pair = Table([[left, "", right]], colWidths=[half, 14, half])
    pair.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    out += [pair, Spacer(1, 6)]
    risks = views.get("risks") or []
    if risks:
        pills = [
            _pill((r["label"][:48], LOSS_RED if r.get("level") == "high" else ROW_BLUE,
                   LOSS_TEXT if r.get("level") == "high" else NAVY))
            for r in risks
        ]
        per = 3
        grid = [pills[i:i + per] + [""] * (per - len(pills[i:i + per]))
                for i in range(0, len(pills), per)]
        table = Table(grid, colWidths=[WIDTH / per] * per)
        table.setStyle(TableStyle([
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ]))
        out += [Paragraph("<b>Risks and dates</b>", _style("g_h", fontSize=8.2, leading=11)),
                table, Spacer(1, 4)]
    offers = views.get("offers")
    if offers and offers.get("lines"):
        rows: list[list[Any]] = [[
            _head("Line"), _head("Chosen"), _head("Cheapest"), _head("Dearest"),
        ]]
        for o in offers["lines"]:
            rows.append([
                _cell(f"{o['line']} {_esc(o['name'])[:40]}", size=7.2),
                _priced(o["chosen"], o.get("chosen_supplier")),
                _priced(o["cheapest"], o.get("cheapest_supplier")),
                _priced(o["dearest"], o.get("dearest_supplier")),
            ])
        out += [
            Paragraph(
                f"<b>The chosen supplier against the other {offers['suppliers'] - 1} offer(s)</b>"
                f" · cheapest everywhere would save {_esc(cur)} {_m(offers.get('saving'))}",
                _style("g_h", fontSize=8.2, leading=11)),
            _table(rows, [WIDTH - 3 * 130, 130, 130, 130]),
            Spacer(1, 4),
        ]
    return out


def _priced(amount: Any, who: str | None):
    name = _esc(who or "")[:18]
    return _cell(f"{_m(amount)} <font color='#64727f'>{name}</font>", align="right", size=7.2)


_OUTCOME: Final = {"won": "Won", "lost": "Lost", "open": "Open"}


def _history(row: QuoteVerification) -> list[Any]:
    """Views 7–10: the win chance, the customer, the same items before, and
    the supplier's record — each with the number of quotes behind it."""
    history = row.figures.get("history") or {}
    if not history:
        return []
    cur = row.figures.get("currency") or ""
    out: list[Any] = []
    text = _style("h_t", fontSize=7.8, leading=10.4, textColor=INK)
    chance = history.get("chance")
    if chance:
        pct = _d(chance.get("probability")) * 100
        out.append(Paragraph(
            f"<b>Chance of winning: {pct:.0f}%.</b> This customer: "
            f"{chance.get('customer_won') or 0} won of {chance.get('customer_decided') or 0} "
            f"decided; all customers: {float(chance.get('organisation_baseline') or 0) * 100:.0f}% "
            f"of {chance.get('organisation_decided') or 0}. {_esc(chance.get('note') or '')}",
            text))
        out.append(Spacer(1, 4))
    margins = history.get("margins") or {}
    if margins:
        if margins.get("enough"):
            rows: list[list[Any]] = [[_head("Margin"), _head("Won", "right"),
                                      _head("Decided", "right"), _head("Win rate", "right")]]
            for band in margins.get("bands") or []:
                if not band["decided"]:
                    continue
                rate = band["won"] / band["decided"] * 100
                mark = " ◀ this quote" if band["band"] == margins.get("this_band") else ""
                rows.append([_cell(f"{band['band']}{mark}", size=7.4),
                             _cell(str(band["won"]), align="right", size=7.4),
                             _cell(str(band["decided"]), align="right", size=7.4),
                             _cell(f"{rate:.0f}%", align="right", size=7.4, bold=True)])
            out += [Paragraph("<b>How our past quotes did at each margin</b>", text),
                    _table(rows, [WIDTH - 3 * 80, 80, 80, 80]), Spacer(1, 4)]
        else:
            out += [_note(
                f"Win rate by margin: not drawn — only {margins.get('decided', 0)} of our quotes "
                f"have a decided outcome in Zoho so far (it needs 10)."), Spacer(1, 4)]
    customer = history.get("customer")
    if customer:
        rows = [[_head(_esc(customer.get("name") or "This customer")), _head("Quotes", "right"),
                 _head("Won", "right"), _head("Lost", "right"), _head("Open", "right"),
                 _head(f"Won value ({cur})", "right")]]
        for label, key in (("All time, in Zoho", "all"), ("Last 12 months", "last_12_months")):
            c = customer.get(key) or {}
            rows.append([_cell(label, size=7.4)] + [
                _cell(str(c.get(k, 0)), align="right", size=7.4)
                for k in ("quotes", "won", "lost", "open")
            ] + [_cell(_m(c.get("won_value")), align="right", size=7.4)])
        ours = customer.get("ours") or {}
        out += [_table(rows, [WIDTH - 4 * 52 - 96, 52, 52, 52, 52, 96]),
                _note(f"In our system: {ours.get('quotes', 0)} other quote(s) for this customer; "
                      f"{ours.get('came_back_for_discount', 0)} came back for a discount."),
                Spacer(1, 4)]
    items = history.get("items") or []
    if items:
        rows = [[_head("Line / quoted before"), _head("Date"), _head("Customer"),
                 _head("Cost", "right"), _head("Sold at", "right"), _head("Margin", "right"),
                 _head("Outcome")]]
        for item in items:
            rows.append([_cell(f"<b>{item['line']} {_esc(item.get('part') or '')}</b>", size=7.2),
                         "", "", "", "", "", ""])
            for past in item["past"]:
                rows.append([
                    _cell(_esc(past.get("reference") or "—"), size=7.2),
                    _cell(_esc(past.get("date") or ""), size=7.2),
                    _cell(_esc((past.get("customer") or "")[:26]), size=7.2),
                    _cell(_m(past.get("cost")), align="right", size=7.2),
                    _cell(_m(past.get("sell")), align="right", size=7.2),
                    _cell(_p(past.get("margin_percent")), align="right", size=7.2),
                    _cell(_OUTCOME.get(past.get("outcome") or "", "—"), size=7.2),
                ])
        out += [Paragraph("<b>The same items, quoted before</b>", text),
                _table(rows, [96, 58, WIDTH - 96 - 58 - 3 * 62 - 50, 62, 62, 62, 50]),
                Spacer(1, 4)]
    else:
        out += [_note("None of these part numbers was quoted before."), Spacer(1, 4)]
    suppliers = history.get("suppliers") or []
    if suppliers:
        rows = [[_head("Supplier"), _head("On earlier quotes", "right"),
                 _head("Chosen", "right"), _head("Won", "right"), _head("Lost", "right"),
                 _head("Earlier prices for these parts")]]
        for sup in suppliers:
            prices = ", ".join(
                f"{_esc(pr['part'])} {_m(pr['price'])} ({_esc(pr.get('date') or '')})"
                for pr in (sup.get("earlier_prices") or [])[-4:]
            ) or "none"
            rows.append([_cell(_esc(sup["name"]), size=7.2),
                         _cell(str(sup["quoted"]), align="right", size=7.2),
                         _cell(str(sup["chosen"]), align="right", size=7.2),
                         _cell(str(sup["won"]), align="right", size=7.2),
                         _cell(str(sup["lost"]), align="right", size=7.2),
                         _cell(prices, size=7.0)])
        out += [Paragraph("<b>The supplier's track record</b>", text),
                _table(rows, [110, 62, 46, 38, 38, WIDTH - 110 - 62 - 46 - 76])]
    if history.get("zoho") and history["zoho"] != "ok":
        out.append(_note(history["zoho"]))
    return out


def _d(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0)


def _findings_table(findings: list[dict[str, Any]]) -> Table:
    rows: list[list[Any]] = [[_head(""), _head("Line"), _head("What was found")]]
    order = {"error": 0, "gap": 1, "warn": 2, "info": 3}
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
    if (why := _explained(row)) is not None:
        story += [why, Spacer(1, 6)]
    section = 1
    glance = _glance(row)
    if glance:
        story += [SectionTitle(f"{section}. At a glance", WIDTH), Spacer(1, 2), *glance,
                  Spacer(1, 5)]
        section += 1
    story += [
        SectionTitle(f"{section}. What was checked", WIDTH),
        _checks_table(row),
        Spacer(1, 7),
    ]
    section += 1
    if figures.get("build_up"):
        story += [
            KeepTogether([SectionTitle(f"{section}. Cost build-up by line (a unit)", WIDTH),
                          _build_up_table(row)]),
            Spacer(1, 7),
            KeepTogether([SectionTitle(f"{section + 1}. Margin by line", WIDTH),
                          _margins_table(row)]),
            Spacer(1, 7),
        ]
        section += 2
        documents = _documents(row)
        if documents:
            story += [
                SectionTitle(f"{section}. The supplier's quote, read twice", WIDTH),
                Spacer(1, 2),
                *documents,
            ]
            section += 1
    else:
        story += [
            SectionTitle(f"{section}. Line by line", WIDTH),
            _legacy_lines_table(row),
            Spacer(1, 7),
        ]
        section += 1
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
    history = _history(row)
    if history:
        story += [SectionTitle(f"{section + 1}. History", WIDTH), Spacer(1, 2), *history,
                  Spacer(1, 8)]
    story.append(_note(
        "Our code recalculates every figure. Each cost is explained as the supplier's price as "
        "printed, before tax, plus the charge added to the lines and any supplier items a line "
        "covers; only what is left over is a mistake. Margin as costed is on the landed cost; "
        "before charges is on the supplier's price alone. The AI reads the supplier's own "
        "documents again — our code compares its reading with ours — and its other "
        "observations are advice. If the quote changes after this check, run it again: this "
        "report shows the quote as it was at the time above."
    ))
    page = _page(row)
    document.build(story, onFirstPage=page, onLaterPages=page)
    return buffer.getvalue()
