"""The supplier library: suppliers, what they offered, and each priced item.

Every offer keeps where it came from (a costing's supplier quote, or a mail in
a presales inbox), so each price and detail can be traced back to its
document. See ``app/suppliers/library.py`` for how suppliers are matched.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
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
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, Timestamped, UUIDPrimaryKey

#: Do not read each new row's defaults back: with that, hundreds of rows are
#: written one round trip at a time.
_BATCHED = {"eager_defaults": False}


class Supplier(Base, UUIDPrimaryKey, Timestamped):
    """One company that has quoted us."""

    __tablename__ = "suppliers"
    __mapper_args__ = _BATCHED
    __table_args__ = (
        Index("ix_suppliers_name_key", "name_key"),
        Index("ix_suppliers_domains", "domains", postgresql_using="gin"),
    )

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    #: The name without its legal ending, spaces or case: "zenerequipment".
    name_key: Mapped[str] = mapped_column(String(200), nullable=False)
    #: Every other name it was seen under.
    aliases: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default=text("'{}'::text[]")
    )
    #: Its own email domains (never gmail or ours).
    domains: Mapped[list[str]] = mapped_column(
        ARRAY(String(200)), nullable=False, default=list, server_default=text("'{}'::varchar[]")
    )
    #: The Summary tab's fields (``comparison.supplier_details``), and for
    #: each the source it came from: ``{field: "person" | an offer's key}``.
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    sources: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    #: Things a person should look at: a name like another supplier's, two
    #: tax numbers, a changed IBAN. ``[{kind, text, other_id?}]``.
    flags: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    #: Somebody said this is not a supplier: kept, so it is not added again.
    is_supplier: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    note: Mapped[str | None] = mapped_column(Text)
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )

    offers: Mapped[list[SupplierOffer]] = relationship(
        back_populates="supplier", cascade="all, delete-orphan", lazy="selectin",
        order_by="SupplierOffer.offered_at.desc()",
    )

    def __repr__(self) -> str:
        return f"<Supplier {self.name!r}>"


class SupplierOffer(Base, UUIDPrimaryKey, Timestamped):
    """One quote from a supplier."""

    __tablename__ = "supplier_offers"
    __mapper_args__ = _BATCHED
    __table_args__ = (
        UniqueConstraint("source_key", name="uq_supplier_offers_source"),
        Index("ix_supplier_offers_supplier", "supplier_id"),
        Index("ix_supplier_offers_state", "state"),
    )

    supplier_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suppliers.id", ondelete="CASCADE"), nullable=False
    )
    #: costing or mail; the key is the supplier quote's id or the mail's
    #: internet message id, so nothing is ever added twice.
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    source_key: Mapped[str] = mapped_column(String(520), nullable=False)

    supplier_quote_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("supplier_quotes.id", ondelete="SET NULL")
    )
    quote_request_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("quote_requests.id", ondelete="SET NULL")
    )
    #: The costing's reference and title, as they were.
    reference: Mapped[str | None] = mapped_column(String(300))
    #: Whose inbox the mail is in, who sent it, and the link to open it. The
    #: mail's text is not kept.
    mailbox: Mapped[str | None] = mapped_column(String(320))
    sender_email: Mapped[str | None] = mapped_column(String(320))
    sender_name: Mapped[str | None] = mapped_column(String(200))
    subject: Mapped[str | None] = mapped_column(Text)
    web_link: Mapped[str | None] = mapped_column(Text)
    files: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default=text("'{}'::text[]")
    )

    offered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    quote_number: Mapped[str | None] = mapped_column(String(100))
    currency: Mapped[str | None] = mapped_column(String(3))
    total: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    validity: Mapped[str | None] = mapped_column(Text)
    delivery_time: Mapped[str | None] = mapped_column(Text)
    payment_terms: Mapped[str | None] = mapped_column(Text)
    #: Chosen as the supplier on an approved costing.
    chosen: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    #: ok (its sums add up) or check (``problems`` says why). A person's word
    #: turns check into ok.
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    problems: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    checked_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    supplier: Mapped[Supplier] = relationship(back_populates="offers")
    prices: Mapped[list[SupplierPrice]] = relationship(
        back_populates="offer", cascade="all, delete-orphan", lazy="selectin",
        order_by="SupplierPrice.position",
    )

    def __repr__(self) -> str:
        return f"<SupplierOffer {self.source} {self.quote_number} {self.state}>"


class SupplierPrice(Base, UUIDPrimaryKey, Timestamped):
    """One priced item on an offer."""

    __tablename__ = "supplier_prices"
    __mapper_args__ = _BATCHED
    __table_args__ = (
        Index("ix_supplier_prices_offer", "offer_id"),
        Index("ix_supplier_prices_part", "part_key"),
    )

    offer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("supplier_offers.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    part_number: Mapped[str | None] = mapped_column(String(120))
    #: The part number's letters and digits only, for finding it again.
    part_key: Mapped[str | None] = mapped_column(String(120))
    brand: Mapped[str | None] = mapped_column(String(120))
    unit: Mapped[str | None] = mapped_column(String(40))
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    line_total: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))

    offer: Mapped[SupplierOffer] = relationship(back_populates="prices")


class SupplierMailRead(Base):
    """What came of one quote mail the watch found, read for the library:
    ``filed``, ``not_quote``, ``retry`` or ``gave_up``. Each is read once."""

    __tablename__ = "supplier_mail_reads"

    #: The quote watch's key: the mail's internet message id.
    message_key: Mapped[str] = mapped_column(String(500), primary_key=True)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    tries: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(Text)
    cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6), nullable=False, default=Decimal(0), server_default=text("0"))
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_try_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
