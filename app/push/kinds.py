"""The ERP's own alerts that can also go to phones, each with its own switch.

Some are already raised for the bell (a status update that is due, a website
enquiry); those are only read. The others were mail alone (a quote to approve,
leave), so ``tell`` raises them, and only while their switch is on: with it off
nothing anywhere changes.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

from sqlalchemy import and_, func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notification import Notification, NotificationKind
from app.models.push import PushRule
from app.models.user import User
from app.notifications import service as notifications

logger = logging.getLogger("hamdaz.push")

NEW_TASK: Final = "new_task"
QUOTE_APPROVAL: Final = "quote_approval"
QUOTE_DECISION: Final = "quote_decision"
LEAVE_REQUEST: Final = "leave_request"
LEAVE_DECISION: Final = "leave_decision"

#: What ``app.push.messages`` puts on the bell itself. Never sent a second time.
MESSAGE_SOURCE: Final = "phone_message"


@dataclass(frozen=True, slots=True)
class Kind:
    key: str
    group: str
    label: str
    #: Who gets it, in words: the switch narrows it, never widens it.
    who: str
    #: The bell's kinds that are this one; and only from this source, if given.
    bell: tuple[str, ...]
    source: str | None = None


KINDS: Final[tuple[Kind, ...]] = (
    Kind(NEW_TASK, "Tasks", "New task", "Whoever the task is given to", (NEW_TASK,)),
    Kind("status_update", "Tasks", "Status update needed", "The task's holder",
         (NotificationKind.STATUS_REMINDER.value, NotificationKind.TASK_OVERDUE.value)),
    Kind("late_reason", "Tasks", "Reason given for a late task", "The team's managers",
         (NotificationKind.TASK_REASON.value,)),
    Kind("project_task", "Tasks", "Project task", "Whoever it is given to",
         (NotificationKind.TASK_ASSIGNED.value,), "projects"),
    Kind(QUOTE_APPROVAL, "Quotes", "Quote to approve", "The approvers", (QUOTE_APPROVAL,)),
    Kind(QUOTE_DECISION, "Quotes", "Quote approved or sent back", "Whoever made the quote",
         (QUOTE_DECISION,)),
    Kind(LEAVE_REQUEST, "Leave", "Leave to decide", "HR", (LEAVE_REQUEST,)),
    Kind(LEAVE_DECISION, "Leave", "Leave approved or refused", "Whoever asked for it",
         (LEAVE_DECISION,)),
    Kind("website_enquiry", "Other", "Website enquiry", "Those told on the enquiry page",
         (NotificationKind.WEBSITE_ENQUIRY.value,)),
    Kind("payroll", "Other", "Payroll", "Those the pay run waits for",
         (NotificationKind.GENERAL.value,), "payroll"),
)
BY_KEY: Final = {k.key: k for k in KINDS}


def on_the_bell(kind: Kind):
    """The bell's rows that are this sort of alert."""
    clause = Notification.kind.in_(kind.bell)
    if kind.source is not None:
        return and_(clause, Notification.source == kind.source)
    return and_(clause, or_(Notification.source.is_(None),
                            func.lower(Notification.source) != MESSAGE_SOURCE))


async def is_on(session: AsyncSession, key: str) -> bool:
    rule = await session.get(PushRule, key)
    return bool(rule and rule.is_on)


async def tell(session: AsyncSession, key: str, *, users: Iterable[User | None], title: str,
               body: str | None, link: str, about: str,
               without: uuid.UUID | None = None) -> None:
    """Raise one of the alerts that had no place on the bell before. Nothing
    happens while its switch is off. ``about`` names the event: the same one
    twice is one alert. ``without``: whoever did it needn't be told."""
    try:
        async with session.begin_nested():  # a fault here undoes this alone
            if not await is_on(session, key):
                return
            ids = {u.id for u in users if u is not None and u.id != without}
            if ids:
                await notifications.notify(
                    session, users=sorted(ids), kind=key, title=title, body=body, link=link,
                    source=f"push_{key}", source_id=about[:120])
    except Exception:  # noqa: BLE001 - the quote or the leave stands either way
        logger.exception("alert %s for %s was not raised", key, about)
