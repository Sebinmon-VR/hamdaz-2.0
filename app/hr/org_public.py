"""The website's side of the organisation chart. No authentication.

Mounted at the root like the careers router (``app.hr.public``), for the same
reasons: nothing here may assume a session, so nothing here can read one. It
serves only the latest publication — never HR's draft — and the photos that
publication names, under keys that say nothing about whose they are.

* ``GET /careers/people`` — the chart as JSON. ``no-store``: it changes when HR
  publishes, and the website should see that straight away.
* ``GET /careers/people/photos/{key}.webp`` — one cut-out. A key is minted for
  each photo at publish time and never reused for a different image, so these
  can be cached for a year.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi import status as http_status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.db import get_session
from app.core.public import harden
from app.hr import org

router = APIRouter(tags=["careers (public)"])

Session = Annotated[AsyncSession, Depends(get_session)]
Config = Annotated[Settings, Depends(get_settings)]

#: What ``secrets.token_urlsafe(18)`` makes. Anything else is not a key, and is not looked up.
KEY: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{16,40}$")


@router.get("/careers/people", summary="Our People: the published organisation chart")
async def people(
    request: Request, response: Response, session: Session, settings: Config
) -> dict[str, Any]:
    harden(response)
    return org.public_view(
        await org.latest(session), base=settings.form_api_base(str(request.base_url))
    )


@router.get(
    "/careers/people/photos/{key}.webp",
    summary="One published cut-out",
    response_class=Response,
)
async def photo(key: str, session: Session) -> Response:
    image = await org.published_photo(session, key) if KEY.match(key) else None
    if not image:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "Not found")
    return Response(
        image,
        media_type="image/webp",
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "Access-Control-Allow-Origin": "*",
            "Cross-Origin-Resource-Policy": "cross-origin",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )
