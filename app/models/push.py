"""Notifications on people's phones.

Four tables. ``push_phones`` is where a phone can be reached: a phone puts
itself here when its owner says yes, and takes itself out when they sign out.
``push_messages`` is what somebody wrote in the ERP, or a holiday HR ticked
"Send to phones" on. ``push_sends`` is who each one went to, one row for each
phone, **written before it is sent**: a restart, a second server or a deploy
finds the row and leaves that phone alone, so nothing arrives twice.
``push_rules`` says which of the ERP's own alerts also go to phones, and whose.

**Whose phone.** Somebody signed in with Microsoft (or a face that is surely
theirs) has ``user_id``. Somebody signed in with an employee ID has
``person_id``, and ``user_id`` too when they have an account; that phone may
show attendance only, so it gets messages and holidays but never an alert out
of the rest of the ERP.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, Timestamped, UUIDPrimaryKey
from app.models.user import User


class PushChannel(StrEnum):
    #: The installed Android app, through Expo's push service.
    EXPO = "expo"
    #: The Safari version on an iPhone's home screen, straight to Apple.
    WEB = "web"


class PushState(StrEnum):
    """A message."""

    SCHEDULED = "scheduled"
    SENDING = "sending"
    SENT = "sent"
    CANCELLED = "cancelled"
    #: The server was down for so long that it was no longer worth sending.
    MISSED = "missed"


class SendState(StrEnum):
    """One message on one phone."""

    #: Claimed. One that stays here was cut off by a restart: not sure it went.
    SENDING = "sending"
    SENT = "sent"
    #: The phone's push service says it has it.
    DELIVERED = "delivered"
    FAILED = "failed"
    #: The person has no phone that takes notifications.
    NO_PHONE = "no_phone"


class PushPhone(Base, UUIDPrimaryKey, Timestamped):
    __tablename__ = "push_phones"
    __table_args__ = (
        CheckConstraint("user_id IS NOT NULL OR person_id IS NOT NULL", name="ck_push_phone_whose"),
        CheckConstraint("channel IN ('expo', 'web')", name="ck_push_phone_channel"),
        Index("uq_push_phone_device", "device", unique=True),
        Index("uq_push_phone_address", "address", unique=True),
    )

    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    #: Signed in with an employee ID: attendance only.
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_people.id", ondelete="CASCADE"), index=True
    )
    #: Their check-in link's version then: a link reset ends the phone too.
    link_version: Mapped[int | None] = mapped_column(Integer)
    #: The id the app made up for this phone. One phone, one row, whoever has it now.
    device: Mapped[str] = mapped_column(String(64), nullable=False)
    channel: Mapped[str] = mapped_column(String(8), nullable=False)
    #: Expo's token for the phone, or the browser's own push address.
    address: Mapped[str] = mapped_column(Text, nullable=False)
    #: What a browser needs its messages locked with: ``p256dh`` and ``auth``.
    keys: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"), nullable=False
    )
    #: "iPhone", "Android phone".
    name: Mapped[str | None] = mapped_column(String(60))
    #: The app was taken off the phone, or notifications were switched off there.
    gone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PushMessage(Base, UUIDPrimaryKey, Timestamped):
    __tablename__ = "push_messages"
    __table_args__ = (
        CheckConstraint(
            "office IN ('all', 'AE', 'IN', 'selected')", name="ck_push_message_office"
        ),
        # A holiday's message is made by the worker, by its name: once only.
        Index("uq_push_message_source", "source", unique=True,
              postgresql_where=text("source IS NOT NULL")),
        Index("ix_push_messages_due", "state", "send_at"),
    )

    title: Mapped[str] = mapped_column(String(80), nullable=False)
    body: Mapped[str] = mapped_column(String(400), nullable=False)
    #: What a tap opens: a path in the web app, which the phone app knows too.
    link: Mapped[str | None] = mapped_column(String(300))

    #: Who it is for, as on the holiday calendar. Read at the send, not copied.
    office: Mapped[str] = mapped_column(String(10), nullable=False)
    team_ids: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )
    user_ids: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )
    #: People who only have an employee ID.
    person_ids: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )

    send_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    state: Mapped[str] = mapped_column(String(10), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Why it hasn't gone yet, in words.
    trouble: Mapped[str | None] = mapped_column(String(300))
    #: "holiday:<entry>:<show|before>:<first day>:<last day>"; null when written by hand.
    source: Mapped[str | None] = mapped_column(String(120))
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )

    created_by: Mapped[User | None] = relationship(foreign_keys=[created_by_id], lazy="joined")


class PushSend(Base, UUIDPrimaryKey, Timestamped):
    __tablename__ = "push_sends"
    __table_args__ = (
        CheckConstraint("(message_id IS NULL) <> (notification_id IS NULL)",
                        name="ck_push_send_of_one"),
        Index("uq_push_send_message_phone", "message_id", "phone_id", unique=True,
              postgresql_where=text("message_id IS NOT NULL AND phone_id IS NOT NULL")),
        Index("uq_push_send_alert_phone", "notification_id", "phone_id", unique=True,
              postgresql_where=text("notification_id IS NOT NULL AND phone_id IS NOT NULL")),
        Index("ix_push_sends_message", "message_id"),
        Index("ix_push_sends_receipts", "created_at",
              postgresql_where=text("state = 'sent' AND ticket IS NOT NULL")),
    )

    message_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("push_messages.id", ondelete="CASCADE")
    )
    #: One of the ERP's own alerts (the bell's row).
    notification_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("notifications.id", ondelete="CASCADE")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE")
    )
    person_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("attendance_people.id", ondelete="CASCADE")
    )
    phone_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("push_phones.id", ondelete="SET NULL")
    )
    state: Mapped[str] = mapped_column(String(10), nullable=False)
    #: Expo's number for it, asked about later: did the phone get it?
    ticket: Mapped[str | None] = mapped_column(String(80))
    error: Mapped[str | None] = mapped_column(String(300))
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PushRule(Base, Timestamped):
    """One sort of ERP alert, and whose phones it goes to. No row: off."""

    __tablename__ = "push_rules"

    #: A key of ``app.push.kinds.KINDS``.
    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    is_on: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    office: Mapped[str] = mapped_column(
        String(10), default="all", server_default=text("'all'"), nullable=False
    )
    team_ids: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )
    user_ids: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )
    #: Switched on then: what was raised before it never goes to a phone.
    since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
