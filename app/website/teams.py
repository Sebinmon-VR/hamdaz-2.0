"""A new website enquiry in Teams, to the people picked on the enquiries page.

Runs in the IT Support worker's background round (once a minute), because
that worker holds the Teams sign-in and the one-machine lease: only one
process anywhere sends. The mail to the same people goes from the web app
the moment the form is sent (``service.tell``); this is its Teams half.

* Only people picked on the page, and only while "Teams" is on there.
  Nobody picked, nothing sent: no switch on the IT Support page is needed.
* Each enquiry to each person once, ever (``itsupport_sent``): a redeploy
  never repeats one. Only enquiries from the last ``FRESH``: picking somebody
  does not send them the backlog.
* Not spam that was already marked so.
* "Send check-ins to" on the IT Support page (a trial) sends them all to that
  one chat instead, marked with whose each was.
"""

from __future__ import annotations

import html
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

import httpx
from sqlalchemy import select

from app.itsupport import activity
from app.itsupport.graph import GraphError, NotConnectedError
from app.models.website import WebsiteEnquiry, WebsiteEnquiryStatus
from app.website import service

if TYPE_CHECKING:
    from app.itsupport.worker import ITSupportWorker

logger = logging.getLogger("hamdaz.website")

#: An enquiry older than this is not news: picking somebody later does not
#: send them what came before.
FRESH: Final = timedelta(hours=2)
#: After a failed send to someone, wait this long before trying them again.
RETRY_SECONDS: Final = 600.0
KIND: Final = "website_enquiry"

_chats: dict[str, str] = {}
_failed: dict[str, float] = {}


def _esc(text: str | None) -> str:
    return html.escape(text or "")


def message(row: WebsiteEnquiry, link: str) -> str:
    """The Teams message: who, about what, what they said, how to answer."""
    who = f"<b>{_esc(row.name)}</b>" + (f", {_esc(row.company)}" if row.company else "")
    lines = [f"🌐 New website enquiry from {who}"]
    if row.topics:
        lines.append(f"Interested in: {_esc(', '.join(row.topics))}")
    said = " ".join((row.message or "").split())
    if len(said) > 600:
        said = f"{said[:597].rstrip()}…"
    lines.append(f"“{_esc(said)}”")
    contact = [c for c in (row.email, row.phone) if c]
    if contact:
        lines.append(" · ".join(_esc(c) for c in contact))
    lines.append(f'<a href="{_esc(link)}">Open it in the ERP</a>')
    return "<br>".join(lines)


async def _chat_id(w: ITSupportWorker, email: str) -> str:
    if email in _chats:
        return _chats[email]
    person = await w._graph.user(email)
    chat_id = await w._graph.chat_with(w.me_id or "", str(person["id"]))
    _chats[email] = chat_id
    return chat_id


async def send_new(w: ITSupportWorker) -> None:
    """Each new enquiry, once, to each person picked on the page."""
    if w._factory is None or not w.me_id:
        return
    s = w._settings
    now = datetime.now(UTC)
    async with w._factory() as session:
        config = await service.get_settings(session)
        if not config.by_teams or not config.recipient_ids:
            return
        rows = (await session.scalars(
            select(WebsiteEnquiry)
            .where(WebsiteEnquiry.created_at >= now - FRESH,
                   WebsiteEnquiry.status != WebsiteEnquiryStatus.SPAM.value,
                   WebsiteEnquiry.deleted_at.is_(None))
            .order_by(WebsiteEnquiry.created_at)
        )).unique().all()
        if not rows:
            return
        people = [(u.email.strip().lower(), u.display_name or u.email)
                  for u in await service.recipients(session, config)]
    base = s.frontend_url.rstrip("/")
    test_to = (s.it_support_due_test_to or "").strip().lower()
    for row in rows:
        body = message(row, f"{base}/website-enquiries/{row.id}")
        for email, name in people:
            await _send(w, row, email=email, name=name, body=body, test_to=test_to)


async def _send(w: ITSupportWorker, row: WebsiteEnquiry, *, email: str, name: str, body: str,
                test_to: str) -> bool:
    key = f"website-enquiry:{row.id}:{email}"
    if await w._sent.seen(key):
        return False
    target = test_to or email
    if time.monotonic() - _failed.get(target, -RETRY_SECONDS) < RETRY_SECONDS:
        return False
    if target != email:
        body = f"<i>(test: this is for {_esc(name)})</i><br>{body}"
    try:
        await w._graph.send(await _chat_id(w, target), body)
    except NotConnectedError:
        raise
    except (GraphError, httpx.HTTPError, KeyError) as exc:
        _failed[target] = time.monotonic()
        _chats.pop(target, None)
        logger.warning("website enquiry %s: Teams message to %s could not be sent: %s",
                       row.id, email, exc)
        return False
    _failed.pop(target, None)
    detail = {"key": key, "enquiry": str(row.id), "from": row.name,
              **({"sent_to": target} if target != email else {})}
    await w._sent.mark(key, email=email, kind=KIND, detail=detail)
    await activity.record(w._factory, email=email, kind=activity.SENT,
                          summary=f"{KIND}: new enquiry from {row.name}"[:200], detail=detail)
    logger.info("website enquiry %s: Teams message to %s%s", row.id, email,
                f" (sent to {target})" if target != email else "")
    return True
