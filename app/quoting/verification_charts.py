"""The verification report's drawings: views 1–4 and 6 of the approver plan.

Drawn with reportlab's own shapes, at the width they are given, from the
figures the check stored — never worked out here. Each returns a Drawing, a
flowable that sits in the story like a table.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from reportlab.graphics.shapes import Circle, Drawing, Line, Rect, String
from reportlab.lib import colors

INK = colors.HexColor("#22303f")
MUTED = colors.HexColor("#64727f")
RULE = colors.HexColor("#dde5ec")
SLATE = colors.HexColor("#0e5e80")
PALE = colors.HexColor("#9fc3d4")
PINK = colors.HexColor("#b8226a")
RED = colors.HexColor("#d62d2d")
FONT = "Helvetica"
BOLD = "Helvetica-Bold"


def _d(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0)


def _m(value: Any) -> str:
    return f"{_d(value):,.2f}"


def _fit(text: str, size: float, width: float) -> str:
    """Cut a label to the width it has, with an ellipsis."""
    from reportlab.pdfbase.pdfmetrics import stringWidth

    if stringWidth(text, FONT, size) <= width:
        return text
    while text and stringWidth(text + "…", FONT, size) > width:
        text = text[:-1]
    return text + "…"


def waterfall(steps: list[dict[str, Any]], width: float, currency: str) -> Drawing:
    """View 1: the sale, each part of the cost taken off it, the margin left."""
    height = 150.0
    top, bottom = 16.0, 26.0
    drawing = Drawing(width, height)
    total = max((_d(s["amount"]) for s in steps if s["kind"] == "total"), default=Decimal(1))
    scale = float(total) or 1.0

    def y(value: float) -> float:
        return bottom + (height - top - bottom) * (value / scale)

    slot = width / max(len(steps), 1)
    bar = min(92.0, slot * 0.56)
    run = 0.0
    for i, step in enumerate(steps):
        amount = float(_d(step["amount"]))
        if step["kind"] == "total":
            low, high, run = 0.0, amount, amount
            fill = INK if i == 0 else RED
        else:
            low, high = run + amount, run
            run = low
            fill = {"charge": PINK, "landed": PALE}.get(step["kind"], SLATE)
        x = i * slot + (slot - bar) / 2
        drawing.add(Rect(x, y(min(low, high)), bar, max(1.5, y(max(low, high)) - y(min(low, high))),
                         fillColor=fill, strokeColor=None))
        drawing.add(String(x + bar / 2, y(max(low, high)) + 4,
                           ("−" if amount < 0 else "") + _m(abs(amount)),
                           fontName=BOLD, fontSize=7.4, fillColor=INK, textAnchor="middle"))
        drawing.add(String(x + bar / 2, 8, _fit(step["label"], 7, slot - 4),
                           fontName=FONT, fontSize=7, fillColor=MUTED, textAnchor="middle"))
        if i < len(steps) - 1:
            drawing.add(Line(x + bar, y(run), (i + 1) * slot + (slot - bar) / 2, y(run),
                             strokeColor=MUTED, strokeWidth=0.5, strokeDashArray=[2, 2]))
    drawing.add(Line(0, bottom, width, bottom, strokeColor=INK, strokeWidth=0.6))
    drawing.add(String(width, height - 8, currency, fontName=FONT, fontSize=7,
                       fillColor=MUTED, textAnchor="end"))
    return drawing


def margins(lines: list[dict[str, Any]], walk_away: Any, width: float) -> Drawing:
    """View 2: each line's margin as costed, and on the supplier's price alone."""
    rows = [
        (line, _d(line.get("margin_percent")), _d(line.get("before_charges_percent")))
        for line in lines
        if line.get("margin_percent") is not None
    ][:14]
    row_h, head = 15.0, 16.0
    height = head + row_h * len(rows) + 14
    drawing = Drawing(width, height)
    label_w = min(150.0, width * 0.38)
    values = [float(v) for _, a, b in rows for v in (a, b)] + [float(_d(walk_away))]
    high = max(40.0, max(values, default=40.0) + 5)
    low = min(0.0, min(values, default=0.0))
    left, right = label_w + 6, width - 70

    def x(value: float) -> float:
        return left + (right - left) * ((value - low) / (high - low))

    walk = float(_d(walk_away))
    drawing.add(Line(x(walk), 10, x(walk), height - head + 6, strokeColor=RED,
                     strokeWidth=0.8, strokeDashArray=[3, 2]))
    drawing.add(String(x(walk), height - head + 9, f"walk-away {walk:g}%", fontName=FONT,
                       fontSize=6.8, fillColor=RED, textAnchor="middle"))
    for i, (line, shown, real) in enumerate(rows):
        yy = height - head - (i + 1) * row_h + 4
        name = f"{line['line']}  {line.get('name') or ''}"
        drawing.add(String(0, yy - 2.5, _fit(name, 7.2, label_w), fontName=FONT, fontSize=7.2,
                           fillColor=INK))
        drawing.add(Line(left, yy, right, yy, strokeColor=RULE, strokeWidth=0.5))
        if line.get("before_charges_percent") is not None:
            drawing.add(Line(x(float(shown)), yy, x(float(real)), yy, strokeColor=PALE,
                             strokeWidth=2.2))
            drawing.add(Circle(x(float(real)), yy, 3.2, fillColor=PINK, strokeColor=None))
        drawing.add(Circle(x(float(shown)), yy, 3.2, fillColor=SLATE, strokeColor=None))
        text = f"{shown:.1f}%" + (
            f" → {real:.1f}%" if line.get("before_charges_percent") is not None else ""
        )
        drawing.add(String(width, yy - 2.5, text, fontName=BOLD, fontSize=7.2, fillColor=INK,
                           textAnchor="end"))
    drawing.add(Circle(4, 4, 3, fillColor=SLATE, strokeColor=None))
    drawing.add(String(10, 1.5, "as costed", fontName=FONT, fontSize=6.8, fillColor=MUTED))
    drawing.add(Circle(60, 4, 3, fillColor=PINK, strokeColor=None))
    drawing.add(String(66, 1.5, "on the supplier's price, before charges", fontName=FONT,
                       fontSize=6.8, fillColor=MUTED))
    return drawing


def cost_mix(parts: list[dict[str, Any]], width: float) -> Drawing:
    """View 3: the landed cost as one bar, by what it is made of."""
    height = 22 + 11 * max(1, len(parts))
    drawing = Drawing(width, height)
    total = sum((_d(p["amount"]) for p in parts), Decimal(0)) or Decimal(1)
    x = 0.0
    for part in parts:
        w = float(_d(part["amount"]) / total) * width
        fill = {"charge": PINK, "landed": PALE}.get(part["kind"], SLATE)
        drawing.add(Rect(x, height - 14, max(w, 0.8), 12, fillColor=fill, strokeColor=None))
        x += w
    for i, part in enumerate(parts):
        lx, ly = 0.0, height - 28 - i * 11
        fill = {"charge": PINK, "landed": PALE}.get(part["kind"], SLATE)
        drawing.add(Rect(lx, ly, 6, 6, fillColor=fill, strokeColor=None))
        text = f"{part['label']} {_m(part['amount'])} ({_d(part.get('share')):.1f}%)"
        drawing.add(String(lx + 9, ly + 0.5, _fit(text, 7, width - 12), fontName=FONT,
                           fontSize=7, fillColor=INK))
    return drawing


def headroom(view: dict[str, Any], width: float, currency: str) -> Drawing:
    """View 4: the quoted price on a line from the loss point to the walk-away."""
    height = 64.0
    drawing = Drawing(width, height)
    loss, sale, walk = (float(_d(view.get(k))) for k in ("landed", "sale", "walk_away_price"))
    low = loss - (max(sale, walk) - loss) * 0.08
    high = max(sale, walk) + (max(sale, walk) - loss) * 0.08

    def x(value: float) -> float:
        return (value - low) / ((high - low) or 1) * width

    mid = 36.0
    drawing.add(Line(0, mid, width, mid, strokeColor=RULE, strokeWidth=1))
    drawing.add(Rect(x(loss), mid - 2.5, max(1, x(sale) - x(loss)), 5, fillColor=SLATE,
                     strokeColor=None))
    drawing.add(Line(x(loss), mid - 9, x(loss), mid + 9, strokeColor=INK, strokeWidth=1.2))
    drawing.add(Line(x(walk), mid - 9, x(walk), mid + 9, strokeColor=RED, strokeWidth=1.2,
                     strokeDashArray=[3, 2]))
    drawing.add(Circle(x(sale), mid, 4.5, fillColor=RED if sale < walk else SLATE,
                       strokeColor=colors.white, strokeWidth=1))
    drawing.add(String(x(loss), mid + 13, f"Loss below {_m(loss)}", fontName=FONT, fontSize=7,
                       fillColor=INK, textAnchor="start"))
    drawing.add(String(x(walk), mid + 13, f"Walk-away {_m(walk)}", fontName=FONT, fontSize=7,
                       fillColor=RED, textAnchor="end" if walk > sale else "start"))
    to_loss = view.get("to_loss_percent")
    to_walk = _d(view.get("to_walk_away_percent"))
    first = f"Quoted {currency} {_m(sale)}: up to {_d(to_loss):.1f}% off before a loss."
    second = (
        f"Already {abs(to_walk):.1f}% under the walk-away price." if to_walk < 0
        else f"{to_walk:.1f}% off reaches the walk-away."
    )
    drawing.add(String(0, 13, _fit(first, 7.2, width), fontName=FONT, fontSize=7.2,
                       fillColor=INK))
    drawing.add(String(0, 3, _fit(second, 7.2, width), fontName=FONT, fontSize=7.2,
                       fillColor=RED if to_walk < 0 else INK))
    return drawing
