"""The phone app's assistant: each person's conversation with it.

Kept on the server, not on the phone, because an answer takes a while and the
phone may sleep, lose its signal or be closed meanwhile: the answer is here
when they look again, and so is a change still waiting for their yes. Theirs
alone: no route shows one person's conversation to another.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import BigInteger, ForeignKey, Identity, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, Timestamped, UUIDPrimaryKey


class AppAssistantMessage(Base, UUIDPrimaryKey, Timestamped):
    """One message, theirs or the assistant's."""

    __tablename__ = "app_assistant_messages"
    __table_args__ = (
        Index("ix_app_assistant_messages_user_n", "user_id", "n"),
        # One answer at a time for a person, whichever server process took it.
        Index("uq_app_assistant_messages_working", "user_id", unique=True,
              postgresql_where=text("state = 'working'")),
        # The same message sent twice, on a poor signal, is one message.
        Index("uq_app_assistant_messages_sent", "user_id", "client_id", unique=True),
    )

    #: The order of the conversation.
    n: Mapped[int] = mapped_column(BigInteger, Identity(), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    #: "person" or "assistant".
    author: Mapped[str] = mapped_column(String(10), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False, server_default="", default="")
    #: "working" while it is being written, then "done" or "failed".
    state: Mapped[str] = mapped_column(String(10), nullable=False, server_default="done",
                                       default="done")
    #: What it is doing now ("Reading your tasks"), while working.
    doing: Mapped[str | None] = mapped_column(String(200))
    #: Tasks shown as a list under the words.
    rows: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB(none_as_null=True))
    #: Changes it asked about: made only on their yes. None is SQL's NULL, not
    #: JSON's: "is there a question waiting" asks the database for it.
    plan: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB(none_as_null=True))
    #: Their answer to that: "yes" or "no"; "old" when the talk moved on.
    answer: Mapped[str | None] = mapped_column(String(5))
    #: The phone's own id for a message it sent.
    client_id: Mapped[str | None] = mapped_column(String(40))
    #: Which model wrote it ("rules" when none was needed), and how long it took.
    written_by: Mapped[str | None] = mapped_column(String(120))
    took_ms: Mapped[int | None] = mapped_column(Integer)
