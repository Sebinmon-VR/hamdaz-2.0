"""The rules of attendance, with no database in them.

Distance from the workplace, the day's times in the workplace's own clock
(a night shift ends the next morning), what a person's day reads as (on time,
late, not in…), the flags a mark carries, and when each Teams message is due.
Kept apart from the queries so each rule can be tested on its own.
"""

from __future__ import annotations

import ipaddress
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Final, Literal
from zoneinfo import ZoneInfo

#: The office decides the clock. Payroll's country codes.
ZONES: Final = {"AE": ZoneInfo("Asia/Dubai"), "IN": ZoneInfo("Asia/Kolkata")}
OFFICE_NAMES: Final = {"AE": "UAE", "IN": "India"}

#: A phone saying it is only sure to within this many metres was guessing
#: (indoors, no GPS fix yet, or location by network only).
LOW_ACCURACY_M: Final = 150.0
#: How much of the phone's own uncertainty counts in its favour before a
#: workplace that refuses outside marks refuses one.
REFUSE_LEEWAY_M: Final = 100.0

#: The check-in link goes until this long after the start; later than that,
#: a message saying "your day started two hours ago" helps nobody.
IN_LINK_UNTIL: Final = timedelta(hours=2)
#: The check-out link goes until this long after the end.
OUT_LINK_UNTIL: Final = timedelta(hours=2)
#: A check-in is taken from this long before the start.
IN_OPENS: Final = timedelta(hours=3)
#: A check-out is taken until this long after the end.
OUT_CLOSES: Final = timedelta(hours=6)
#: The day's summary goes to managers this long after their team's last end.
SUMMARY_AFTER: Final = timedelta(hours=1)

#: A check-in tapped with no signal is sent by the app when there is one: this
#: late at most. Older than ``SENT_LATE`` it is flagged, for its time is the
#: phone's word, not ours.
LATE_SEND_UNTIL: Final = timedelta(hours=12)
SENT_LATE: Final = timedelta(minutes=2)

WEEKDAY_NAMES: Final = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
WEEK_MINUTES: Final = 7 * 24 * 60


def zone(office: str) -> ZoneInfo:
    return ZONES.get(office, ZONES["AE"])


def local_today(office: str, now: datetime) -> date:
    return now.astimezone(zone(office)).date()


def at(day: date, clock: time, office: str) -> datetime:
    """A time on a day in the workplace's clock, as an aware UTC datetime."""
    return datetime.combine(day, clock, tzinfo=zone(office)).astimezone(UTC)


def overnight(starts_at: time, ends_at: time) -> bool:
    """A shift that ends at or before its start time ends the next day."""
    return ends_at <= starts_at


def span(day: date, starts_at: time, ends_at: time, office: str) -> tuple[datetime, datetime]:
    """The start and end of the shift that starts on ``day``."""
    end_day = day + timedelta(days=1) if overnight(starts_at, ends_at) else day
    return at(day, starts_at, office), at(end_day, ends_at, office)


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres (haversine; plenty for a few km)."""
    r = 6_371_008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def works_on(weekdays: list[int], valid_from: date | None, valid_to: date | None,
             day: date) -> bool:
    if day.weekday() not in weekdays:
        return False
    if valid_from is not None and day < valid_from:
        return False
    return not (valid_to is not None and day > valid_to)


def current_day(*, weekdays: list[int], valid_from: date | None, valid_to: date | None,
                starts_at: time, ends_at: time, office: str, now: datetime) -> date | None:
    """The working day a mark made ``now`` belongs to.

    Today's shift, from three hours before its start to six after its end; or
    yesterday's, while a night shift that began yesterday is still open (a
    22:00–06:00 check-out at 06:10 is yesterday's). None when neither is open.
    """
    today = local_today(office, now)
    for day in (today, today - timedelta(days=1)):
        if not works_on(weekdays, valid_from, valid_to, day):
            continue
        start, end = span(day, starts_at, ends_at, office)
        if start - IN_OPENS <= now <= end + OUT_CLOSES:
            return day
    return None


def week_intervals(weekdays: list[int], starts_at: time, ends_at: time) -> list[tuple[int, int]]:
    """A schedule's shifts as minute ranges in the week (Monday 00:00 = 0)."""
    start = starts_at.hour * 60 + starts_at.minute
    end = ends_at.hour * 60 + ends_at.minute
    length = (end - start) % (24 * 60) or 24 * 60
    return [(d * 1440 + start, d * 1440 + start + length) for d in sorted(set(weekdays))]


def clashes(a: list[tuple[int, int]], b: list[tuple[int, int]]) -> bool:
    """Any overlap, Sunday night running into Monday morning included."""
    for a1, a2 in a:
        for b1, b2 in b:
            for shift in (-WEEK_MINUTES, 0, WEEK_MINUTES):
                if a1 < b2 + shift and b1 + shift < a2:
                    return True
    return False


def minutes_after(moment: datetime, due: datetime) -> int:
    """Whole minutes from ``due`` to ``moment``: 9:00:40 for 9:00 is 0."""
    return math.floor((moment - due).total_seconds() / 60)


def tapped(tapped_at: datetime | None, now: datetime) -> tuple[datetime, bool] | None:
    """When a mark was made and whether it reached us late; None when it is
    too old to take. A phone whose clock runs ahead is given our time."""
    if tapped_at is None or tapped_at > now - SENT_LATE:
        return now, False
    return None if now - tapped_at > LATE_SEND_UNTIL else (tapped_at, True)


# ── an employee ID's PIN ───────────────────────────────────────────────

#: Wrong PINs in a row before the ID needs a new one from the manager.
PIN_LOCKS_AFTER: Final = 10
#: A starting PIN sits in somebody's chat, so it doesn't work for long.
STARTING_PIN_DAYS: Final = 7


def pin_state(*, starting: bool, failed: int, set_at: datetime, now: datetime
              ) -> Literal["starting", "old", "own", "locked"]:
    """The manager's PIN (which lapses), the person's own, or one locked by
    wrong tries."""
    if failed >= PIN_LOCKS_AFTER:
        return "locked"
    if not starting:
        return "own"
    return "old" if now - set_at > timedelta(days=STARTING_PIN_DAYS) else "starting"


# ── a mark ─────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Where:
    distance_m: float
    inside: bool
    #: True when the workplace refuses marks from outside and this one is.
    refused: bool


def where(*, lat: float, lon: float, accuracy: float | None, site_lat: float,
          site_lon: float, radius_m: int, refuse_outside: bool) -> Where:
    d = distance_m(lat, lon, site_lat, site_lon)
    inside = d <= radius_m
    leeway = min(accuracy or 0.0, REFUSE_LEEWAY_M)
    return Where(d, inside, refuse_outside and d - leeway > radius_m)


def parse_ips(text: str | None) -> set[str]:
    """``"94.200.1.2, 2001:db8::1"`` → the valid addresses, normalised."""
    out: set[str] = set()
    for part in (text or "").replace(";", ",").split(","):
        try:
            out.add(str(ipaddress.ip_address(part.strip())))
        except ValueError:
            continue
    return out


def bad_ips(text: str | None) -> list[str]:
    """The parts of an office-address list that are not addresses."""
    bad: list[str] = []
    for part in (text or "").replace(";", ",").split(","):
        if not part.strip():
            continue
        try:
            ipaddress.ip_address(part.strip())
        except ValueError:
            bad.append(part.strip())
    return bad


def client_ip(forwarded_for: str | None, peer: str | None) -> str | None:
    """The caller's address. Azure puts it first in X-Forwarded-For, with the
    port on IPv4 (``"94.200.1.2:51234"``) and in brackets on IPv6."""
    first = (forwarded_for or "").split(",")[0].strip()
    candidate = first or (peer or "")
    if candidate.startswith("["):
        candidate = candidate[1:].split("]")[0]
    elif candidate.count(":") == 1:
        candidate = candidate.split(":")[0]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def flags(*, inside: bool, accuracy: float | None, ip: str | None, office_ips: set[str],
          device: str | None, usual_devices: set[str], shared_device: bool = False
          ) -> list[str]:
    out: list[str] = []
    if not inside:
        out.append("outside")
    if accuracy is None or accuracy > LOW_ACCURACY_M:
        out.append("low_accuracy")
    if ip and ip in office_ips:
        out.append("office_network")
    if device and usual_devices and device not in usual_devices:
        out.append("new_device")
    if shared_device:
        out.append("shared_device")
    return out


FLAG_LABELS: Final = {
    "outside": "Outside the workplace",
    "low_accuracy": "Location not precise",
    "office_network": "On the office network",
    "new_device": "Different phone or browser than usual",
    "shared_device": "Same phone as another person",
    "manager": "Added by a manager",
    "sent_late": "Sent later (no signal), at the phone's own time",
    "fake_location": "The phone said this location is not real",
    "other_phone": "Not the phone this person's link was first used on",
    "face_failed": "The face didn't match, three times",
    "no_face": "No face check",
}


# ── the day ────────────────────────────────────────────────────────────


class Status:
    """What one person's day at one workplace reads as."""

    UPCOMING = "upcoming"      # before the start
    DUE = "due"                # started, still within the grace minutes
    ON_TIME = "on_time"
    LATE = "late"
    NOT_IN = "not_in"          # past the grace, before the end, no check-in
    ABSENT = "absent"          # the end has passed with no check-in
    LEAVE = "leave"
    HOLIDAY = "holiday"
    EXCUSED = "excused"        # a manager excused the day


STATUS_LABELS: Final = {
    Status.UPCOMING: "Not started",
    Status.DUE: "Due now",
    Status.ON_TIME: "On time",
    Status.LATE: "Late",
    Status.NOT_IN: "Not in",
    Status.ABSENT: "Absent",
    Status.LEAVE: "On leave",
    Status.HOLIDAY: "Holiday",
    Status.EXCUSED: "Excused",
}

#: Statuses that mean the person isn't expected: no links, no nudges.
NOT_EXPECTED: Final = frozenset({Status.LEAVE, Status.HOLIDAY, Status.EXCUSED})


def day_status(*, now: datetime, start_at: datetime, end_at: datetime, grace_minutes: int,
               check_in: datetime | None, on_leave: bool, holiday: bool,
               excused: bool = False) -> str:
    """A check-in says it all; without one, a manager's excuse, leave and
    holidays come first, then the clock: not started, due (within the grace),
    not in, and absent once the end has passed."""
    if check_in is not None:
        return Status.LATE if minutes_after(check_in, start_at) > grace_minutes \
            else Status.ON_TIME
    if excused:
        return Status.EXCUSED
    if holiday:
        return Status.HOLIDAY
    if on_leave:
        return Status.LEAVE
    if now < start_at:
        return Status.UPCOMING
    if now > end_at:
        return Status.ABSENT
    if minutes_after(now, start_at) <= grace_minutes:
        return Status.DUE
    return Status.NOT_IN


def out_status(*, now: datetime, end_at: datetime, check_in: datetime | None,
               check_out: datetime | None) -> str | None:
    """``left_early``, ``checked_out``, ``no_check_out`` or None (not yet)."""
    if check_out is not None:
        return "left_early" if minutes_after(check_out, end_at) < 0 else "checked_out"
    if check_in is not None and now > end_at + OUT_CLOSES:
        return "no_check_out"
    return None


OUT_LABELS: Final = {
    "checked_out": "Checked out",
    "left_early": "Left early",
    "no_check_out": "No check-out",
}


def may_mark(kind: str, *, now: datetime, start_at: datetime, end_at: datetime,
             has_in: bool, has_out: bool) -> str | None:
    """Why a mark can't be made now, or None when it can."""
    if kind == "in":
        if has_in:
            return "You've already checked in for this one."
        if now < start_at - IN_OPENS:
            return "It's too early to check in for this one."
        if now > end_at:
            return "This day has ended, so it can't be checked in any more."
        return None
    if has_out:
        return "You've already checked out."
    if not has_in:
        return "Check in first."
    if now > end_at + OUT_CLOSES:
        return "It's too late to check out for this day."
    return None


def link_due(kind: str, *, now: datetime, start_at: datetime, end_at: datetime,
             minutes_before: int, has_in: bool, has_out: bool) -> bool:
    """Whether the Teams link for a check-in (or check-out) is due now."""
    if kind == "in":
        opens = start_at - timedelta(minutes=minutes_before)
        return not has_in and opens <= now <= start_at + IN_LINK_UNTIL
    return has_in and not has_out and end_at <= now <= end_at + OUT_LINK_UNTIL


def nudge_due(*, now: datetime, start_at: datetime, end_at: datetime, grace_minutes: int,
              has_in: bool) -> bool:
    """The "you haven't checked in yet" nudge: once the grace has passed, until
    the check-in link would have stopped, and never past the end."""
    after = start_at + timedelta(minutes=grace_minutes + 1)
    return not has_in and after <= now <= min(start_at + IN_LINK_UNTIL, end_at)


def clock(moment: datetime | time, office: str | None = None) -> str:
    """``9:05 AM`` in the workplace's clock."""
    if isinstance(moment, datetime):
        moment = moment.astimezone(zone(office or "AE")).time()
    hour = moment.hour % 12 or 12
    return f"{hour}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"


def times_label(starts_at: time, ends_at: time) -> str:
    """``9:00 AM – 6:00 PM``, or ``10:00 PM – 6:00 AM (next day)``."""
    tail = " (next day)" if overnight(starts_at, ends_at) else ""
    return f"{clock(starts_at)} – {clock(ends_at)}{tail}"


def days_label(weekdays: list[int]) -> str:
    """``Mon–Fri``, ``Sun–Thu``, ``Mon, Wed, Sat``."""
    days = sorted(set(weekdays))
    if not days:
        return "—"
    if len(days) == 7:
        return "Every day"
    # A run that may wrap past Sunday (Sun–Thu is 6,0,1,2,3).
    for start in days:
        run = [(start + i) % 7 for i in range(len(days))]
        if sorted(run) == days and len(days) >= 3:
            return f"{WEEKDAY_NAMES[run[0]]}–{WEEKDAY_NAMES[run[-1]]}"
    return ", ".join(WEEKDAY_NAMES[d] for d in days)


def nice_distance(metres: float) -> str:
    if metres < 1000:
        return f"{round(metres)} m"
    return f"{metres / 1000:.1f} km"
