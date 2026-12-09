"""The website enquiries bin: delete to it, restore from it.

Anyone who can open the enquiries page can do either (the user, 2026-12-04:
"to a bin, restorable"). A deleted enquiry leaves the list and the counts and
is no longer sent to Teams; it stays under "Deleted" with who put it there and
when. Its status is not touched, so a restore puts it back where it stood.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends

from app.access.deps import module_guard
from app.auth.deps import CurrentUser
from app.website import MODULE_KEY, MODULE_NAME
from app.website.public import Session
from app.website.router import _full, _load
from app.website.schemas import EnquiryOut

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/website-enquiries",
    tags=["website enquiries"],
    dependencies=[Depends(module_guard(MODULE_KEY, MODULE_NAME))],
)


@router.delete("/{enquiry_id}", response_model=EnquiryOut, summary="Move an enquiry to the bin")
async def to_bin(enquiry_id: uuid.UUID, user: CurrentUser, session: Session) -> EnquiryOut:
    row = await _load(session, enquiry_id)
    if row.deleted_at is None:
        row.deleted_at = datetime.now(UTC)
        row.deleted_by_id = user.id
        await session.flush()
        # The person, read now rather than lazily later (MissingGreenlet in async).
        await session.refresh(row, ["deleted_by", "deleted_at"])
        logger.info("website enquiry %s moved to the bin by %s", row.id, user.email)
    return _full(row)


@router.post("/{enquiry_id}/restore", response_model=EnquiryOut, summary="Take it out of the bin")
async def restore(enquiry_id: uuid.UUID, user: CurrentUser, session: Session) -> EnquiryOut:
    row = await _load(session, enquiry_id)
    if row.deleted_at is not None:
        row.deleted_at = None
        row.deleted_by_id = None
        await session.flush()
        await session.refresh(row, ["deleted_by", "deleted_at"])
        logger.info("website enquiry %s restored by %s", row.id, user.email)
    return _full(row)
