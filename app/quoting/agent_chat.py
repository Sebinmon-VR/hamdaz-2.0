"""The quote agent's chat: what was typed, answered from the quote's own data.

The page sends the conversation so far; this builds the facts of the quote as
the page shows them, asks a text model (the free tiers first, Claude after, as
``llm.TextModel.ask`` does) for a reply and a list of changes, and checks that
list before it leaves: only the kinds below, with sane values. The page makes
each change through its own fields and saves with its own Save, so nothing here
writes to the quote.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

#: What the agent may ask the page to do. Nothing sends, approves, or writes to Zoho.
KINDS = {
    "margin", "selling_price", "freight", "documentation", "duty_rate", "duty_amount",
    "add_cost", "edit_cost", "remove_cost", "delivery_terms", "valid_until",
    "run_check", "point_send", "undo",
}
_NUMERIC = {"margin", "selling_price", "freight", "documentation", "duty_rate"}

SYSTEM = """You are the quote agent on Hamdaz's quote page (an ERP for IT and AV supply quotes in
the UAE). The person is presales staff working one quote. Answer from the QUOTE FACTS given;
never invent a figure, a supplier term or a date that is not there. If something is not in the
facts, say you don't have it.

You can change the quote only by listing actions; the page then makes each change in its own
fields and saves. So never say a change is done: say what you will do ("I'll set the margin to
25%."). Use the conversation for words like "it", "that", "the same", "again": they mean what
was last changed or talked about. If a request is unclear, ask one short question and list no
actions. Don't repeat the question back.

Never send the quote for approval, approve it, or write to Zoho: for "send it", use point_send
and say that click stays with them. Prices are in the quote's currency, two decimals. Margin is
the share of the selling price kept: selling = landed / (1 - margin). Keep replies short and
plain: one to three sentences, or a short list with "- " lines when listing. No headings, no
bold, no emojis.

Answer with ONE JSON object and nothing else:
{"reply": "<what you say>", "actions": [<zero or more actions>]}

Actions (use exactly these shapes):
{"kind":"margin","value":25}
  margin % on every costed line (0 to 99.9)
{"kind":"selling_price","value":2400}
  a total selling price before VAT; the page works out the margin
{"kind":"freight","value":150}
  our freight charge (0 = none in our cost)
{"kind":"documentation","value":50}
  documentation charges
{"kind":"duty_rate","value":5}
  customs duty % on the value on arrival (0 = no duty)
{"kind":"duty_amount","value":60}
  a fixed duty figure instead of the rate (null clears it)
{"kind":"add_cost","label":"Packing","amount":70,"stage":"origin"}
  a new cost row; stage origin = before arrival, destination = after arrival
{"kind":"edit_cost","label":"Packing","amount":80}
  change an existing cost row; match its label from the facts
{"kind":"remove_cost","label":"Packing"}
  remove an existing cost row
{"kind":"delivery_terms","value":"12 to 13 weeks from PO"}
{"kind":"valid_until","value":"2027-02-02"}
  the quote's validity date, ISO; work it out from TODAY
{"kind":"run_check"}
  run the verification check (our recalculation and an AI read of the supplier documents;
  about a minute)
{"kind":"point_send"}
  point at the Send for approval button
{"kind":"undo"}
  undo the agent's last change

Add a cost row only when no row with that label exists; otherwise edit it. A charge the
supplier or the customer covers is not our cost: add nothing, and say it should be confirmed
in writing."""


def _n(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(Decimal(str(v).replace(",", "").strip()))
    except (InvalidOperation, ValueError):
        return None


def _s(v: Any) -> str:
    if v is None:
        return "-"
    if isinstance(v, (date, datetime)):
        return v.isoformat()[:10]
    return str(v)


def _g(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def _offer(o: Any) -> str:
    return (
        f"SUPPLIER OFFER: {_g(o, 'supplier_name')} · quote {_g(o, 'quote_number') or '-'}"
        f" · {_g(o, 'currency')} at {_s(_g(o, 'fx_rate'))} · total {_s(_g(o, 'quoted_total'))}"
        f" · terms {_g(o, 'incoterms') or '-'} · delivery {_g(o, 'delivery_time') or '-'}"
        f" · holds price {_g(o, 'validity') or '-'} · payment {_g(o, 'payment_terms') or '-'}"
        f" · warranty {_g(o, 'warranty') or '-'} · contact {_g(o, 'contact') or '-'}"
    )


def facts(out: Any, latest: Any, notes: list[str], today: date) -> str:
    """The quote as the page shows it, as short lines the model can quote back."""
    cur = _g(out, "currency") or "AED"
    sale = _n(_g(out, "total_excl_tax")) or 0.0
    landed = _n(_g(_g(_g(out, "bid"), "landed"), "total")) or 0.0
    pct = (sale - landed) / sale * 100 if sale else 0.0
    lines = [
        f"TODAY: {today.isoformat()}",
        f"Quote: {_g(out, 'reference') or ''} {_g(out, 'title') or ''}"
        f" · status {_g(out, 'status')} · currency {cur}",
        f"Customer: {_g(out, 'customer_name') or '-'} · RFP {_g(out, 'rfp_number') or '-'}"
        f" · they ask {_g(out, 'incoterm_required') or '-'} {_g(out, 'incoterm_place') or ''}",
        f"Closing date: {_s(_g(out, 'cf_bcd'))}"
        f" · customer wants delivery by {_s(_g(out, 'requested_delivery_date'))}"
        f" · RFP validity {_s(_g(out, 'bid_validity_days'))} days",
        f"Figures ({cur}): landed cost {landed:.2f} · selling before VAT {sale:.2f}"
        f" · VAT {_s(_g(out, 'tax_total'))} · total {_s(_g(out, 'total'))}"
        f" · gross margin {pct:.1f}%",
        f"Margin set on the lines: {_s(_g(out, 'target_markup_percent'))}%"
        f" · walk-away {_s(_g(out, 'walk_away_margin_percent'))}%"
        f" · comfortable {_s(_g(out, 'comfortable_margin_percent'))}%"
        f" · win chance estimate {_s(_g(out, 'win_probability'))}",
        f"Freight charges: {_s(_g(out, 'freight_charges'))}"
        f" · documentation {_s(_g(out, 'documentation_charges'))}"
        f" · duty rate {_s(_g(out, 'customs_duty_percent'))}%"
        f" · duty figure {_s(_g(out, 'duty_charges'))}",
        f"Import/export: {_g(out, 'trade_direction_effective') or '-'}"
        f" ({_g(out, 'trade_direction_reason') or 'no reason given'})",
        f"Valid until: {_s(_g(out, 'expiry_date'))}"
        f" · delivery terms: {_g(out, 'delivery_terms') or '-'}"
        f" · payment terms: {_g(out, 'payment_terms') or '-'}",
    ]
    items = _g(out, "items") or []
    lines.append(f"LINES ({len(items)}):")
    for i, it in enumerate(items[:40], 1):
        lines.append(
            f"  {i}. {_g(it, 'name')} · code {_g(it, 'item_code') or '-'}"
            f" · qty {_s(_g(it, 'quantity'))} · cost {_s(_g(it, 'cost_rate'))}"
            f" · price {_s(_g(it, 'rate'))} · margin {_s(_g(it, 'margin'))}%"
        )
    elements = _g(_g(_g(out, "bid"), "landed"), "elements") or []
    if elements:
        lines.append("LANDED COST BUILD-UP:")
        for e in elements[:30]:
            lines.append(
                f"  - {_g(e, 'label')}: {_s(_g(e, 'amount_base'))} ({_g(e, 'basis') or ''})"
            )
    rows = _g(out, "cost_lines") or []
    if rows:
        lines.append("COST ROWS (can be edited or removed by label):")
        for r in rows[:30]:
            off = "" if _g(r, "is_active") is not False else " · switched off"
            lines.append(
                f"  - {_g(r, 'label')} · {_g(r, 'stage')} · {_s(_g(r, 'amount_base'))}{off}"
            )
    lines.extend(_offer(o) for o in (_g(out, "supplier_quotes") or [])[:5])
    for c in (_g(out, "comments") or [])[:10]:
        if _g(c, "is_open"):
            lines.append(f"OPEN COMMENT from {_g(c, 'author_name') or 'someone'}: {_g(c, 'body')}")
    if latest is not None:
        lines.append(
            f"LAST VERIFICATION CHECK: {_g(latest, 'verdict')} on {_s(_g(latest, 'created_at'))}:"
            f" {(_g(latest, 'summary') or '')[:600]}"
        )
        if _g(latest, "ai_summary"):
            lines.append(f"  AI read of it: {str(_g(latest, 'ai_summary'))[:600]}")
    else:
        lines.append("LAST VERIFICATION CHECK: none yet.")
    if notes:
        lines.append("NOTED IN THIS CHAT:")
        lines.extend(f"  - {n[:300]}" for n in notes[:20])
    return "\n".join(lines)


def prompt(out: Any, turns: list[tuple[str, str]], notes: list[str], latest: Any) -> str:
    today = datetime.now(UTC).date()
    talk = "\n".join(
        f"{'PERSON' if role == 'user' else 'AGENT'}: {text[:2000]}" for role, text in turns[-16:]
    )
    return (
        f"QUOTE FACTS\n{facts(out, latest, notes, today)}\n\n"
        f"CONVERSATION (the last line is the person's)\n{talk}\n\n"
        "Answer with the JSON object only."
    )


def check(payload: dict[str, Any]) -> bool:
    return isinstance(payload.get("reply"), str) and isinstance(payload.get("actions", []), list)


def _act(a: dict[str, Any], today: date) -> dict[str, Any] | None:
    """One action, well formed, or None. Nothing is guessed at."""
    kind = str(a.get("kind") or "").strip().lower()
    if kind not in KINDS:
        return None
    act: dict[str, Any] = {"kind": kind}
    if kind in _NUMERIC:
        v = _n(a.get("value"))
        too_high = (kind == "margin" and v is not None and v >= 100) or (
            kind == "duty_rate" and v is not None and v > 100
        )
        if v is None or v < 0 or too_high:
            return None
        act["value"] = round(v, 4)
    elif kind == "duty_amount":
        v = _n(a.get("value"))
        if v is not None and v < 0:
            return None
        act["value"] = None if v is None else round(v, 2)
    elif kind == "delivery_terms":
        s = str(a.get("value") or "").strip()[:200]
        if not s:
            return None
        act["value"] = s
    elif kind == "valid_until":
        try:
            d = date.fromisoformat(str(a.get("value") or "")[:10])
        except ValueError:
            return None
        if d <= today:
            return None
        act["value"] = d.isoformat()
    elif kind in ("add_cost", "edit_cost", "remove_cost"):
        label = str(a.get("label") or "").strip()[:80]
        if not label:
            return None
        act["label"] = label
        if kind != "remove_cost":
            amount = _n(a.get("amount"))
            if amount is None or amount < 0:
                return None
            act["amount"] = round(amount, 2)
        if kind == "add_cost":
            origin = str(a.get("stage") or "").lower() == "origin"
            act["stage"] = "origin" if origin else "destination"
    return act


def clean(payload: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """The reply, and only the actions that are well formed. The rest is dropped."""
    reply = str(payload.get("reply") or "").strip()[:1500]
    today = datetime.now(UTC).date()
    actions = [a for a in (payload.get("actions") or [])[:8] if isinstance(a, dict)]
    out = [act for act in (_act(a, today) for a in actions) if act is not None]
    if not reply:
        reply = "On it." if out else "I don't have an answer to that from this quote."
    return reply, out
