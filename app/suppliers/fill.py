"""Filing records into the library's tables, and nothing else.

Adds what is new; an offer already in (by its source key) is left alone, so a
run can be repeated. No mail is sent and nobody is told.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.supplier import Supplier
from app.models.user import User
from app.suppliers.library import Library, Record

#: One filing at a time, over every process.
_LOCK = 812_431


@dataclass
class Filed:
    suppliers_added: int = 0
    offers: int = 0
    #: The same quote met again from its other source: joined, not added.
    joined: int = 0
    already: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__


async def save(session: AsyncSession, records: list[Record]) -> Filed:
    """File the records, oldest first, and commit once: all or nothing."""
    await session.execute(text("select pg_advisory_xact_lock(:k)"), {"k": _LOCK})
    known = (await session.scalars(select(Supplier))).all()
    library = Library(known, (await session.scalars(select(User.display_name))).all())
    already = sum(r.key in library.keys for r in records)
    for record in records:
        library.add(record)
    library.flag_alike()
    # Ids made here, not by the database: the rows then go in batches rather
    # than one round trip each.
    for supplier in library.suppliers:
        for row in (supplier, *supplier.offers, *(p for o in supplier.offers for p in o.prices)):
            row.id = row.id or uuid.uuid4()
    session.add_all(library.added)
    filed = Filed(
        len(library.added), library.filed, library.joined, already, library.skipped)
    await session.commit()
    return filed
