"""Website enquiries, for the people who answer them.

Gated by the ``website_enquiries`` module on the router itself, so a route added
later cannot forget it. Super admins reach it as they reach everything; the CEO
and managers by their role (``ROLE_MODULES``); anybody else through a team a
super admin granted it to — Sales, typically.
"""

from __future__ import annotations

import logging
import uuid
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi import status as http_status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.access.deps import module_guard
from app.auth.deps import CurrentUser
from app.core.config import Settings, get_settings
from app.core.db import get_session
from app.directory.graph import GraphDirectory, GraphError
from app.directory.provisioning import UserNotResolvableError, resolve_user
from app.models.user import User
from app.models.website import WebsiteEnquiry, WebsiteEnquirySettings, WebsiteEnquiryStatus
from app.roles.catalogue import ADMIN_ROLES
from app.roles.service import global_role_keys
from app.website import MODULE_KEY, MODULE_NAME, service
from app.website.schemas import (
    EnquiryOut,
    EnquiryPage,
    EnquirySettingsIn,
    EnquirySettingsOut,
    EnquirySummaryOut,
    EnquiryUpdateIn,
    PersonOut,
    RecipientOut,
)

router = APIRouter(
    prefix="/website-enquiries",
    tags=["website enquiries"],
    dependencies=[Depends(module_guard(MODULE_KEY, MODULE_NAME))],
)

logger = logging.getLogger("hamdaz.website")

Session = Annotated[AsyncSession, Depends(get_session)]
AppSettings = Annotated[Settings, Depends(get_settings)]


def _person(user: User | None) -> PersonOut | None:
    if user is None:
        return None
    return PersonOut(id=user.id, name=user.display_name, email=user.email)


def _preview(message: str) -> str:
    flat = " ".join(message.split())
    return flat if len(flat) <= 160 else f"{flat[:157].rstrip()}…"


def _summary(row: WebsiteEnquiry) -> dict:
    return {
        "id": row.id,
        "created_at": row.created_at,
        "name": row.name,
        "company": row.company,
        "email": row.email,
        "phone": row.phone,
        "topics": list(row.topics or []),
        "preview": _preview(row.message),
        "status": row.status,
        "assigned_to": _person(row.assigned_to),
    }


def _full(row: WebsiteEnquiry) -> EnquiryOut:
    return EnquiryOut(
        **_summary(row),
        message=row.message,
        page=row.page,
        landing=row.landing,
        referrer=row.referrer,
        attribution=dict(row.attribution or {}),
        notes=row.notes,
        handled_at=row.handled_at,
        deleted_at=row.deleted_at,
        deleted_by=_person(row.deleted_by),
        handled_by=_person(row.handled_by),
        updated_at=row.updated_at,
    )


async def _load(session: AsyncSession, enquiry_id: uuid.UUID) -> WebsiteEnquiry:
    try:
        return await service.get(session, enquiry_id)
    except service.NotFoundError as exc:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("", response_model=EnquiryPage, summary="Enquiries, newest first")
async def index(
    session: Session,
    _user: CurrentUser,
    status: WebsiteEnquiryStatus | None = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    binned: Annotated[bool, Query(alias="bin", description="The bin instead of the list")] = False,
) -> EnquiryPage:
    rows, total, counts = await service.listing(
        session, status=status, search=q, limit=limit, offset=offset, binned=binned
    )
    return EnquiryPage(
        enquiries=[EnquirySummaryOut(**_summary(r)) for r in rows], total=total, counts=counts
    )


@router.get("/people", response_model=list[PersonOut], summary="Who an enquiry can be given to")
async def people(session: Session, _user: CurrentUser) -> list[PersonOut]:
    """Everyone who can open this module — nobody else could take one on."""
    return [p for u in await service.people_who_can_see(session) if (p := _person(u))]


# ── who is told (the settings on the page) ─────────────────────────────


async def _may_edit(session: AsyncSession, user: User) -> bool:
    """Super admins, the CEO and managers pick who is told."""
    return bool(await global_role_keys(session, user.id) & ADMIN_ROLES)


def _directory(request: Request) -> GraphDirectory | None:
    return getattr(request.app.state, "graph", None)


async def _people(
    session: AsyncSession, directory: GraphDirectory | None
) -> list[RecipientOut]:
    """Everyone who can be picked: the whole Microsoft directory (staff, not
    guests or disabled accounts), not only those who have signed in to the
    ERP. Somebody who never has carries their Entra object id here and gets a
    user row when picked and saved (``resolve_user``, as teams and roles do).
    Anyone the ERP has marked inactive (left) is not offered."""
    local = (await session.scalars(select(User))).unique().all()
    by_oid = {u.entra_object_id: u for u in local if u.entra_object_id}
    by_mail = {u.email.strip().lower(): u for u in local if u.email}
    can_open = {u.id for u in await service.people_who_can_see(session)}
    org = []
    if directory is not None:
        try:
            org = await directory.list_users()
        except (GraphError, httpx.HTTPError) as exc:
            logger.warning("website enquiry settings: the directory could not be read: %s", exc)
    people: dict[uuid.UUID, RecipientOut] = {}
    for p in org:
        mail = (p.email or p.user_principal_name or "").strip()
        if not mail:
            continue
        u = by_oid.get(p.object_id) or by_mail.get(mail.lower())
        if u is not None:
            if u.is_active and u.email:
                people[u.id] = RecipientOut(id=u.id, name=u.display_name or u.email,
                                            email=u.email, can_open=u.id in can_open)
            continue
        try:
            oid = uuid.UUID(p.object_id)
        except ValueError:
            continue
        people[oid] = RecipientOut(id=oid, name=p.display_name or mail, email=mail,
                                   can_open=False)
    # Users the directory read missed (or could not give): still offered.
    for u in local:
        if u.is_active and u.email and u.id not in people:
            people[u.id] = RecipientOut(id=u.id, name=u.display_name or u.email,
                                        email=u.email, can_open=u.id in can_open)
    return sorted(people.values(), key=lambda r: r.name.casefold())


async def _settings_out(
    session: AsyncSession, row: WebsiteEnquirySettings, app: Settings, user: User,
    directory: GraphDirectory | None,
) -> EnquirySettingsOut:
    by = await session.get(User, row.updated_by_id) if row.updated_by_id else None
    return EnquirySettingsOut(
        recipient_ids=list(row.recipient_ids or []),
        by_email=row.by_email,
        by_teams=row.by_teams,
        sender=app.it_support_email,
        can_edit=await _may_edit(session, user),
        updated_at=row.updated_at,
        updated_by=by.display_name if by else None,
        people=await _people(session, directory),
    )


@router.get("/settings", response_model=EnquirySettingsOut, summary="Who is told, and how")
async def read_settings(
    request: Request, session: Session, user: CurrentUser, app: AppSettings
) -> EnquirySettingsOut:
    row = await service.get_settings(session)
    return await _settings_out(session, row, app, user, _directory(request))


@router.put("/settings", response_model=EnquirySettingsOut, summary="Pick who is told")
async def write_settings(
    request: Request, body: EnquirySettingsIn, session: Session, user: CurrentUser,
    app: AppSettings,
) -> EnquirySettingsOut:
    if not await _may_edit(session, user):
        raise HTTPException(
            status_code=http_status.HTTP_403_FORBIDDEN,
            detail="Only a super admin, the CEO or a manager can change who is told.",
        )
    directory = _directory(request)
    # A pick is a user id, or the Entra object id of someone who has never
    # signed in: they get their user row now.
    ids: list[uuid.UUID] = []
    for picked in body.recipient_ids:
        try:
            ids.append((await resolve_user(session, directory, str(picked))).id)
        except (UserNotResolvableError, GraphError, httpx.HTTPError) as exc:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail="Somebody picked could not be found in the directory. "
                "Reload and pick again.",
            ) from exc
    try:
        row = await service.save_settings(
            session, recipient_ids=ids, by_email=body.by_email, by_teams=body.by_teams, by=user,
        )
    except service.EnquiryError as exc:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return await _settings_out(session, row, app, user, directory)


@router.get("/{enquiry_id}", response_model=EnquiryOut, summary="One enquiry")
async def detail(enquiry_id: uuid.UUID, session: Session, _user: CurrentUser) -> EnquiryOut:
    return _full(await _load(session, enquiry_id))


@router.patch("/{enquiry_id}", response_model=EnquiryOut, summary="Take it on, move it along")
async def change(
    enquiry_id: uuid.UUID, body: EnquiryUpdateIn, session: Session, user: CurrentUser
) -> EnquiryOut:
    row = await _load(session, enquiry_id)
    try:
        row = await service.update(
            session, row, changes=body.model_dump(include=body.model_fields_set), by=user
        )
    except service.EnquiryError as exc:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _full(row)
