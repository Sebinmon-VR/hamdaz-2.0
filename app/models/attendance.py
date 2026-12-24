"""Location-based attendance: where each person works, when, and their marks.

A team's manager (or a super user) sets up the team's **workplaces** (a pin,
a radius, the office whose clock and holidays apply) and puts **staff on the
schedule** (a person, a workplace, the weekdays, start and end time). At the
start time IT Support sends the person the check-in link in Teams; they sign
in and tap Check in, and the phone's location at that tap is what is kept in
a **mark**. The same again for check-out at the end time.

A manager can add a missed check-in or check-out (with a reason, no location)
or excuse a day; a phone's own marks are never deleted.

A web page cannot prove a location is real (a fake-GPS app fools it), so a
mark keeps what helps a manager judge it: the reported accuracy, the server's
own time (never the phone's), the network address it came from (and whether
that is the workplace's office network, when one is set), and which browser
it came from, flagged when it is not the one they usually use.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, Timestamped, UUIDPrimaryKey
from app.models.team import Team
from app.models.user import User


class OutsideRule(StrEnum):
    """What happens when someone marks from outside the workplace's radius."""

    #: Marked, and flagged for the manager. The default: a phone's location
    #: indoors can be hundreds of metres out, and a refused check-in from
    #: somebody who is standing at the door is worse than a flag.
    FLAG = "flag"
    #: Refused, with how far away they are.
    REFUSE = "refuse"


class MarkKind(StrEnum):
    IN = "in"
    OUT = "out"


class MarkSource(StrEnum):
    #: Tapped on the person's phone, with its location.
    PHONE = "phone"
    #: Added by a manager (the phone died, they forgot), with a reason and no
    #: location. A phone mark is never deleted; a manager's can be.
    MANAGER = "manager"


class AttendanceSite(Base, UUIDPrimaryKey, Timestamped):
    """A workplace: a pin and a radius.

    A **company office** has no team: every team can put its people on the
    schedule there, and only administrators change it. A team's own (a
    client's site, a warehouse) belongs to that team and its manager. The pin
    may be left unset while it is being added; a workplace without one stays
    off, so nobody is expected there and no check-in can be judged.
    """

    __tablename__ = "attendance_sites"
    __table_args__ = (
        CheckConstraint("radius_m BETWEEN 20 AND 5000", name="ck_attendance_site_radius"),
        CheckConstraint("office IN ('AE', 'IN')", name="ck_attendance_site_office"),
        CheckConstraint("outside_rule IN ('flag', 'refuse')", name="ck_attendance_site_rule"),
        CheckConstraint("latitude BETWEEN -90 AND 90 AND longitude BETWEEN -180 AND 180",
                        name="ck_attendance_site_point"),
        CheckConstraint("(latitude IS NULL) = (longitude IS NULL)",
                        name="ck_attendance_site_pin_pair"),
        CheckConstraint("NOT is_active OR latitude IS NOT NULL",
                        name="ck_attendance_site_on_has_pin"),
    )

    #: None: a company office, for every team.
    team_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    address: Mapped[str | None] = mapped_column(Text)
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    radius_m: Mapped[int] = mapped_column(
        Integer, default=200, server_default=text("200"), nullable=False
    )
    #: Whose clock and public holidays apply: payroll's country codes.
    office: Mapped[str] = mapped_column(
        String(2), default="AE", server_default=text("'AE'"), nullable=False
    )
    outside_rule: Mapped[str] = mapped_column(
        String(10), default=OutsideRule.FLAG, server_default=text("'flag'"), nullable=False
    )
    #: The office's fixed public addresses, comma-separated. A mark from one of
    #: them is shown as "office network". Optional.
    office_ips: Mapped[str | None] = mapped_column(String(400))
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )

    team: Mapped[Team | None] = relationship(lazy="joined")

    def __repr__(self) -> str:
        return f"<AttendanceSite {self.name!r}>"


class AttendancePerson(Base, UUIDPrimaryKey, Timestamped):
    """Someone attendance knows beyond their ERP account, or without one.

    Two kinds, one table (decided 2026-12-01):

    * **Without an account** (``user_id`` null): site staff with no Microsoft
      account, added by a manager on the team page with a name and a WhatsApp
      number. Their schedules and marks point here, not at ``users``, so they
      never appear in the rest of the ERP — HR staff, payroll, assignment.
    * **With an account** (``user_id`` set, one row per user): only to hold
      their WhatsApp number and personal link, typed in their drawer.

    The personal link needs no sign-in. Its token is worked out from the row
    and ``link_version`` with the server's secret (``attendance.links``), so
    nothing secret is stored and "reset the link" is a version bump. The
    first phone to use it is kept; a mark from another is allowed and flagged.
    """

    __tablename__ = "attendance_people"
    __table_args__ = (
        CheckConstraint("user_id IS NOT NULL OR (name IS NOT NULL AND team_id IS NOT NULL)",
                        name="ck_attendance_person_who"),
        UniqueConstraint("user_id", name="uq_attendance_person_user"),
        Index("ix_attendance_people_team", "team_id"),
    )

    #: The team that added them: required without an account.
    team_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE")
    )
    name: Mapped[str | None] = mapped_column(String(200))
    #: E.164, "+971501234567". None: no WhatsApp, so Teams (or nothing).
    whatsapp: Mapped[str | None] = mapped_column(String(20))
    link_version: Mapped[int] = mapped_column(
        Integer, default=1, server_default=text("1"), nullable=False
    )
    #: The first phone (its ``hamdaz_device`` id) to use the personal link.
    link_device: Mapped[str | None] = mapped_column(String(64))
    link_device_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )

    user: Mapped[User | None] = relationship(foreign_keys=[user_id], lazy="joined")

    @property
    def display_name(self) -> str:
        return self.user.display_name if self.user is not None else (self.name or "")

    def __repr__(self) -> str:
        return f"<AttendancePerson {self.display_name!r}>"


class AttendanceFace(Base, UUIDPrimaryKey, Timestamped):
    """One person's face code, for the phone app (``attendance.faces``).

    A code is 128 numbers worked out from photos; they can't be made from it,
    and no check-in photo is kept. Made only once the person has agreed, by
    their manager or by themselves in the app, and gone with the person.
    """

    __tablename__ = "attendance_faces"
    __table_args__ = (UniqueConstraint("person_id", name="uq_attendance_face_person"),)

    person_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_people.id", ondelete="CASCADE"), nullable=False
    )
    #: From the photo they were set up with.
    code: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    #: From the last scan on their own phone that matched ``code``.
    scan: Mapped[bytes | None] = mapped_column(LargeBinary)
    scanned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: The phone it last matched on. Check-ins from there don't ask again.
    phone: Mapped[str | None] = mapped_column(String(64))
    #: The Organisation page photo it was made from; None for one taken here.
    org_person_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("org_people.id", ondelete="SET NULL")
    )
    #: When the person agreed to it.
    agreed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    added_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )


class AttendanceLogin(Base, UUIDPrimaryKey, Timestamped):
    """One person's employee ID and PIN for the phone app (``attendance.ids``).

    It opens their attendance and nothing else. A manager gives the ID with a
    starting PIN; the person replaces that with their own, or with their face.
    """

    __tablename__ = "attendance_logins"
    __table_args__ = (
        UniqueConstraint("person_id", name="uq_attendance_login_person"),
        UniqueConstraint("uid_key", name="uq_attendance_login_uid"),
    )

    person_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_people.id", ondelete="CASCADE"), nullable=False
    )
    #: As it is shown: "HZ-IN-001", "1004".
    uid: Mapped[str] = mapped_column(String(24), nullable=False)
    #: As it is compared, letters and digits only: "HZIN001".
    uid_key: Mapped[str] = mapped_column(String(24), nullable=False)
    #: Salt and hash; the PIN itself is never kept.
    pin: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    #: Still the one the manager gave, which lapses.
    starting: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    pin_set_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: Wrong PINs in a row, and until when to wait after a few.
    failed: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    wait_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    added_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )


class AttendanceSchedule(Base, UUIDPrimaryKey, Timestamped):
    """One person at one workplace on some weekdays, between two times.

    A person may have more than one (Sunday to Wednesday at the warehouse,
    Thursday at the client's site); ``valid_from``/``valid_to`` bound one to a
    stretch of dates, for a posting that ends.
    """

    __tablename__ = "attendance_schedules"
    __table_args__ = (
        # Equal would be a shift of no length; an end before the start is a
        # night shift that ends the next morning.
        CheckConstraint("ends_at <> starts_at", name="ck_attendance_schedule_times"),
        CheckConstraint("grace_minutes BETWEEN 0 AND 240", name="ck_attendance_schedule_grace"),
        CheckConstraint("link_minutes_before BETWEEN 0 AND 120",
                        name="ck_attendance_schedule_link"),
        CheckConstraint("valid_to IS NULL OR valid_from IS NULL OR valid_to >= valid_from",
                        name="ck_attendance_schedule_dates"),
        Index("ix_attendance_schedules_team_user", "team_id", "user_id"),
        # Someone with an account, or someone without: exactly one.
        CheckConstraint("(user_id IS NULL) <> (person_id IS NULL)",
                        name="ck_attendance_schedule_who"),
    )

    team_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    #: Someone without an account (``AttendancePerson``).
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_people.id", ondelete="CASCADE"), index=True
    )
    site_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_sites.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    #: Monday is 0, as Python's ``date.weekday()``.
    weekdays: Mapped[list[int]] = mapped_column(ARRAY(SmallInteger), nullable=False)
    #: The workplace's local time (its office's clock). An end at or before
    #: the start is the next day's (a night shift).
    starts_at: Mapped[time] = mapped_column(Time, nullable=False)
    ends_at: Mapped[time] = mapped_column(Time, nullable=False)
    #: Minutes after the start that still count as on time.
    grace_minutes: Mapped[int] = mapped_column(
        Integer, default=10, server_default=text("10"), nullable=False
    )
    #: The Teams link goes this many minutes before the start (0: at the start).
    link_minutes_before: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    valid_from: Mapped[date | None] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(String(300))
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )

    user: Mapped[User | None] = relationship(foreign_keys=[user_id], lazy="joined")
    person: Mapped[AttendancePerson | None] = relationship(
        foreign_keys=[person_id], lazy="joined"
    )
    site: Mapped[AttendanceSite] = relationship(lazy="joined")

    @property
    def who_id(self) -> uuid.UUID:
        """The user's id, or the person's: unique across both."""
        return self.user_id or self.person_id  # type: ignore[return-value]

    @property
    def who_name(self) -> str:
        return self.user.display_name if self.user is not None else (
            self.person.display_name if self.person is not None else "")

    def __repr__(self) -> str:
        return f"<AttendanceSchedule {self.who_id} at {self.site_id}>"


class AttendanceMark(Base, UUIDPrimaryKey):
    """One check-in or check-out, with where the phone said it was."""

    __tablename__ = "attendance_marks"
    __table_args__ = (
        UniqueConstraint("schedule_id", "work_date", "kind", name="uq_attendance_mark_once"),
        CheckConstraint("kind IN ('in', 'out')", name="ck_attendance_mark_kind"),
        CheckConstraint("source IN ('phone', 'manager')", name="ck_attendance_mark_source"),
        CheckConstraint("source = 'manager' OR (latitude IS NOT NULL AND longitude IS NOT NULL "
                        "AND distance_m IS NOT NULL AND inside IS NOT NULL)",
                        name="ck_attendance_mark_phone_has_place"),
        Index("ix_attendance_marks_user_day", "user_id", "work_date"),
        Index("ix_attendance_marks_person_day", "person_id", "work_date"),
        Index("ix_attendance_marks_team_day", "team_id", "work_date"),
        Index("ix_attendance_marks_device", "device"),
        CheckConstraint("(user_id IS NULL) <> (person_id IS NULL)",
                        name="ck_attendance_mark_who"),
    )

    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE")
    )
    #: Someone without an account. CASCADE like ``user_id``: their record goes
    #: only when they are deleted outright, which the API never does.
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_people.id", ondelete="CASCADE")
    )
    team_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    #: SET NULL, so a schedule taken off later leaves its history behind.
    schedule_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_schedules.id", ondelete="SET NULL")
    )
    site_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_sites.id", ondelete="SET NULL")
    )
    #: Kept as it was at the time, so a renamed or removed workplace still reads.
    site_name: Mapped[str] = mapped_column(String(120), nullable=False)
    #: The day in the workplace's own clock.
    work_date: Mapped[date] = mapped_column(Date, nullable=False)
    kind: Mapped[str] = mapped_column(String(3), nullable=False)
    #: The server's time for a phone mark; the phone's own only when the app
    #: sent it later for want of a signal (flagged ``sent_late``). The time
    #: the manager gave for one of theirs.
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    #: When the row was written: equal to ``at`` for a phone mark sent at once.
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    source: Mapped[str] = mapped_column(
        String(10), default=MarkSource.PHONE, server_default=text("'phone'"), nullable=False
    )
    added_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    #: When it was due (the start for a check-in, the end for a check-out),
    #: and how many minutes after that it came: late if positive on a
    #: check-in, early if negative on a check-out.
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    minutes_from_due: Mapped[int] = mapped_column(Integer, nullable=False)
    #: Where the phone said it was. None on a manager's mark.
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    #: The phone's own estimate, in metres. Large means it was guessing.
    accuracy_m: Mapped[float | None] = mapped_column(Float)
    distance_m: Mapped[float | None] = mapped_column(Float)
    inside: Mapped[bool | None] = mapped_column(Boolean)
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(400))
    #: A random id kept in a cookie on the browser that marked.
    device: Mapped[str | None] = mapped_column(String(64))
    #: outside, low_accuracy, office_network, new_device, shared_device,
    #: other_phone (a personal link used on another phone than its first),
    #: sent_late, fake_location (the phone app's).
    flags: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )
    #: The person's own note; on a manager's mark, the manager's reason.
    note: Mapped[str | None] = mapped_column(String(300))

    user: Mapped[User | None] = relationship(foreign_keys=[user_id], lazy="joined")
    person: Mapped[AttendancePerson | None] = relationship(
        foreign_keys=[person_id], lazy="joined"
    )
    added_by: Mapped[User | None] = relationship(foreign_keys=[added_by_id], lazy="joined")

    @property
    def who_id(self) -> uuid.UUID:
        return self.user_id or self.person_id  # type: ignore[return-value]

    def __repr__(self) -> str:
        return f"<AttendanceMark {self.kind} {self.who_id} {self.work_date}>"


class AttendancePass(Base, UUIDPrimaryKey):
    """A phone remembered for attendance, so the check-in link opens straight
    to Check in instead of a Microsoft sign-in every morning.

    It lets that phone do one thing: see the person's own day and check in or
    out. The rest of the ERP still needs the normal sign-in. The phone keeps a
    random secret in a cookie; only its SHA-256 is kept here. It lapses after
    ``ATTENDANCE_REMEMBER_DAYS`` without use, when the person's sign-in is
    switched off, or when a manager (or the person) forgets it.
    """

    __tablename__ = "attendance_passes"
    __table_args__ = (Index("ix_attendance_passes_user", "user_id"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    #: The browser's ``hamdaz_device`` id, as on its marks.
    device: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(400))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_used_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    forgotten_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    forgotten_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )

    def __repr__(self) -> str:
        return f"<AttendancePass {self.user_id}>"


class AttendanceExcuse(Base, UUIDPrimaryKey):
    """A manager excused one person's day at one workplace: official visit
    elsewhere, sick with no leave filed, and so on. The day reads "Excused",
    not absent, and no nudge goes."""

    __tablename__ = "attendance_excuses"
    __table_args__ = (
        UniqueConstraint("schedule_id", "work_date", name="uq_attendance_excuse_once"),
        Index("ix_attendance_excuses_team_day", "team_id", "work_date"),
        CheckConstraint("(user_id IS NULL) <> (person_id IS NULL)",
                        name="ck_attendance_excuse_who"),
    )

    schedule_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_schedules.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE")
    )
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_people.id", ondelete="CASCADE")
    )
    team_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )
    work_date: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str] = mapped_column(String(300), nullable=False)
    added_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    added_by: Mapped[User | None] = relationship(foreign_keys=[added_by_id], lazy="joined")
