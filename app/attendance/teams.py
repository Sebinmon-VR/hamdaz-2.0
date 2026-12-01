"""Attendance in Teams, sent by IT Support.

Runs in the IT Support worker's background round (once a minute), because
that worker holds the Teams sign-in and the one-machine lease: only one
process anywhere sends. Two feature switches, both shipping off:

``attendance_links`` (to the person on the schedule)

* the check-in link at the start time (or the minutes before it the schedule
  says), until two hours after; not if they've checked in, are on leave for
  the day, it's a holiday at the workplace's office, or the day is excused;
* a nudge once the grace minutes have passed and they still haven't;
* the check-out link at the end time, to someone who checked in and hasn't
  checked out, until two hours after.

``attendance_alerts`` (to the team's managers: the team_manager role)

* when a start time's grace has passed: who isn't in, who was late, who
  checked in from outside the workplace (nothing to say, nothing sent);
* an hour after the team's last shift ends: the day in numbers, and names
  for anyone absent, late, outside or without a check-out.

Each message is sent once, ever (``itsupport_sent``: a redeploy never repeats
one). Never to the CEO, as for every unasked message. "Send check-ins to" on
the IT Support page (a trial) sends them all to that one chat instead, marked
with whose each was.
"""

from __future__ import annotations

import html
import logging
import time
from typing import TYPE_CHECKING, Final

import httpx

from app.attendance import links, rules, service, whatsapp
from app.attendance.page import PAGE_PATH
from app.attendance.people import whatsapp_number
from app.followups import service as fu
from app.itsupport import activity, features, talk
from app.itsupport.graph import GraphError, NotConnectedError

if TYPE_CHECKING:
    from app.itsupport.worker import ITSupportWorker

logger = logging.getLogger("hamdaz.attendance")

LINKS: Final = "attendance_links"
ALERTS: Final = "attendance_alerts"
#: The person's links on WhatsApp instead of Teams, for anyone with a number.
WHATSAPP: Final = "attendance_whatsapp"
#: A person Teams couldn't be reached for is tried again after this long.
RETRY_SECONDS: Final = 600.0
#: The most names one line of a manager's message lists.
NAMES_SHOWN: Final = 12

_chats: dict[str, str] = {}
_wa_http: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    """One client for the WhatsApp calls, kept between rounds."""
    global _wa_http
    if _wa_http is None or _wa_http.is_closed:
        _wa_http = httpx.AsyncClient(timeout=30.0)
    return _wa_http
_failed: dict[str, float] = {}
_warned: set[str] = set()


def link(settings) -> str | None:
    base = (settings.public_base_url or "").rstrip("/")
    return f"{base}{settings.api_prefix}{PAGE_PATH}" if base else None


def board_link(settings) -> str:
    base = (getattr(settings, "it_support_link_url", "") or settings.frontend_url).rstrip("/")
    return f"{base}/attendance"


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


def message(item: service.LinkDue, url: str, first: str) -> str:
    place = f"<b>{_esc(item.site_name)}</b>"
    start = rules.clock(item.start_at, item.office)
    if item.kind == "in":
        return (f"Good morning {_esc(first)} 👋<br>Your day at {place} starts at {start}. "
                f'Please mark your attendance: <a href="{url}">Check in</a><br>'
                "<i>It asks for your location when you tap.</i>")
    if item.kind == "nudge":
        return (f"Hi {_esc(first)}, you haven't checked in at {place} yet (it started at "
                f'{start}). <a href="{url}">Check in</a> as soon as you\'re there, or tell '
                "your manager if you can't make it today.")
    end = rules.clock(item.end_at, item.office)
    return (f"Hi {_esc(first)}, your day at {place} ends at {end}. "
            f'Check out here when you leave: <a href="{url}">Check out</a>')


def _names(rows: list[service.DayRow], extra=None) -> str:
    shown = []
    for r in rows[:NAMES_SHOWN]:
        tail = f" ({extra(r)})" if extra else ""
        shown.append(f"{_esc(r.who.name)}{tail}")
    more = len(rows) - NAMES_SHOWN
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def _late(r: service.DayRow) -> str:
    return f"{r.check_in.minutes_from_due} min" if r.check_in else ""


def _outside(r: service.DayRow) -> str:
    m = r.check_in
    if m is None or m.distance_m is None:
        return ""
    return f"{rules.nice_distance(m.distance_m)} from {_esc(r.site_name)}"


def digest_message(d: service.Digest, board: str) -> str:
    start = rules.clock(d.start_at, d.office)
    lines = [f"<b>{_esc(d.team.name)}</b>, the {start} start:"]
    if d.not_in:
        lines.append(f"🔴 Not in yet: {_names(d.not_in, lambda r: _esc(r.site_name))}")
    if d.late:
        lines.append(f"🟡 Late: {_names(d.late, _late)}")
    if d.outside:
        lines.append(f"📍 Checked in from outside: {_names(d.outside, _outside)}")
    lines.append(f'<a href="{board}">Today\'s board</a>')
    return "<br>".join(lines)


def summary_message(s: service.Summary, board: str) -> str:
    st = rules.Status
    rows = s.rows
    count = {k: sum(1 for r in rows if r.status == k) for k in
             (st.ON_TIME, st.LATE, st.ABSENT, st.NOT_IN, st.LEAVE, st.HOLIDAY, st.EXCUSED)}
    away = count[st.LEAVE] + count[st.HOLIDAY] + count[st.EXCUSED]
    absent = [r for r in rows if r.status in (st.ABSENT, st.NOT_IN)]
    late = [r for r in rows if r.status == st.LATE]
    outside = [r for r in rows if r.check_in and r.check_in.inside is False]
    no_out = [r for r in rows if r.out_status == "no_check_out"]
    early = [r for r in rows if r.out_status == "left_early"]
    lines = [f"<b>{_esc(s.team.name)}</b>, {s.day:%a %d %b}: {len(rows)} scheduled · "
             f"{count[st.ON_TIME]} on time · {count[st.LATE]} late · {len(absent)} absent"
             + (f" · {away} on leave, holiday or excused" if away else "")]
    if absent:
        lines.append(f"🔴 Absent: {_names(absent)}")
    if late:
        lines.append(f"🟡 Late: {_names(late, _late)}")
    if outside:
        lines.append(f"📍 Checked in from outside: {_names(outside, _outside)}")
    if early:
        lines.append(f"↩️ Left early: {_names(early)}")
    if no_out:
        lines.append(f"⏱️ No check-out: {_names(no_out)}")
    lines.append(f'<a href="{board}">Report</a>')
    return "<br>".join(lines)


async def _chat_id(w: ITSupportWorker, email: str) -> str:
    if email in _chats:
        return _chats[email]
    person = await w._graph.user(email)
    chat_id = await w._graph.chat_with(w.me_id or "", str(person["id"]))
    _chats[email] = chat_id
    return chat_id


async def _send(w: ITSupportWorker, *, key: str, email: str, name: str, body: str,
                kind: str, summary: str, detail: dict) -> bool:
    """One message, once, to the person (or the trial chat), logged."""
    if await w._sent.seen(key):
        return False
    test_to = (w._settings.it_support_due_test_to or "").strip().lower()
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
        logger.warning("attendance: %s for %s could not be sent: %s", kind, email, exc)
        return False
    _failed.pop(target, None)
    detail = {"key": key, **detail, **({"sent_to": target} if target != email else {})}
    await w._sent.mark(key, email=email, kind=kind, detail=detail)
    await activity.record(w._factory, email=email, kind=activity.SENT,
                          summary=f"{kind}: {summary}", detail=detail)
    logger.info("attendance: %s to %s%s", kind, email,
                f" (sent to {target})" if target != email else "")
    return True


async def send_links(w: ITSupportWorker) -> None:
    """The person's own: check-in link, nudge, check-out link — on WhatsApp
    for anyone with a number (``attendance_whatsapp``), in Teams for the rest
    (``attendance_links``). One message per link either way: both share the
    key it is sent once under."""
    teams_on = features.on(w._settings, LINKS) and bool(w.me_id)
    channel = whatsapp.channel_from(w._settings) if features.on(w._settings, WHATSAPP) else None
    if w._factory is None or not (teams_on or channel):
        return
    url = link(w._settings)
    if url is None or not w._settings.public_base_url:
        if "base" not in _warned:
            _warned.add("base")
            logger.warning("attendance: PUBLIC_BASE_URL is not set, so no check-in link "
                           "can be sent")
        return
    now = service.utcnow()
    async with w._factory() as session:
        due = await service.links_due(session, now)
        if not due:
            return
        ceo = await fu.ceo_emails(session)
        numbers = await _numbers(session, due) if channel else {}
    words = {"in": "check-in link", "nudge": "not checked in yet", "out": "check-out link"}
    for item in due:
        if item.email and item.email in ceo:
            continue
        person = numbers.get(item.user_id or item.person_id)  # type: ignore[arg-type]
        if channel is not None and person is not None:
            await _send_whatsapp(w, channel, item, person, words[item.kind])
            continue
        if not teams_on or not item.email:
            continue  # no account and no WhatsApp: nobody to send it to
        first = talk.first_name(w._settings, item.email, item.name)
        await _send(
            w, key=f"attendance-{item.kind}:{item.schedule_id}:{item.work_date.isoformat()}",
            email=item.email, name=item.name, body=message(item, url, first),
            kind="attendance_link", summary=f"{words[item.kind]} for {item.site_name}",
            detail={"schedule_id": str(item.schedule_id), "site": item.site_name,
                    "day": item.work_date.isoformat(), "what": item.kind},
        )


async def _numbers(session, due: list[service.LinkDue]) -> dict:
    """Everyone due a link who has a WhatsApp number, by their user or person id."""
    from sqlalchemy import or_, select

    from app.models.attendance import AttendancePerson

    users = {d.user_id for d in due if d.user_id}
    people = {d.person_id for d in due if d.person_id}
    rows = (await session.scalars(
        select(AttendancePerson).where(
            AttendancePerson.is_active.is_(True), AttendancePerson.whatsapp.is_not(None),
            or_(AttendancePerson.user_id.in_(users), AttendancePerson.id.in_(people)))
    )).unique().all()
    return {(p.user_id or p.id): p for p in rows}


async def _send_whatsapp(w: ITSupportWorker, channel: whatsapp.Channel, item: service.LinkDue,
                         person, what: str) -> bool:
    """One link on WhatsApp, once, with the person's own link in it."""
    settings = w._settings
    key = f"attendance-{item.kind}:{item.schedule_id}:{item.work_date.isoformat()}"
    if await w._sent.seen(key):
        return False
    try:
        test_to = whatsapp_number(settings.whatsapp_test_to)
    except ValueError:
        test_to = None
    target = test_to or person.whatsapp
    if time.monotonic() - _failed.get(target, -RETRY_SECONDS) < RETRY_SECONDS:
        return False
    first = (item.name or "").split(" ")[0] or "there"
    if test_to:
        first = f"{first} (test, for {item.name})"
    url = links.url_for(person, settings)
    if item.kind == "in":
        template = settings.whatsapp_template_checkin
        values = [first, item.site_name, rules.clock(item.start_at, item.office), url]
    elif item.kind == "out":
        template = settings.whatsapp_template_checkout
        values = [first, item.site_name, rules.clock(item.end_at, item.office), url]
    else:
        template = settings.whatsapp_template_reminder
        values = [first, item.site_name, url]
    try:
        message_id = await whatsapp.send_template(_http(), channel, to=target, template=template,
                                                  values=values)
    except whatsapp.WhatsAppError as exc:
        _failed[target] = time.monotonic()
        logger.warning("attendance: WhatsApp %s for %s could not be sent: %s", item.kind,
                       item.name, exc)
        return False
    _failed.pop(target, None)
    who = item.email or f"whatsapp:{person.whatsapp}"
    detail = {"key": key, "schedule_id": str(item.schedule_id), "site": item.site_name,
              "day": item.work_date.isoformat(), "what": item.kind, "channel": "whatsapp",
              "message_id": message_id, **({"sent_to": target} if test_to else {})}
    await w._sent.mark(key, email=who, kind="attendance_whatsapp", detail=detail)
    await activity.record(w._factory, email=who, kind=activity.SENT,
                          summary=f"attendance_whatsapp: {what} for {item.site_name}",
                          detail=detail)
    logger.info("attendance: WhatsApp %s to %s%s", item.kind, item.name,
                f" (sent to {target})" if test_to else "")
    return True


async def send_alerts(w: ITSupportWorker) -> None:
    """The managers': who isn't in at a start time, and the day's summary."""
    if not features.on(w._settings, ALERTS) or w._factory is None or not w.me_id:
        return
    now = service.utcnow()
    async with w._factory() as session:
        digests, summaries = await service.alerts_due(session, now)
        if not digests and not summaries:
            return
        managers = await service.managers_of(
            session, {d.team.id for d in digests} | {s.team.id for s in summaries})
        ceo = await fu.ceo_emails(session)
    board = board_link(w._settings)
    outgoing = [(d.team.id, d.key, digest_message(d, board), "start digest", d.team.name)
                for d in digests]
    outgoing += [(s.team.id, s.key, summary_message(s, board), "day summary", s.team.name)
                 for s in summaries]
    for team_id, key, body, what, team_name in outgoing:
        for manager in managers.get(team_id, []):
            email = manager.email.lower()
            if email in ceo:
                continue
            await _send(w, key=f"{key}:{email}", email=email, name=manager.display_name,
                        body=body, kind="attendance_alert", summary=f"{what} for {team_name}",
                        detail={"team": team_name, "what": what})
