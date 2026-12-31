"""Messages: written by hand, made from a holiday, or one of the ERP's alerts.

**Never twice.** A ``push_sends`` row is written and committed for each phone
*before* anything is sent. Whoever finds the row leaves that phone alone: a
second server, a restart, a deploy. Only when the push service says it took
nothing (``carry.NotYetError``) are the rows taken back and the send tried again. A
crash in between loses one notification, which is better than a second one.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Final

import httpx
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.hr import calendar_audience
from app.hr.staff import OFFICE_TZ
from app.models.hr_calendar import CalendarKind, HrCalendarEntry, Office
from app.models.notification import Notification, NotificationKind
from app.models.proposal_index import ProposalIndexItem
from app.models.push import (
    PushChannel,
    PushMessage,
    PushPhone,
    PushRule,
    PushSend,
    PushState,
    SendState,
)
from app.models.user import User
from app.notifications import service as notifications
from app.push import audience, carry, kinds
from app.push.audience import Audience, Reached

logger = logging.getLogger("hamdaz.push")

#: A message the server couldn't send for this long is not worth sending.
TOO_LATE: Final = timedelta(hours=10)
#: The same for an alert: a phone that buzzes about this morning helps nobody.
ALERT_LATE: Final = timedelta(minutes=30)
#: A task made this long ago is not news, whenever it was given to somebody.
TASK_LATE: Final = timedelta(days=2)
#: Holidays: not before this office time, and the reminder the afternoon before.
MORNING: Final = time(9, 0)
AFTERNOON: Final = time(16, 0)
#: When a send that was cut off (a restart) is taken up again.
CUT_OFF: Final = timedelta(minutes=3)
#: Expo knows by then whether Google took it.
RECEIPT_AFTER: Final = timedelta(minutes=15)
CALENDAR: Final = "/hr/calendar"


class PushError(ValueError):
    """Refused. Safe to show to whoever is writing."""


# ── writing ────────────────────────────────────────────────────────────


async def write(session: AsyncSession, *, by: User, title: str, body: str, link: str | None,
                to: Audience, send_at: datetime | None) -> PushMessage:
    title, body = " ".join(title.split()), body.strip()
    if not title or not body:
        raise PushError("Give it a title and a text.")
    if link and not (link.startswith("/") and not link.startswith("//")):
        raise PushError("What it opens has to be a page of the ERP.")
    today = datetime.now(OFFICE_TZ).date()
    if to.office == Office.SELECTED.value:
        known = {p.id for p in await audience.id_only_people(session)}
        to = Audience(
            office=to.office,
            team_ids=await calendar_audience.usable_team_ids(session, to.team_ids),
            user_ids=await calendar_audience.usable_user_ids(session, to.user_ids, today),
            person_ids=[i for i in dict.fromkeys(to.person_ids) if i in known])
        if not (to.team_ids or to.user_ids or to.person_ids):
            raise PushError("Pick at least one active team or one person.")
    else:
        to = Audience(office=to.office)
    now = datetime.now(UTC)
    if send_at is not None and send_at < now - timedelta(minutes=5):
        raise PushError("That time has passed. Pick a later one, or send it now.")
    row = PushMessage(title=title, body=body, link=link, office=to.office,
                      team_ids=[str(i) for i in to.team_ids],
                      user_ids=[str(i) for i in to.user_ids],
                      person_ids=[str(i) for i in to.person_ids],
                      send_at=send_at or now, state=PushState.SCHEDULED.value, created_by=by)
    session.add(row)
    await session.flush()
    return row


async def cancel(session: AsyncSession, message_id: uuid.UUID) -> bool:
    """Only one that hasn't begun, however close the two come."""
    done = await session.scalar(
        update(PushMessage).where(PushMessage.id == message_id,
                                  PushMessage.state == PushState.SCHEDULED.value)
        .values(state=PushState.CANCELLED.value, updated_at=datetime.now(UTC))
        .returning(PushMessage.id))
    return done is not None


# ── holidays ───────────────────────────────────────────────────────────


def _day(d: date) -> str:
    return f"{d:%a} {d.day} {d:%b}"


def holiday_words(entry: HrCalendarEntry, *, before: bool) -> tuple[str, str]:
    days = entry.day_count
    when = (_day(entry.starts_on) if days == 1
            else f"{_day(entry.starts_on)} to {_day(entry.ends_on)} ({days} days)")
    if entry.kind == CalendarKind.HOLIDAY.value:
        title = f"Holiday tomorrow: {entry.title}" if before else f"Holiday: {entry.title}"
        text = f"The office is closed on {when}." if days == 1 \
            else f"The office is closed from {when}."
    else:
        title = f"Tomorrow: {entry.title}" if before else entry.title
        text = f"{when}."
    if entry.details:
        text = f"{text} {' '.join(entry.details.split())}"
    return _cut(title, 80), _cut(text, 400)


def _cut(text: str, most: int) -> str:
    return text if len(text) <= most else text[: most - 1].rstrip() + "…"


def due_for(entry: HrCalendarEntry, now: datetime) -> list[tuple[str, bool]]:
    """Which of an entry's two notifications are due now: its name, and whether
    it is the reminder. New dates make a new name, so a holiday that moved is
    told again, as its pop-up is."""
    here = now.astimezone(OFFICE_TZ)
    today, clock = here.date(), here.time()
    eve = entry.starts_on - timedelta(days=1)
    dates = f"{entry.starts_on.isoformat()}:{entry.ends_on.isoformat()}"
    out = []
    if entry.push and entry.show_from <= today <= entry.ends_on and clock >= MORNING:
        out.append((f"holiday:{entry.id}:show:{dates}", False))
    # Shown on that same day already: a second one hours later says nothing new.
    if (entry.push_before and today == eve and clock >= AFTERNOON
            and not (entry.push and entry.show_from >= eve)):
        out.append((f"holiday:{entry.id}:before:{dates}", True))
    return out


async def _made_today(session: AsyncSession, source: str, today: date) -> bool:
    made = await session.scalar(select(PushMessage.send_at).where(PushMessage.source == source))
    return made is not None and made.astimezone(OFFICE_TZ).date() == today


async def make_holidays(session: AsyncSession, now: datetime) -> int:
    today = now.astimezone(OFFICE_TZ).date()
    entries = (await session.scalars(select(HrCalendarEntry).where(
        HrCalendarEntry.push.is_(True) | HrCalendarEntry.push_before.is_(True),
        HrCalendarEntry.ends_on >= today))).all()
    made = 0
    for entry in entries:
        for source, before in due_for(entry, now):
            # Put on the calendar only today: it was told of a few hours ago.
            if before and await _made_today(session, source.replace(":before:", ":show:"), today):
                continue
            title, body = holiday_words(entry, before=before)
            made += bool(await session.scalar(
                insert(PushMessage).values(
                    title=title, body=body, link=CALENDAR, office=entry.office,
                    team_ids=[str(link.team_id) for link in entry.team_links],
                    user_ids=[str(link.user_id) for link in entry.person_links],
                    send_at=now, state=PushState.SCHEDULED.value, source=source,
                    created_by_id=entry.updated_by_id or entry.created_by_id)
                .on_conflict_do_nothing(index_elements=["source"],
                                        index_where=PushMessage.source.is_not(None))
                .returning(PushMessage.id)))
    await session.commit()
    return made


# ── sending ────────────────────────────────────────────────────────────


@dataclass(slots=True)
class _Claim:
    send_id: uuid.UUID
    phone: PushPhone
    note: carry.Note


@dataclass(slots=True)
class Sender:
    http: httpx.AsyncClient
    settings: Settings
    #: For a trial: only these people's phones.
    only: set[str] = field(default_factory=set)

    @property
    def contact(self) -> str:
        return (self.settings.phone_web_origins or [self.settings.frontend_url])[0]

    async def _claim(self, session: AsyncSession, phone: PushPhone, *, title: str, body: str,
                     link: str | None, lane: str, **of: uuid.UUID) -> _Claim | None:
        which = "message_id" if "message_id" in of else "notification_id"
        send_id = await session.scalar(
            insert(PushSend).values(state=SendState.SENDING.value, phone_id=phone.id,
                                    user_id=phone.user_id, person_id=phone.person_id, **of)
            .on_conflict_do_nothing(
                index_elements=[which, "phone_id"],
                index_where=getattr(PushSend, which).is_not(None)
                & PushSend.phone_id.is_not(None))
            .returning(PushSend.id))
        if send_id is None:
            return None  # had it already, or another server is sending it
        return _Claim(send_id, phone, carry.Note(title=title, body=body, link=link,
                                                 send_id=str(send_id), lane=lane))

    async def _go(self, session: AsyncSession, claims: Sequence[_Claim]) -> None:
        """Send what was claimed. ``NotYetError`` comes out after the claims that
        didn't go were taken back; the ones that went stay."""
        await session.commit()  # the claims stand before anything leaves
        apps = [c for c in claims if c.phone.channel == PushChannel.EXPO.value]
        pages = [c for c in claims if c.phone.channel == PushChannel.WEB.value]
        waiting: carry.NotYetError | None = None
        for at in range(0, len(apps), carry.EXPO_BATCH):
            batch = apps[at:at + carry.EXPO_BATCH]
            try:
                results = await carry.by_expo(self.http, [(c.phone.address, c.note) for c in batch])
            except carry.NotYetError as exc:
                waiting = exc
                await self._back(session, batch)
                continue
            except Exception as exc:  # noqa: BLE001 - it may have gone: never again
                logger.warning("expo send cut off: %s", exc)
                results = [carry.Result(ok=False, error="Not sure it arrived.")] * len(batch)
            await self._note(session, batch, results)
        for claim in pages:
            try:
                result = await carry.by_web(self.http, claim.phone.address, claim.phone.keys,
                                            claim.note, contact=self.contact,
                                            session_secret=self.settings.session_secret)
            except carry.NotYetError as exc:
                waiting = exc
                await self._back(session, [claim])
                continue
            except Exception as exc:  # noqa: BLE001
                logger.warning("web push cut off: %s", exc)
                result = carry.Result(ok=False, error="Not sure it arrived.")
            await self._note(session, [claim], [result])
        if waiting is not None:
            raise waiting

    async def _back(self, session: AsyncSession, claims: Sequence[_Claim]) -> None:
        await session.execute(delete(PushSend).where(PushSend.id.in_([c.send_id for c in claims])))
        await session.commit()

    async def _note(self, session: AsyncSession, claims: Sequence[_Claim],
                    results: Sequence[carry.Result]) -> None:
        now = datetime.now(UTC)
        for claim, result in zip(claims, results, strict=True):
            await session.execute(update(PushSend).where(PushSend.id == claim.send_id).values(
                state=(SendState.SENT if result.ok else SendState.FAILED).value,
                ticket=result.ticket, error=result.error, updated_at=now))
            if result.gone:
                await session.execute(update(PushPhone).where(PushPhone.id == claim.phone.id)
                                      .values(gone_at=now, updated_at=now))
        await session.commit()

    def _may(self, person: Reached) -> bool:
        return not self.only or (person.email or "").lower() in self.only

    # ── a message ──────────────────────────────────────────────────────

    async def messages(self, session: AsyncSession, now: datetime) -> int:
        """Whatever is due. Returns how many messages went."""
        due = (await session.scalars(select(PushMessage.id).where(
            ((PushMessage.state == PushState.SCHEDULED.value) & (PushMessage.send_at <= now))
            | ((PushMessage.state == PushState.SENDING.value)
               & (PushMessage.updated_at < now - CUT_OFF)))
            .order_by(PushMessage.send_at).limit(20))).all()
        went = 0
        for message_id in due:
            taken = await session.scalar(
                update(PushMessage).where(
                    PushMessage.id == message_id,
                    (PushMessage.state == PushState.SCHEDULED.value)
                    | ((PushMessage.state == PushState.SENDING.value)
                       & (PushMessage.updated_at < now - CUT_OFF)))
                .values(state=PushState.SENDING.value, updated_at=now).returning(PushMessage.id))
            await session.commit()
            if taken is None:
                continue
            row = await session.get(PushMessage, message_id, populate_existing=True)
            if row is None:
                continue
            if row.send_at < now - TOO_LATE:
                row.state = PushState.MISSED.value
                await session.commit()
                continue
            try:
                await self._message(session, row, now)
            except carry.NotYetError as exc:
                row.state, row.trouble = PushState.SCHEDULED.value, f"{exc} It is tried again."
                await session.commit()
                return went  # whatever stopped this one stops the rest
            row.state, row.sent_at, row.trouble = PushState.SENT.value, datetime.now(UTC), None
            await session.commit()
            went += 1
        return went

    async def _message(self, session: AsyncSession, row: PushMessage, now: datetime) -> None:
        today = now.astimezone(OFFICE_TZ).date()
        to = [p for p in await audience.people(session, Audience.of(row), today) if self._may(p)]
        phones = await audience.phones(session)
        # On the bell too: the phone's Alerts page is that list, and it stays
        # there after the notification was swiped away.
        await notifications.notify(
            session, users=[p.user_id for p in to if p.user_id], kind=NotificationKind.GENERAL,
            title=row.title, body=row.body, link=row.link, source=kinds.MESSAGE_SOURCE,
            source_id=str(row.id))
        claims = []
        for person in to:
            theirs = phones.get(person.key, [])
            for phone in theirs:
                claim = await self._claim(session, phone, title=row.title, body=row.body,
                                          link=row.link, lane="messages", message_id=row.id)
                claims += [claim] if claim else []
            if not theirs and not await session.scalar(select(PushSend.id).where(
                    PushSend.message_id == row.id,
                    PushSend.user_id == person.user_id if person.user_id
                    else PushSend.person_id == person.person_id).limit(1)):
                session.add(PushSend(message_id=row.id, user_id=person.user_id,
                                     person_id=person.person_id, state=SendState.NO_PHONE.value))
        await session.flush()
        await self._go(session, claims)

    # ── the ERP's alerts ───────────────────────────────────────────────

    async def alerts(self, session: AsyncSession, now: datetime) -> int:
        """The bell's new rows whose sort is switched on, for whom it is."""
        rules = [r for r in (await session.scalars(
            select(PushRule).where(PushRule.is_on.is_(True)))).all() if r.key in kinds.BY_KEY]
        if not rules:
            return 0
        if any(r.key == kinds.NEW_TASK for r in rules):
            await self._new_tasks(session, next(r for r in rules if r.key == kinds.NEW_TASK), now)
        today = now.astimezone(OFFICE_TZ).date()
        phones = await audience.phones(session, alerts=True)
        claims = []
        for rule in rules:
            allowed = {p.user_id: p for p in
                       await audience.people(session, Audience.of(rule), today) if p.user_id}
            ids = [i for i, p in allowed.items() if self._may(p) and phones.get(i)]
            if not ids:
                continue
            rows = (await session.scalars(select(Notification).where(
                kinds.on_the_bell(kinds.BY_KEY[rule.key]), Notification.user_id.in_(ids),
                Notification.read_at.is_(None),
                Notification.created_at >= max(now - ALERT_LATE, rule.since or now))
                .order_by(Notification.created_at))).unique().all()
            for row in rows:
                for phone in phones[row.user_id]:
                    claim = await self._claim(
                        session, phone, title=_cut(row.title, 80),
                        body=_cut(" ".join((row.body or "Open Hamdaz to see it.").split()), 240),
                        link=row.link, lane="alerts", notification_id=row.id)
                    claims += [claim] if claim else []
        try:
            await self._go(session, claims)
        except carry.NotYetError as exc:
            logger.info("alerts to phones wait for the next round: %s", exc)
        return len(claims)

    async def _new_tasks(self, session: AsyncSession, rule: PushRule, now: datetime) -> None:
        """A task that came onto the Proposals list with a holder, or was given
        one: said once to each holder. From our own copy of the list, read only."""
        since = max(rule.since or now, now - TASK_LATE)
        rows = (await session.execute(
            select(ProposalIndexItem.item_id, ProposalIndexItem.title, ProposalIndexItem.end_user,
                   User)
            .join(User, func.lower(User.email) == func.lower(ProposalIndexItem.assigned_email))
            .where(ProposalIndexItem.sp_created_at >= since, ProposalIndexItem.deleted.is_(False),
                   ProposalIndexItem.is_open.is_(True)))).unique().all()
        if not rows:
            return
        told = set((await session.execute(select(Notification.source_id, Notification.user_id)
                    .where(Notification.source == f"push_{kinds.NEW_TASK}",
                           Notification.source_id.in_([r[0] for r in rows])))).tuples().all())
        for item_id, title, end_user, holder in rows:
            if (item_id, holder.id) not in told:
                await kinds.tell(
                    session, kinds.NEW_TASK, users=[holder], title=f"New task: {title}"[:300],
                    body=f"For {end_user}." if end_user else "It is on your list.",
                    link="/proposals/my-tasks", about=item_id)
        await session.commit()

    # ── did they arrive ────────────────────────────────────────────────

    async def receipts(self, session: AsyncSession, now: datetime) -> int:
        rows = (await session.scalars(select(PushSend).where(
            PushSend.state == SendState.SENT.value, PushSend.ticket.is_not(None),
            PushSend.created_at < now - RECEIPT_AFTER,
            PushSend.created_at > now - timedelta(hours=23)).limit(900))).all()
        if not rows:
            return 0
        found = await carry.expo_receipts(self.http, [r.ticket for r in rows if r.ticket])
        for row in rows:
            result = found.get(row.ticket or "")
            if result is None:
                continue
            row.state = (SendState.DELIVERED if result.ok else SendState.FAILED).value
            row.error = result.error
            if result.gone and row.phone_id:
                await session.execute(update(PushPhone).where(PushPhone.id == row.phone_id)
                                      .values(gone_at=now, updated_at=now))
        await session.commit()
        return len(found)

    async def test(self, session: AsyncSession, user: User) -> int:
        """Their own phones, at once. Kept nowhere: it is only to see that it comes."""
        mine = (await audience.phones(session)).get(user.id, [])
        note = carry.Note(title="Test from the ERP", body="Notifications reach this phone.",
                          link=None, send_id="", lane="messages")
        reached = 0
        for phone in mine:
            if phone.channel == PushChannel.EXPO.value:
                result = (await carry.by_expo(self.http, [(phone.address, note)]))[0]
            else:
                result = await carry.by_web(self.http, phone.address, phone.keys, note,
                                            contact=self.contact,
                                            session_secret=self.settings.session_secret)
            if result.gone:
                phone.gone_at = datetime.now(UTC)
            if not result.ok and not result.gone:
                raise PushError(result.error or "It wasn't taken.")
            reached += result.ok
        await session.flush()
        return reached
