"""The Christmas decoration on the Teams alert cards, and its switch.

Every card the mail watch posts or edits passes through :func:`dress`: a
garland and light snow along the top, a Santa hat on the person's picture, a
snowy foot under the buttons. Nothing a card says changes. It starts and stops by
itself, on the days set on the Greetings page, or at once with the page's switch;
and whatever goes wrong here, the card goes out as it was.

The two wide pictures are the frontend's (``public/teams/xmas-*.png``): Teams
refuses a message over 28 KB, so they can't travel inside the card.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import functools
import io
import json
import logging
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_session_factory
from app.models.itsupport import ITSupportActivity

logger = logging.getLogger("hamdaz.greetings")

#: The switch is one ``itsupport_activity`` row of this kind.
KIND: Final = "decoration"
#: Until somebody changes it on the page: Christmas Day only.
DEFAULT: Final = {"on": True, "starts": "2026-12-25", "until": "2026-12-25"}

UAE: Final = ZoneInfo("Asia/Dubai")
#: Teams' limit is 28 KB with every quote escaped; a dressed card stays under this.
FITS: Final = 25_500
#: Put on the pictures' addresses: Teams keeps what it fetched.
VERSION: Final = "1"
HAT: Final = Path(__file__).parent / "assets" / "santa-hat.png"


async def _row(session: AsyncSession) -> ITSupportActivity | None:
    return await session.scalar(
        select(ITSupportActivity).where(ITSupportActivity.kind == KIND)
        .order_by(ITSupportActivity.at.desc()).limit(1)
    )


def _state(detail: dict[str, Any]) -> dict[str, Any]:
    starts, until = (date.fromisoformat(detail[k]) for k in ("starts", "until"))
    return {"on": bool(detail["on"]), "starts": starts, "until": until,
            "active": bool(detail["on"]) and starts <= datetime.now(UAE).date() <= until}


async def read(session: AsyncSession) -> dict[str, Any]:
    """The switch, the first and last day, and whether cards are dressed right now."""
    row = await _row(session)
    return _state(row.detail if row is not None else DEFAULT)


async def change(session: AsyncSession, *, by: str, on: bool, starts: date, until: date
                 ) -> dict[str, Any]:
    detail = {"on": on, "starts": starts.isoformat(), "until": until.isoformat()}
    shown = f"on {detail['starts']} to {detail['until']}" if on else "off"
    summary = f"Christmas decoration on alert cards {shown}"
    row = await _row(session)
    if row is None:
        session.add(ITSupportActivity(email=by, kind=KIND, summary=summary, detail=detail))
    else:
        row.email, row.at, row.summary, row.detail = by, datetime.now(UTC), summary, detail
    return _state(detail)


async def dress(card: dict[str, Any]) -> dict[str, Any]:
    """The card decorated when the switch says so, else as it came."""
    try:
        images = get_settings().teams_card_images_url.rstrip("/")
        if not images:
            return card
        async with get_session_factory()() as session:
            if not (await read(session))["active"]:
                return card
        return await asyncio.to_thread(decorate, card, images)
    except Exception:  # noqa: BLE001 - a decoration must never cost an alert
        logger.exception("the card goes out without its decoration")
        return card


def decorate(card: dict[str, Any], images: str) -> dict[str, Any]:
    for hats in (True, False):
        out = _dressed(copy.deepcopy(card), images, hats=hats)
        if len(json.dumps(out)) <= FITS:
            return out
    return card


def _behind(images: str, name: str, side: str) -> dict[str, Any]:
    return {"url": f"{images}/{name}.png?v={VERSION}", "fillMode": "repeatHorizontally",
            "verticalAlignment": side}


def _dressed(card: dict[str, Any], images: str, *, hats: bool) -> dict[str, Any]:
    body: list[dict[str, Any]] = card["body"]
    at = next(i for i, b in enumerate(body) if b.get("id") != "testing")
    main = next(b for b in body if b.get("type") == "Container" and b.get("id") != "testing"
                and not b.get("bleed"))
    # A won order keeps its own banner on top; the garland is for the rest.
    if body[at] is main and main["items"][0].get("type") == "ColumnSet":
        head = main["items"].pop(0)
        main["spacing"] = "None"
        body.insert(at, {
            "type": "Container", "bleed": True, "spacing": "None",
            "backgroundImage": _behind(images, "xmas-garland", "top"),
            "items": [{"type": "Container", "minHeight": "20px", "items": []},
                      {**head, "spacing": "None"}],
        })
    if hats:
        _hats(body)
    actions = card.pop("actions", None)
    body.append({
        "type": "Container", "bleed": True, "spacing": "Small",
        "backgroundImage": _behind(images, "xmas-foot", "bottom"),
        "items": [*([{"type": "ActionSet", "actions": actions}] if actions else []),
                  {"type": "Container", "minHeight": "20px", "items": []}],
    })
    return card


def _hats(node: Any) -> None:
    if isinstance(node, dict):
        if node.get("type") == "Image" and node.get("style") == "Person" \
                and str(node.get("url", "")).startswith("data:image/"):
            node.pop("style")
            node.update(url=_in_a_hat(node["url"]), width="42px", height="42px")
        for value in node.values():
            _hats(value)
    elif isinstance(node, list):
        for value in node:
            _hats(value)


@functools.lru_cache(maxsize=64)
def _in_a_hat(picture: str) -> str:
    """The round picture with a Santa hat drawn on top, small enough to
    travel inside the card."""
    face = Image.open(io.BytesIO(base64.b64decode(picture.split(",", 1)[1])))
    face = face.convert("RGB").resize((64, 64), Image.Resampling.LANCZOS)
    circle = Image.new("L", (256, 256), 0)
    ImageDraw.Draw(circle).ellipse((0, 0, 255, 255), fill=255)
    out = Image.new("RGBA", (84, 84), (0, 0, 0, 0))
    out.paste(face, (4, 18), circle.resize((64, 64), Image.Resampling.LANCZOS))
    with Image.open(HAT) as hat:
        out.alpha_composite(hat.convert("RGBA"))
    kept = io.BytesIO()
    out.quantize(96, method=Image.Quantize.FASTOCTREE).save(kept, "PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(kept.getvalue()).decode()
