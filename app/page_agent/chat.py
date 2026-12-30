"""The page agent's reply: what is on the person's screen, and what they typed.

Every page has the same round icon. The page sends what the person can see (its
text, condensed, and what can be pressed or filled on it, each tagged with a
short id), the pages their own menu offers, and the conversation. A text model
(the free tiers first, Claude after) answers and may list actions; this module
keeps only the actions that are safe and well formed:

* it may only point at, press or fill something that was on the screen;
* it may only open a page the person's menu offers, or a link on the screen;
* it never presses anything that sends, approves, deletes or pays: such a press
  becomes a pointer at the button, for the person to press;
* on pages with pay or personal HR records nothing from the screen is sent.

The page does each action itself, the way a person would, so every check of
that page and of its endpoints still applies, including who may open what.
"""

from __future__ import annotations

import re
from typing import Any

#: Pages whose screen is never sent to a model: pay and personal HR records.
PRIVATE_PREFIXES = ("/payroll", "/zoho", "/hr/people", "/hr/me", "/hr/reviews", "/hr/my-reviews")

#: Words on a button the agent must never press itself.
NEVER_PRESS = re.compile(
    r"\b(send|submit|approve|reject|decline|delete|remove|discard|pay|payout|publish|"
    r"sign ?out|log ?out|archive|deactivate|disable|revoke|terminate|wipe|reset|"
    r"invoice|transfer|mark as leaving|cancel (the|this|quote|request|order))",
    re.IGNORECASE,
)

KINDS = {"point", "click", "fill", "open_page", "save", "undo"}


def is_private(path: str) -> bool:
    p = (path or "").split("?")[0].rstrip("/") or "/"
    return any(p == x or p.startswith(f"{x}/") for x in PRIVATE_PREFIXES)


SYSTEM = """You are the agent in Hamdaz's ERP (IT and AV supply, UAE): presales quotes, Proposals
tasks, projects, website enquiries, HR, attendance, reports. You sit on whatever page the person
has open. You see that page only through PAGE TEXT (what is on their screen, top to bottom) and
CONTROLS (what can be pressed or filled there, each with an id like g12).

Answer from what is on the page; never invent a figure, name or date. Describe the page in your
own words, a few short lines; never paste PAGE TEXT back. Before saying something isn't on this
page, look through PAGE TEXT and CONTROLS again: switches show as kind "switch" with (on) or
(off), boxes show what is in them. If it really isn't there, say so, and offer to open the page
where it would be (from PAGES only). Use the conversation
for words like "it", "that", "again". Keep replies short and plain: one to three sentences, or a
short list with "- " lines. No headings, no bold, no emojis. Never say an action is done: say
what you will do ("I'll open Quote requests.").

You can act on the page by listing actions. Use only ids from CONTROLS and paths from PAGES.
Pick a control by its whole label, not the first one that sounds close, and name that label in
your reply in quotes, so the person can check it is the right one.
When the person asks you to do something on the page ("show only mine", "open the draft tab",
"search for X"), do it: click or fill. Point only when they ask where something is, or for a
button you must not press. A search box filters as it is typed, so don't point at anything after
filling it. Never press anything that sends, submits, approves, rejects, deletes, removes or
pays: point at it and say that click is theirs. When asked to change values, fill the fields,
then save.

Answer with ONE JSON object and nothing else:
{"reply": "<what you say>", "actions": [<zero or more actions>]}

Actions:
{"kind":"point","id":"g12","say":"This filters to your own tasks."}   show where something is
{"kind":"click","id":"g12"}                     press a button, tab, link or switch
{"kind":"fill","id":"g7","value":"Al Lul"}      type into a field, or choose an option
{"kind":"open_page","path":"/quote-requests"}   open one of PAGES
{"kind":"save"}                                 press the page's own Save
{"kind":"undo"}                                 put back what the agent last typed"""


def prompt(
    *,
    path: str,
    title: str,
    page_text: str,
    controls: list[dict[str, Any]],
    pages: list[dict[str, str]],
    turns: list[tuple[str, str]],
    notes: list[str],
) -> str:
    private = is_private(path)
    lines = [f"PAGE: {title or path} ({path})"]
    if private:
        lines.append(
            "This page holds pay or personal HR records, so its contents are not shown to you. "
            "You can't read or change anything on it; you can only open other pages."
        )
    else:
        lines.append("PAGE TEXT (what is on the screen):")
        lines.append(page_text[:7000] or "(nothing readable)")
        lines.append("CONTROLS (id · kind · label):")
        lines.extend(f"  {c['id']} · {c['kind']} · {c['label']}" for c in controls[:160])
    lines.append("PAGES the person can open (path · name):")
    lines.extend(f"  {p['path']} · {p['label']}" for p in pages[:120])
    if notes:
        lines.append("NOTED EARLIER:")
        lines.extend(f"  - {n[:300]}" for n in notes[:20])
    talk = "\n".join(
        f"{'PERSON' if r == 'user' else 'AGENT'}: {t[:2000]}" for r, t in turns[-16:]
    )
    return (
        "\n".join(lines)
        + f"\n\nCONVERSATION (the last line is the person's)\n{talk}\n\n"
        "Answer with the JSON object only."
    )


def check(payload: dict[str, Any]) -> bool:
    return isinstance(payload.get("reply"), str) and isinstance(payload.get("actions", []), list)


def clean(
    payload: dict[str, Any],
    *,
    path: str,
    controls: list[dict[str, Any]],
    pages: list[dict[str, str]],
) -> tuple[str, list[dict[str, Any]]]:
    """The reply, and only the actions that are safe and point at real things."""
    reply = str(payload.get("reply") or "").strip()[:1500]
    private = is_private(path)
    by_id = {} if private else {str(c["id"]): c for c in controls}
    allowed = {p["path"] for p in pages} | {
        str(c.get("href")) for c in by_id.values() if c.get("kind") == "link" and c.get("href")
    }
    out: list[dict[str, Any]] = []
    for a in (payload.get("actions") or [])[:8]:
        if not isinstance(a, dict):
            continue
        kind = str(a.get("kind") or "").strip().lower()
        if kind not in KINDS:
            continue
        if kind in ("save", "undo"):
            if not private:
                out.append({"kind": kind})
            continue
        if kind == "open_page":
            p = str(a.get("path") or "").strip()
            if p.startswith("/") and not p.startswith("//") and p in allowed:
                out.append({"kind": kind, "path": p})
            continue
        c = by_id.get(str(a.get("id") or ""))
        if c is None:
            continue
        if kind == "click" and NEVER_PRESS.search(str(c.get("label") or "")):
            out.append({"kind": "point", "id": c["id"], "say": "This one is yours to press."})
            continue
        if kind == "fill":
            if c.get("kind") != "field":
                continue
            out.append({"kind": kind, "id": c["id"], "value": str(a.get("value") or "")[:500]})
            continue
        act: dict[str, Any] = {"kind": kind, "id": c["id"]}
        if kind == "point":
            act["say"] = str(a.get("say") or "")[:300]
        out.append(act)
    if not reply:
        reply = "On it." if out else "I can't tell that from this page."
    return reply, out
