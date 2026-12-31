"""Mailing a holiday or notice to the people it is for, once each.

HR switches "Send by email" on for an entry. From its "show from" day (and not
before ``HR_CALENDAR_MAIL_FROM_TIME``, office time) everybody it is for is sent
one mail, one message per person so nobody sees the list. Who that is comes from
``app.hr.calendar_audience``: active teams and people who still work here.

**Never twice.** A row in ``hr_calendar_mailed`` is written and committed
*before* each mail goes. A second instance, a restart or a deploy finds the row
and skips the person. If Graph refuses the send the row is taken back, so the
person is tried again on the next sweep. The cost of that order is that a crash
between the row and the send loses one mail; a duplicate is the worse failure.

Off unless ``HR_CALENDAR_MAIL_ENABLED`` is set. For a trial,
``HR_CALENDAR_MAIL_ONLY_TO`` limits it to the addresses listed.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.mail import GraphMailer
from app.hr import calendar_audience as audience
from app.hr.staff import OFFICE_TZ
from app.models.hr_calendar import CalendarKind, HrCalendarEntry, HrCalendarMailed

logger = logging.getLogger("hamdaz.hr.calendar_mail")

#: A sweep every ten minutes; saving an entry wakes it straight away.
POLL_SECONDS = 600


@dataclass(frozen=True, slots=True)
class _Entry:
    """What the mail needs, read once so nothing reloads between commits."""

    id: uuid.UUID
    kind: str
    title: str
    starts_on: date
    ends_on: date
    details: str | None
    for_label: str


def _day(d: date) -> str:
    return f"{d:%a} {d.day} {d:%b %Y}"


def _when(entry: _Entry) -> str:
    if entry.starts_on == entry.ends_on:
        return _day(entry.starts_on)
    days = (entry.ends_on - entry.starts_on).days + 1
    return f"{_day(entry.starts_on)} – {_day(entry.ends_on)} ({days} days)"


def subject(entry: _Entry) -> str:
    noun = "Holiday" if entry.kind == CalendarKind.HOLIDAY.value else "Notice"
    return f"{noun}: {entry.title} · {_when(entry)}"


def body(entry: _Entry, *, name: str, link: str) -> str:
    holiday = entry.kind == CalendarKind.HOLIDAY.value
    lead = "The office is closed:" if holiday else "A notice from HR:"
    details = (
        f'<p style="margin:12px 0 0;white-space:pre-wrap">{html.escape(entry.details)}</p>'
        if entry.details
        else ""
    )
    first = html.escape(name.split()[0]) if name.strip() else "Hello"
    return f"""\
<div style="font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#1f2328;line-height:1.5">
  <p style="margin:0 0 12px">Hi {first},</p>
  <p style="margin:0">{lead}</p>
  <table style="border-collapse:collapse;margin:8px 0 0;font-size:14px">
    <tr><td style="padding:4px 16px 4px 0;color:#656d76">What</td>
        <td style="padding:4px 0;font-weight:600">{html.escape(entry.title)}</td></tr>
    <tr><td style="padding:4px 16px 4px 0;color:#656d76">When</td>
        <td style="padding:4px 0">{html.escape(_when(entry))}</td></tr>
    <tr><td style="padding:4px 16px 4px 0;color:#656d76">For</td>
        <td style="padding:4px 0">{html.escape(entry.for_label)}</td></tr>
  </table>
  {details}
  <p style="margin:16px 0 0">
    <a href="{html.escape(link)}" style="color:#0969da">Holiday calendar</a>
  </p>
  <p style="margin:16px 0 0;color:#656d76;font-size:12px">HR · Hamdaz</p>
</div>"""


def _from_time(value: str) -> time:
    try:
        hours, minutes = value.split(":")
        return time(int(hours), int(minutes))
    except ValueError:
        return time(9, 0)


class CalendarMailWorker:
    def __init__(
        self,
        *,
        factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        mailer: GraphMailer,
    ) -> None:
        self._factory = factory
        self._settings = settings
        self._mailer = mailer
        self._task: asyncio.Task | None = None
        self._stopping = asyncio.Event()
        self._wake = asyncio.Event()

    @property
    def enabled(self) -> bool:
        return self._settings.hr_calendar_mail_enabled

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())
            logger.info("calendar mail worker started (enabled=%s)", self.enabled)

    def kick(self) -> None:
        """An entry was saved: look now rather than at the next sweep."""
        self._wake.set()

    async def stop(self) -> None:
        self._stopping.set()
        self._wake.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    async def _sleep(self, seconds: float) -> bool:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wake.wait(), timeout=seconds)
        self._wake.clear()
        return not self._stopping.is_set()

    async def _loop(self) -> None:
        if not await self._sleep(60):
            return
        while not self._stopping.is_set():
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001 - a loop must not die
                logger.exception("calendar mail sweep failed")
            if not await self._sleep(POLL_SECONDS):
                return

    async def run_once(self) -> int:
        """Mail whoever is due. Returns how many mails went."""
        if not self.enabled:
            return 0
        now = datetime.now(OFFICE_TZ)
        if now.time() < _from_time(self._settings.hr_calendar_mail_from_time):
            return 0
        today = now.date()
        sender = self._settings.hr_calendar_mail_from or self._settings.it_support_email
        only = self._settings.hr_calendar_mail_only_list
        link = f"{self._settings.followup_link_url.rstrip('/')}/hr/calendar"
        sent = 0
        async with self._factory() as session:
            entries = (
                await session.scalars(
                    select(HrCalendarEntry).where(
                        HrCalendarEntry.email.is_(True),
                        HrCalendarEntry.show_from <= today,
                        HrCalendarEntry.ends_on >= today,
                    )
                )
            ).all()
            for row in entries:
                entry = _Entry(
                    id=row.id,
                    kind=row.kind,
                    title=row.title,
                    starts_on=row.starts_on,
                    ends_on=row.ends_on,
                    details=row.details,
                    for_label=audience.audience_label(row),
                )
                people = await audience.entry_recipients(session, row, today)
                done = set(
                    (
                        await session.scalars(
                            select(HrCalendarMailed.user_id).where(
                                HrCalendarMailed.entry_id == entry.id
                            )
                        )
                    ).all()
                )
                for person in people:
                    if person.id in done or not person.email:
                        continue
                    if only and person.email.lower() not in only:
                        continue
                    claimed = await session.scalar(
                        insert(HrCalendarMailed)
                        .values(entry_id=entry.id, user_id=person.id, email=person.email)
                        .on_conflict_do_nothing(index_elements=["entry_id", "user_id"])
                        .returning(HrCalendarMailed.user_id)
                    )
                    await session.commit()
                    if claimed is None:
                        continue  # another instance has it
                    try:
                        await self._mailer.send(
                            sender=sender,
                            recipients=[person.email],
                            subject=subject(entry),
                            html=body(entry, name=person.display_name, link=link),
                        )
                    except Exception as exc:  # noqa: BLE001 - MailError or a network error: retry later
                        await session.execute(
                            delete(HrCalendarMailed).where(
                                HrCalendarMailed.entry_id == entry.id,
                                HrCalendarMailed.user_id == person.id,
                            )
                        )
                        await session.commit()
                        # Whatever stopped this one (a bad sender, Graph down)
                        # stops the rest; the next sweep tries again.
                        logger.warning(
                            "calendar mail to %s for %r failed, will retry: %s",
                            person.email,
                            entry.title,
                            exc,
                        )
                        return sent
                    sent += 1
                    logger.info("calendar mail: %r to %s", entry.title, person.email)
        return sent
