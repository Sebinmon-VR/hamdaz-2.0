"""HR's calendar: public holidays and notices for everybody.

One table for both, because they are the same thing to the person reading the
dashboard — something HR wants them to know about, on a date. A **holiday** is
a day (or days) the office is closed; a **notice** is anything else HR posts —
early closing, a fire drill, a new policy from the 1st.

Each entry is for one office or for everyone. Hamdaz pays people in the UAE
and in India, and their public holidays are not the same days: National Day
means nothing in Kochi, and Onam means nothing in Dubai. Who is in which office
is read from payroll, which already has to know.

``show_from`` is when an entry starts appearing on dashboards; it stays until
its last day passes. That window is the only rule. A whole year of holidays can
be entered in January without twelve of them landing on everybody's screen at
once.

``hr_calendar_seen`` records who has had the pop-up, so it shows once per
person on any device, and so HR can see how many have read a notice.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, Timestamped, UUIDPrimaryKey
from app.models.user import User


class CalendarKind(StrEnum):
    HOLIDAY = "holiday"
    NOTICE = "notice"


class Office(StrEnum):
    """Whose calendar an entry is on. The country codes are payroll's."""

    ALL = "all"
    UAE = "AE"
    INDIA = "IN"


OFFICE_LABELS: dict[str, str] = {
    Office.ALL: "Everyone",
    Office.UAE: "UAE office",
    Office.INDIA: "India office",
}


class HrCalendarEntry(Base, UUIDPrimaryKey, Timestamped):
    __tablename__ = "hr_calendar_entries"
    __table_args__ = (
        CheckConstraint("ends_on >= starts_on", name="ck_hr_calendar_dates_ordered"),
        CheckConstraint("kind IN ('holiday', 'notice')", name="ck_hr_calendar_kind"),
        CheckConstraint("office IN ('all', 'AE', 'IN')", name="ck_hr_calendar_office"),
        # The dashboard's one query: what is showing today.
        Index("ix_hr_calendar_window", "show_from", "ends_on"),
        Index("ix_hr_calendar_starts", "starts_on"),
    )

    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    #: Inclusive, both ends. A one-day entry has them equal.
    starts_on: Mapped[date] = mapped_column(Date, nullable=False)
    ends_on: Mapped[date] = mapped_column(Date, nullable=False)
    details: Mapped[str | None] = mapped_column(Text)
    office: Mapped[str] = mapped_column(
        String(3), default=Office.ALL, server_default=Office.ALL.value, nullable=False
    )
    #: First day it is on dashboards. It stays there until ``ends_on`` has passed.
    show_from: Mapped[date] = mapped_column(Date, nullable=False)
    #: Also pop it up, once per person, when it starts showing.
    popup: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )

    created_by: Mapped[User | None] = relationship(foreign_keys=[created_by_id], lazy="joined")
    updated_by: Mapped[User | None] = relationship(foreign_keys=[updated_by_id], lazy="joined")

    @property
    def day_count(self) -> int:
        return (self.ends_on - self.starts_on).days + 1

    def __repr__(self) -> str:
        return f"<HrCalendarEntry {self.kind} {self.starts_on} {self.title!r}>"


class HrCalendarSeen(Base):
    """One person has had one entry's pop-up."""

    __tablename__ = "hr_calendar_seen"

    entry_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("hr_calendar_entries.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
