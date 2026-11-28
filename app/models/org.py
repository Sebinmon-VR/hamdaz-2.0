"""The organisation chart HR keeps for the website's "Our People" page.

Three things, kept apart on purpose:

* **Teams** (``org_teams``) are the chart's columns: Projects, Software & AI and
  so on. They are not the ERP's ``teams``, which are permission groups — who may
  open which screens — and change for reasons that have nothing to do with how
  the company presents itself. A person can be on three permission teams and on
  one chart team.
* **People** (``org_people``) are the faces. One row per person on the chart,
  usually a member of staff (``user_id``) and sometimes not — a consultant or a
  partner HR wants on the page. Everything the page shows lives here, written by
  HR: the title as the public should read it, a short bio, three skills, the
  colour of their ring, and the photo — the original as uploaded and the
  cut-out the browser made from it.
* **Publications** (``org_publications``) are what the website reads. HR edits
  the rows above as a draft; pressing Publish freezes them into a snapshot, and
  the public endpoint serves only the latest snapshot. A half-finished edit is
  never on the website, and what is on the website can always be said exactly.
  Each published cut-out is copied into ``org_published_photos`` under a random
  key, so a photo changed after publishing does not leak onto the live page
  either, and the website can cache a photo for ever.

Gender is deliberately not stored. The page colours each person's ring pink or
blue, and the colour is what HR picks; the system needs nothing more personal
than that to draw it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, Timestamped, UUIDPrimaryKey
from app.models.user import User


class OrgPosition(StrEnum):
    """Where a person sits on the chart. The page has exactly these three rows."""

    MD = "md"
    HEAD = "head"
    MEMBER = "member"


class OrgOffice(StrEnum):
    """The payroll country codes, so a member of staff's office can be read from payroll."""

    UAE = "AE"
    INDIA = "IN"


class OrgColour(StrEnum):
    PINK = "pink"
    BLUE = "blue"


class OrgTeam(Base, UUIDPrimaryKey, Timestamped):
    """A department on the chart, or a group inside one (Technicians under Business Operations)."""

    __tablename__ = "org_teams"
    __table_args__ = (CheckConstraint("office IN ('AE', 'IN')", name="ck_org_teams_office"),)

    #: The full name, e.g. "Projects & Delivery".
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    #: The short one the chart prints under a head, e.g. "Projects".
    short_name: Mapped[str] = mapped_column(String(40), nullable=False)
    #: The department a group is inside. One level only: a group never has groups of its own.
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("org_teams.id", ondelete="SET NULL"), index=True
    )
    #: Which country's chart a department is on: AE (UAE) or IN (India). A group follows its own.
    office: Mapped[str | None] = mapped_column(String(2))
    #: A line printed under the name, e.g. "Technical reporting: Althaf Hussein, VP Technology".
    note: Mapped[str | None] = mapped_column(String(200))
    #: Left to right on the chart.
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)

    def __repr__(self) -> str:
        return f"<OrgTeam {self.short_name!r}>"


class OrgPerson(Base, UUIDPrimaryKey, Timestamped):
    __tablename__ = "org_people"
    __table_args__ = (
        CheckConstraint("position IN ('md', 'head', 'member')", name="ck_org_people_position"),
        CheckConstraint("office IN ('AE', 'IN')", name="ck_org_people_office"),
        CheckConstraint("colour IN ('pink', 'blue')", name="ck_org_people_colour"),
    )

    #: The member of staff this is, if it is one. Unique: one face per person.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), unique=True
    )
    #: The name as the page prints it. Filled from the staff record, and HR's to change.
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    title: Mapped[str] = mapped_column(String(120), default="", server_default="", nullable=False)
    team_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("org_teams.id", ondelete="SET NULL"), index=True
    )
    position: Mapped[str] = mapped_column(
        String(10),
        default=OrgPosition.MEMBER,
        server_default=OrgPosition.MEMBER.value,
        nullable=False,
    )
    #: Order inside the team.
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    office: Mapped[str] = mapped_column(
        String(2), default=OrgOffice.UAE, server_default=OrgOffice.UAE.value, nullable=False
    )
    colour: Mapped[str] = mapped_column(
        String(5), default=OrgColour.BLUE, server_default=OrgColour.BLUE.value, nullable=False
    )
    bio: Mapped[str | None] = mapped_column(Text)
    skills: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )
    linkedin_url: Mapped[str | None] = mapped_column(String(300))
    #: HR wants them on the page. Publishing also needs consent, below.
    on_website: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    #: Not used: HR collects consent offline, so Publish does not ask for it. Kept from the first
    #: migration rather than dropped from the live table.
    consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    consent_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )

    # The photo. Deferred: a list of people must never drag megabytes of images along.
    #: As uploaded (re-encoded, metadata stripped). Private: never on the website.
    photo_original: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    #: The cut-out the browser made: 900 x 1200 WebP with a transparent background.
    photo_cutout: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    #: Bumped on every new photo, so a publication can tell whether it already has this one.
    photo_version: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    photo_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )

    user: Mapped[User | None] = relationship(foreign_keys=[user_id], lazy="joined")
    team: Mapped[OrgTeam | None] = relationship(lazy="joined")

    @property
    def has_photo(self) -> bool:
        return self.photo_updated_at is not None

    def __repr__(self) -> str:
        return f"<OrgPerson {self.name!r} {self.position}>"


class OrgPublication(Base, UUIDPrimaryKey):
    """One press of Publish: exactly what the website was given."""

    __tablename__ = "org_publications"

    #: 1, 2, 3 … so HR can say "version 4 is live".
    version: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    #: The public JSON, as served. Photo URLs are built at read time from the keys in it.
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: A hash of the draft it was made from, so the ERP can say "changes not published yet".
    signature: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Set in Python as well as in SQL, so the row can be serialised straight after its insert.
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=text("now()"),
        nullable=False,
    )
    published_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )

    published_by: Mapped[User | None] = relationship(lazy="joined")


class OrgPublishedPhoto(Base):
    """A cut-out as it was published, under a key that says nothing about whose it is."""

    __tablename__ = "org_published_photos"

    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("org_people.id", ondelete="SET NULL"), index=True
    )
    #: The person's ``photo_version`` it was copied at.
    photo_version: Mapped[int] = mapped_column(Integer, nullable=False)
    image: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, deferred=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=text("now()"),
        nullable=False,
    )
