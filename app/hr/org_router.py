"""HR's side of the organisation chart: teams, people, photos and Publish.

Everything here is HR's (``HRUser``). The website reads only what was published,
through ``app.hr.org_public``. See ``app.hr.org`` for the rules.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.hr import org
from app.hr.access import HRUser
from app.models.org import OrgColour, OrgOffice, OrgPerson, OrgPosition, OrgPublication, OrgTeam

router = APIRouter(prefix="/hr/org", tags=["hr"])

Session = Annotated[AsyncSession, Depends(get_session)]


# ── shapes ─────────────────────────────────────────────────────────────


class OrgTeamOut(BaseModel):
    id: uuid.UUID
    name: str
    short_name: str
    #: The department a group is inside; null for a department.
    parent_id: uuid.UUID | None
    #: A department's country chart; null for a group (it follows its department).
    office: OrgOffice | None
    note: str | None
    sort_order: int


class OrgPersonOut(BaseModel):
    id: uuid.UUID
    #: The member of staff, when this is one.
    user_id: uuid.UUID | None
    user_email: str | None
    name: str
    title: str
    team_id: uuid.UUID | None
    position: OrgPosition
    sort_order: int
    office: OrgOffice
    colour: OrgColour
    bio: str | None
    skills: list[str]
    linkedin_url: str | None
    on_website: bool
    consent: bool
    consent_at: datetime | None
    has_photo: bool
    #: Changes with every new photo; add it to the photo URL so a browser never shows an old one.
    photo_version: int
    photo_updated_at: datetime | None
    updated_at: datetime


class OrgPublishedOut(BaseModel):
    version: int
    published_at: datetime
    published_by_name: str | None
    people: int


class OrgStateOut(BaseModel):
    teams: list[OrgTeamOut]
    people: list[OrgPersonOut]
    published: OrgPublishedOut | None
    #: The draft differs from what is on the website.
    changes: bool
    #: What stops Publish.
    problems: list[str]
    #: Worth knowing, but Publish still works.
    warnings: list[str]


class OrgTeamIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    short_name: str = Field(default="", max_length=40)
    parent_id: uuid.UUID | None = None
    office: OrgOffice | None = None
    note: str | None = Field(default=None, max_length=200)

    def to_input(self) -> org.TeamInput:
        return org.TeamInput(
            name=self.name,
            short_name=self.short_name,
            parent_id=self.parent_id,
            office=self.office,
            note=self.note,
        )


class OrderIn(BaseModel):
    ids: list[uuid.UUID] = Field(max_length=500)


class OrgPersonIn(BaseModel):
    #: Only on create: the member of staff this face is. Leave out for someone who is not on staff.
    user_id: uuid.UUID | None = None
    name: str = Field(min_length=1, max_length=120)
    title: str = Field(default="", max_length=120)
    team_id: uuid.UUID | None = None
    position: OrgPosition = OrgPosition.MEMBER
    office: OrgOffice = OrgOffice.UAE
    colour: OrgColour = OrgColour.BLUE
    bio: str | None = Field(default=None, max_length=org.MAX_BIO_CHARS)
    skills: list[str] = Field(default_factory=list, max_length=org.MAX_SKILLS)
    linkedin_url: str | None = Field(default=None, max_length=300)
    on_website: bool = False
    consent: bool = False

    def to_input(self) -> org.PersonInput:
        return org.PersonInput(
            name=self.name,
            title=self.title,
            team_id=self.team_id,
            position=self.position,
            office=self.office,
            colour=self.colour,
            bio=self.bio,
            skills=self.skills,
            linkedin_url=self.linkedin_url,
            on_website=self.on_website,
            consent=self.consent,
        )


class OrgPrefillOut(BaseModel):
    name: str
    title: str
    office: OrgOffice


class OrgStaffProfileOut(BaseModel):
    """A member of staff's face on the chart, or what one would start with."""

    person: OrgPersonOut | None
    prefill: OrgPrefillOut


def _team_out(t: OrgTeam) -> OrgTeamOut:
    return OrgTeamOut(
        id=t.id,
        name=t.name,
        short_name=t.short_name,
        parent_id=t.parent_id,
        office=OrgOffice(t.office) if t.office else None,
        note=t.note,
        sort_order=t.sort_order,
    )


def _person_out(p: OrgPerson) -> OrgPersonOut:
    return OrgPersonOut(
        id=p.id,
        user_id=p.user_id,
        user_email=p.user.email if p.user else None,
        name=p.name,
        title=p.title,
        team_id=p.team_id,
        position=OrgPosition(p.position),
        sort_order=p.sort_order,
        office=OrgOffice(p.office),
        colour=OrgColour(p.colour),
        bio=p.bio,
        skills=list(p.skills or []),
        linkedin_url=p.linkedin_url,
        on_website=p.on_website,
        consent=p.consent_at is not None,
        consent_at=p.consent_at,
        has_photo=p.has_photo,
        photo_version=p.photo_version,
        photo_updated_at=p.photo_updated_at,
        updated_at=p.updated_at,
    )


def _published_out(row: OrgPublication | None) -> OrgPublishedOut | None:
    if row is None:
        return None
    return OrgPublishedOut(
        version=row.version,
        published_at=row.published_at,
        published_by_name=row.published_by.display_name if row.published_by else None,
        people=len(row.snapshot.get("people", [])),
    )


def _bad(exc: org.OrgError) -> HTTPException:
    code = (
        status.HTTP_404_NOT_FOUND
        if isinstance(exc, org.NotFoundError)
        else status.HTTP_400_BAD_REQUEST
    )
    return HTTPException(code, str(exc))


async def _state(session: AsyncSession) -> OrgStateOut:
    review = await org.review(session)
    return OrgStateOut(
        teams=[_team_out(t) for t in await org.teams(session)],
        people=[_person_out(p) for p in await org.people(session)],
        published=_published_out(await org.latest(session)),
        changes=await org.has_changes(session, review),
        problems=review.problems,
        warnings=review.warnings,
    )


# ── the whole chart ────────────────────────────────────────────────────


@router.get(
    "", response_model=OrgStateOut, summary="The chart: teams, people, and what is published"
)
async def state(_hr: HRUser, session: Session) -> OrgStateOut:
    return await _state(session)


@router.post("/publish", response_model=OrgStateOut, summary="Put the chart on the website")
async def publish(actor: HRUser, session: Session) -> OrgStateOut:
    try:
        await org.publish(session, actor=actor)
    except org.NotReadyError as exc:
        # One sentence for the toast; the chart's own GET lists each problem.
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Not ready to publish: " + " ".join(exc.problems)
        ) from exc
    await session.commit()
    return await _state(session)


# ── teams ──────────────────────────────────────────────────────────────


@router.post(
    "/teams", response_model=OrgTeamOut, status_code=status.HTTP_201_CREATED, summary="Add a team"
)
async def create_team(payload: OrgTeamIn, _hr: HRUser, session: Session) -> OrgTeamOut:
    try:
        row = await org.create_team(session, payload.to_input())
    except org.OrgError as exc:
        raise _bad(exc) from exc
    await session.commit()
    return _team_out(row)


@router.put(
    "/teams/order",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Reorder the teams, left to right",
)
async def order_teams(payload: OrderIn, _hr: HRUser, session: Session) -> Response:
    try:
        await org.order_teams(session, payload.ids)
    except org.OrgError as exc:
        raise _bad(exc) from exc
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/teams/{team_id}", response_model=OrgTeamOut, summary="Rename a team")
async def update_team(
    team_id: uuid.UUID, payload: OrgTeamIn, _hr: HRUser, session: Session
) -> OrgTeamOut:
    try:
        row = await org.update_team(session, await org.team(session, team_id), payload.to_input())
    except org.OrgError as exc:
        raise _bad(exc) from exc
    await session.commit()
    return _team_out(row)


@router.delete(
    "/teams/{team_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a team (its people stay)",
)
async def delete_team(team_id: uuid.UUID, _hr: HRUser, session: Session) -> Response:
    try:
        await org.delete_team(session, await org.team(session, team_id))
    except org.OrgError as exc:
        raise _bad(exc) from exc
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── people ─────────────────────────────────────────────────────────────


@router.get(
    "/staff/{user_id}",
    response_model=OrgStaffProfileOut,
    summary="A member of staff's face on the chart, for the Staff screen",
)
async def staff_profile(user_id: uuid.UUID, _hr: HRUser, session: Session) -> OrgStaffProfileOut:
    try:
        fill = await org.prefill(session, user_id)
    except org.OrgError as exc:
        raise _bad(exc) from exc
    found = await org.by_user(session, user_id)
    return OrgStaffProfileOut(
        person=_person_out(found) if found else None,
        prefill=OrgPrefillOut(name=fill.name, title=fill.title, office=OrgOffice(fill.office)),
    )


@router.post(
    "/people",
    response_model=OrgPersonOut,
    status_code=status.HTTP_201_CREATED,
    summary="Add a face",
)
async def create_person(payload: OrgPersonIn, actor: HRUser, session: Session) -> OrgPersonOut:
    try:
        row = await org.create_person(
            session, actor=actor, data=payload.to_input(), user_id=payload.user_id
        )
    except org.OrgError as exc:
        raise _bad(exc) from exc
    await session.commit()
    await session.refresh(row)
    return _person_out(row)


@router.put(
    "/people/order", status_code=status.HTTP_204_NO_CONTENT, summary="Reorder people inside a team"
)
async def order_people(payload: OrderIn, _hr: HRUser, session: Session) -> Response:
    try:
        await org.order_people(session, payload.ids)
    except org.OrgError as exc:
        raise _bad(exc) from exc
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/people/{person_id}", response_model=OrgPersonOut, summary="Change a face's details")
async def update_person(
    person_id: uuid.UUID, payload: OrgPersonIn, actor: HRUser, session: Session
) -> OrgPersonOut:
    try:
        row = await org.update_person(
            session, await org.person(session, person_id), actor=actor, data=payload.to_input()
        )
    except org.OrgError as exc:
        raise _bad(exc) from exc
    await session.commit()
    await session.refresh(row)
    return _person_out(row)


@router.delete(
    "/people/{person_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Take a face off the chart",
)
async def delete_person(person_id: uuid.UUID, _hr: HRUser, session: Session) -> Response:
    try:
        await org.delete_person(session, await org.person(session, person_id))
    except org.OrgError as exc:
        raise _bad(exc) from exc
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── photos ─────────────────────────────────────────────────────────────


@router.post(
    "/people/{person_id}/photo", response_model=OrgPersonOut, summary="Save a photo and its cut-out"
)
async def set_photo(
    person_id: uuid.UUID,
    actor: HRUser,
    session: Session,
    original: Annotated[UploadFile, File(description="The photo as taken: JPG, PNG or WebP")],
    cutout: Annotated[
        UploadFile, File(description="The cut-out the browser made: 3:4, transparent background")
    ],
) -> OrgPersonOut:
    """Both at once, so a person never has a cut-out of one photo beside the original of another."""
    try:
        row = await org.set_photo(
            session,
            await org.person(session, person_id),
            original=await original.read(org.MAX_ORIGINAL_BYTES + 1),
            cutout=await cutout.read(org.MAX_CUTOUT_BYTES + 1),
            actor=actor,
        )
    except org.OrgError as exc:
        raise _bad(exc) from exc
    await session.commit()
    await session.refresh(row)
    return _person_out(row)


@router.delete("/people/{person_id}/photo", response_model=OrgPersonOut, summary="Remove the photo")
async def clear_photo(person_id: uuid.UUID, actor: HRUser, session: Session) -> OrgPersonOut:
    try:
        row = await org.clear_photo(session, await org.person(session, person_id), actor=actor)
    except org.OrgError as exc:
        raise _bad(exc) from exc
    await session.commit()
    await session.refresh(row)
    return _person_out(row)


@router.get(
    "/people/{person_id}/photo/{kind}",
    summary="The original photo or the cut-out",
    response_class=Response,
)
async def get_photo(
    person_id: uuid.UUID, kind: Literal["original", "cutout"], _hr: HRUser, session: Session
) -> Response:
    image = await org.photo(session, person_id, kind)
    if not image:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No photo")
    # Private: HR's browser may keep it, nothing in between may. The version in the URL busts it.
    return Response(
        image,
        media_type="image/webp",
        headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"},
    )
