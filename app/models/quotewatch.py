"""Quote watch: supplier quotes arriving in the presales team's mailboxes.

One settings row, and one row per supplier mail looked at. A mail is one row
however many of the team it reached (suppliers reply to everybody on the RFQ):
keyed by its internet message id, with every mailbox it was found in.

A mail that is not about an RFQ keeps only what it is and when it came — no
subject, no names of files — so the table is a record of quotes, not a copy
of anybody's inbox. See app/quotewatch.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, Timestamped, UUIDPrimaryKey


class QuoteWatchSettings(Base, Timestamped):
    """The one row: on or off, whose mail, and who is told."""

    __tablename__ = "quote_watch_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    #: Haiku for the mails the rules cannot settle, and for close task calls.
    use_model: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    #: The team whose members' inboxes are read.
    team_slug: Mapped[str] = mapped_column(
        String(64), default="presales", server_default=text("'presales'"), nullable=False
    )
    #: Who gets the Teams message for each quote while testing (the user,
    #: 2026-12-21: "as of now just send the result to my teams chat").
    send_to: Mapped[str] = mapped_column(
        String(320), default="sebin@hamdaz.com", server_default=text("'sebin@hamdaz.com'"),
        nullable=False,
    )
    #: Who gets each quote in Teams (the user, 2026-12-22: "a switch ... add
    #: the teams or specific users ... or a hybrid option like if i need to
    #: see also the result"): ``{"mode": "chosen" | "owner" | "both",
    #: "people": [email], "teams": [slug], "owners_from": iso}``. ``chosen``
    #: is the chosen people only (testing); ``owner`` the person each quote is
    #: for; ``both`` the two. Owners get only quotes the watch found after
    #: ``owners_from``. Empty: the chosen person is ``send_to``. See
    #: app/quotewatch/teams.py.
    delivery: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"), nullable=False
    )
    #: Mail received before this is not read by the loop (a backfill can).
    watch_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Each mailbox's delta link: ``{mailbox: link}``.
    cursors: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"), nullable=False
    )
    last_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )


class QuoteMail(Base, UUIDPrimaryKey, Timestamped):
    """One mail from outside, read in one or more of the team's inboxes."""

    __tablename__ = "quote_watch_mails"
    __table_args__ = (
        UniqueConstraint("message_key", name="uq_quote_watch_mails_message"),
        Index("ix_quote_watch_mails_received", "received_at"),
        Index("ix_quote_watch_mails_kind", "kind"),
    )

    #: The internet message id: the same in every inbox the mail reached.
    message_key: Mapped[str] = mapped_column(String(500), nullable=False)
    #: The first inbox it was read in, and its id there.
    mailbox: Mapped[str] = mapped_column(String(320), nullable=False)
    graph_message_id: Mapped[str] = mapped_column(Text, nullable=False)
    #: Every one of the team's inboxes it was found in.
    mailboxes: Mapped[list[str]] = mapped_column(
        ARRAY(String(320)), nullable=False, default=list, server_default=text("'{}'::varchar[]")
    )
    conversation_id: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sender_email: Mapped[str | None] = mapped_column(String(320))
    sender_name: Mapped[str | None] = mapped_column(String(200))
    #: Kept only for a mail about an RFQ (a quote, a regret, a question).
    subject: Mapped[str | None] = mapped_column(Text)
    attachment_names: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default=text("'{}'::text[]")
    )
    web_link: Mapped[str | None] = mapped_column(Text)

    #: quote, regret, question, reply (other answer in an RFQ thread),
    #: automatic (out of office, recall, bounce), not_rfq.
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    #: rules or model.
    decided_by: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(Float)
    supplier: Mapped[str | None] = mapped_column(String(200))
    #: The supplier's own quote number, when the mail or a file name gives it.
    quote_ref: Mapped[str | None] = mapped_column(String(120))
    #: Numbers read from the subject: tender and PR numbers, and the team's
    #: short reference (the tender number's last four digits).
    refs: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default=text("'{}'::text[]")
    )

    #: The Proposals task it is for, and how that was found.
    matched_item_id: Mapped[str | None] = mapped_column(String(64))
    match_method: Mapped[str | None] = mapped_column(String(30))
    match_score: Mapped[float | None] = mapped_column(Float)
    match_reason: Mapped[str | None] = mapped_column(Text)
    candidates: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )
    task: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: Whose task it is: who would be told, once members are told.
    owner_email: Mapped[str | None] = mapped_column(String(320))
    model_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6), default=Decimal(0), server_default=text("0"), nullable=False
    )
    #: Read by a look back over older mail rather than as it arrived.
    backfill: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    #: Its quote goes to Teams. A look back keeps its mails without telling
    #: anybody unless asked to.
    notify: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )

    #: The Teams message: when, to whom, or why it failed.
    teams_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    teams_to: Mapped[str | None] = mapped_column(String(320))
    teams_error: Mapped[str | None] = mapped_column(Text)

    #: Its prices, read off the files (or the mail) for a quote whose task was
    #: found: ``pending`` until read, then ``read`` or ``unreadable``. Empty
    #: for a mail that is not read for prices. See app/quotewatch/offers.py.
    offer_state: Mapped[str | None] = mapped_column(String(20))
    #: ``{"offers": [...one per file...], "check": {...}}``: what was read and
    #: whether a second, separate reading agrees with it.
    offer: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    offer_error: Mapped[str | None] = mapped_column(Text)
    offer_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:
        return f"<QuoteMail {self.kind} {self.sender_email} {self.subject!r:.40}>"


class QuoteAsk(Base, UUIDPrimaryKey, Timestamped):
    """One question in Teams: make the costing sheet from these quotes?

    Asked each time a checked quote comes in for a task, listing every quote
    read for it so far; a newer ask for the same task replaces the open one.
    The answer (the supplier, the margin) is read by rules, and a yes makes a
    DRAFT costing — never sent for approval. See app/quotewatch/asks.py.
    """

    __tablename__ = "quote_watch_asks"
    __table_args__ = (
        Index("ix_quote_watch_asks_to_state", "asked_to", "state"),
        Index("ix_quote_watch_asks_item", "item_id"),
    )

    #: The Proposals task, and what it was when asked.
    item_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: Who was asked (the tester while testing), and where.
    asked_to: Mapped[str] = mapped_column(String(320), nullable=False)
    #: Whose task it is: who would be asked once members are.
    owner_email: Mapped[str | None] = mapped_column(String(320))
    chat_id: Mapped[str | None] = mapped_column(Text)
    teams_message_id: Mapped[str | None] = mapped_column(Text)
    #: The quotes offered, numbered from 1: mail id, supplier, totals, check.
    options: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )
    #: The option proposed (the cheapest, checked one), from 1.
    proposed: Mapped[int | None] = mapped_column(Integer)
    #: asked, need_margin, building, built, failed, declined, waiting, replaced.
    state: Mapped[str] = mapped_column(
        String(20), default="asked", server_default=text("'asked'"), nullable=False
    )
    choice: Mapped[int | None] = mapped_column(Integer)
    margin_percent: Mapped[Decimal | None] = mapped_column(Numeric(6, 3))
    answer: Mapped[str | None] = mapped_column(Text)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: The draft costing made, its figures and the filed PDF.
    quote_request_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("quote_requests.id", ondelete="SET NULL")
    )
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    built_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:
        return f"<QuoteAsk {self.item_id} {self.state} to {self.asked_to}>"
