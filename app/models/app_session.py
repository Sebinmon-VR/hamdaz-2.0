"""A phone signed in to the Hamdaz app, with Microsoft or by face.

The web's session is a cookie that ends the same day. A phone stays signed in
for weeks, so its sign-in is a row: ending it (signed out, a lost phone) takes
effect on the next request, which a signed token alone could not do.

The Microsoft one also says "this phone is theirs", for a face that needs that
(``app.auth.phone.proof``).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, String, false, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, Timestamped, UUIDPrimaryKey


class AppSession(Base, UUIDPrimaryKey, Timestamped):
    __tablename__ = "app_sessions"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: "iPhone", "Android": what the person recognises it by.
    phone: Mapped[str | None] = mapped_column(String(120))
    #: The id the app made up for this phone and keeps in its keychain.
    device: Mapped[str | None] = mapped_column(String(64), index=True)
    #: Opened by a face, not with Microsoft.
    by_face: Mapped[bool] = mapped_column(Boolean, server_default=false(), default=False,
                                          nullable=False)
    last_used_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
