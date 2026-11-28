"""The organisation chart: HR's draft, the checks before it goes out, and publishing.

HR edits teams and people freely; nothing here is public until ``publish``. That
freezes the draft into ``org_publications`` and copies each cut-out it needs
into ``org_published_photos`` under a random key. The website's endpoint
(``app.hr.org_public``) serves only the latest publication, so

* a half-finished edit is never on the website,
* a photo replaced after publishing stays off the website until the next one,
* nothing the website receives says which ERP row it came from.

Photos arrive already cut out. The cut-out is made in the HR user's browser
(the ERP frontend's cut-out tool) and posted here next to the original; this
module checks both are what they claim to be and re-encodes them, which also
drops whatever metadata the camera wrote — a phone photo's GPS position among it.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.hr.staff import office_today, status_of
from app.models.employment import EmployeeExit
from app.models.org import (
    OrgColour,
    OrgOffice,
    OrgPerson,
    OrgPosition,
    OrgPublication,
    OrgPublishedPhoto,
    OrgTeam,
)
from app.models.payroll import PayrollEmployee
from app.models.user import User

#: The largest original accepted, before it is shrunk.
MAX_ORIGINAL_BYTES: Final[int] = 15 * 1_048_576
#: A cut-out is a 900 x 1200 WebP; even a lossless PNG of one is far under this.
MAX_CUTOUT_BYTES: Final[int] = 6 * 1_048_576
#: Originals are kept no larger than this on their long side. Plenty to cut out again from.
ORIGINAL_MAX_SIDE: Final[int] = 2400
CUTOUT_SIZE: Final[tuple[int, int]] = (900, 1200)
#: Refuse anything that decodes to more pixels than this, whatever its file size.
MAX_PIXELS: Final[int] = 40_000_000
MAX_SKILLS: Final[int] = 3
MAX_SKILL_CHARS: Final[int] = 40
MAX_BIO_CHARS: Final[int] = 600
LINKEDIN: Final[re.Pattern[str]] = re.compile(
    r"^https://([a-z]{2,3}\.)?linkedin\.com/[^\s<>\"']{1,250}$", re.I
)

#: The website's office keys. The ERP uses payroll's country codes.
WEBSITE_OFFICE: Final[dict[str, str]] = {OrgOffice.UAE: "ad", OrgOffice.INDIA: "in"}
WEBSITE_LEVEL: Final[dict[str, int]] = {
    OrgPosition.MD: 2,
    OrgPosition.HEAD: 1,
    OrgPosition.MEMBER: 0,
}


class OrgError(Exception):
    """Something HR asked for that the chart cannot do. The message is for HR."""


class NotFoundError(OrgError):
    pass


class NotReadyError(OrgError):
    """Publish refused: the list says why."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__(" ".join(problems))
        self.problems = problems


# ── reading ────────────────────────────────────────────────────────────


async def teams(session: AsyncSession) -> list[OrgTeam]:
    return list(
        (await session.scalars(select(OrgTeam).order_by(OrgTeam.sort_order, OrgTeam.name))).all()
    )


async def people(session: AsyncSession) -> list[OrgPerson]:
    return list(
        (await session.scalars(select(OrgPerson).order_by(OrgPerson.sort_order, OrgPerson.name)))
        .unique()
        .all()
    )


async def team(session: AsyncSession, team_id: uuid.UUID) -> OrgTeam:
    found = await session.get(OrgTeam, team_id)
    if found is None:
        raise NotFoundError("No such team.")
    return found


async def person(session: AsyncSession, person_id: uuid.UUID) -> OrgPerson:
    found = await session.get(OrgPerson, person_id)
    if found is None:
        raise NotFoundError("No such person on the chart.")
    return found


async def by_user(session: AsyncSession, user_id: uuid.UUID) -> OrgPerson | None:
    return (
        (await session.scalars(select(OrgPerson).where(OrgPerson.user_id == user_id)))
        .unique()
        .one_or_none()
    )


@dataclass(frozen=True)
class Prefill:
    name: str
    title: str
    office: str


async def prefill(session: AsyncSession, user_id: uuid.UUID) -> Prefill:
    """What a new face for this member of staff starts with: their name, designation and office."""
    user = await session.get(User, user_id)
    if user is None:
        raise NotFoundError("No such member of staff.")
    pay = (
        await session.scalars(select(PayrollEmployee).where(PayrollEmployee.user_id == user_id))
    ).first()
    return Prefill(
        name=(pay.full_name if pay and pay.full_name else user.display_name) or user.email,
        title=(pay.designation or "") if pay else "",
        office=str(pay.country)
        if pay and str(pay.country) in (OrgOffice.UAE, OrgOffice.INDIA)
        else OrgOffice.UAE,
    )


# ── teams ──────────────────────────────────────────────────────────────


def _team_names(name: str, short_name: str) -> tuple[str, str]:
    name, short_name = name.strip(), short_name.strip()
    if not name:
        raise OrgError("A team needs a name.")
    return name[:80], (short_name or name)[:40]


@dataclass
class TeamInput:
    name: str
    short_name: str = ""
    #: Set for a group inside a department.
    parent_id: uuid.UUID | None = None
    #: A department's country chart, AE or IN. Ignored for a group: it follows its department.
    office: str | None = None
    note: str | None = None


async def _apply_team(session: AsyncSession, row: OrgTeam, data: TeamInput) -> None:
    row.name, row.short_name = _team_names(data.name, data.short_name)
    if data.parent_id is not None:
        if data.parent_id == row.id:
            raise OrgError("A team cannot be inside itself.")
        parent = await team(session, data.parent_id)
        if parent.parent_id is not None:
            raise OrgError("Groups go one level deep: put it inside a department, not a group.")
        if row.id is not None and await session.scalar(
            select(func.count()).select_from(OrgTeam).where(OrgTeam.parent_id == row.id)
        ):
            raise OrgError("This team has groups inside it, so it cannot go inside another.")
    if data.office is not None and data.office not in set(OrgOffice):
        raise OrgError("Office is AE or IN.")
    row.parent_id = data.parent_id
    row.office = None if data.parent_id else data.office
    row.note = " ".join((data.note or "").split())[:200] or None


async def create_team(session: AsyncSession, data: TeamInput) -> OrgTeam:
    last = await session.scalar(select(func.max(OrgTeam.sort_order)))
    row = OrgTeam(sort_order=(last or 0) + 1)
    await _apply_team(session, row, data)
    session.add(row)
    await session.flush()
    return row


async def update_team(session: AsyncSession, row: OrgTeam, data: TeamInput) -> OrgTeam:
    await _apply_team(session, row, data)
    await session.flush()
    return row


async def delete_team(session: AsyncSession, row: OrgTeam) -> None:
    """The team goes; its people stay, without a team, and its groups become departments."""
    await session.execute(update(OrgPerson).where(OrgPerson.team_id == row.id).values(team_id=None))
    await session.execute(update(OrgTeam).where(OrgTeam.parent_id == row.id).values(parent_id=None))
    await session.delete(row)
    await session.flush()


async def order_teams(session: AsyncSession, ids: Sequence[uuid.UUID]) -> None:
    known = {t.id: t for t in await teams(session)}
    if set(ids) != set(known):
        raise OrgError("Send every team, once, in the new order.")
    for index, team_id in enumerate(ids, start=1):
        known[team_id].sort_order = index
    await session.flush()


# ── people ─────────────────────────────────────────────────────────────


@dataclass
class PersonInput:
    name: str
    title: str = ""
    team_id: uuid.UUID | None = None
    position: str = OrgPosition.MEMBER
    office: str = OrgOffice.UAE
    colour: str = OrgColour.BLUE
    bio: str | None = None
    skills: list[str] = field(default_factory=list)
    linkedin_url: str | None = None
    on_website: bool = False
    #: HR confirms the person agreed to be on the public page.
    consent: bool = False


def _skills(raw: Sequence[str]) -> list[str]:
    out: list[str] = []
    for skill in raw:
        text = " ".join(str(skill).split())[:MAX_SKILL_CHARS]
        if text and text.lower() not in (s.lower() for s in out):
            out.append(text)
    if len(out) > MAX_SKILLS:
        raise OrgError(f"At most {MAX_SKILLS} skills, please.")
    return out


async def _apply(session: AsyncSession, row: OrgPerson, data: PersonInput, actor: User) -> None:
    name = " ".join(data.name.split())
    if not name:
        raise OrgError("A person needs a name.")
    if data.position not in set(OrgPosition):
        raise OrgError("Position is md, head or member.")
    if data.office not in set(OrgOffice):
        raise OrgError("Office is AE or IN.")
    if data.colour not in set(OrgColour):
        raise OrgError("Colour is pink or blue.")
    bio = (data.bio or "").strip() or None
    if bio and len(bio) > MAX_BIO_CHARS:
        raise OrgError(f"Keep the bio under {MAX_BIO_CHARS} characters.")
    linkedin = (data.linkedin_url or "").strip() or None
    if linkedin and not LINKEDIN.match(linkedin):
        raise OrgError("The LinkedIn link should start with https://www.linkedin.com/")
    if data.team_id is not None:
        await team(session, data.team_id)
    if data.team_id != row.team_id or row.id is None:
        # A move to another team goes to the end of it.
        last = await session.scalar(
            select(func.max(OrgPerson.sort_order)).where(OrgPerson.team_id == data.team_id)
        )
        row.sort_order = (last or 0) + 1
    row.name = name[:120]
    row.title = " ".join(data.title.split())[:120]
    row.team_id = data.team_id
    row.position = data.position
    row.office = data.office
    row.colour = data.colour
    row.bio = bio
    row.skills = _skills(data.skills)
    row.linkedin_url = linkedin
    row.on_website = data.on_website
    if data.consent and row.consent_at is None:
        row.consent_at, row.consent_by_id = datetime.now(UTC), actor.id
    elif not data.consent:
        row.consent_at, row.consent_by_id = None, None
    row.updated_by_id = actor.id


async def create_person(
    session: AsyncSession, *, actor: User, data: PersonInput, user_id: uuid.UUID | None = None
) -> OrgPerson:
    if user_id is not None:
        if await session.get(User, user_id) is None:
            raise NotFoundError("No such member of staff.")
        if await by_user(session, user_id) is not None:
            raise OrgError("This member of staff is already on the chart.")
    row = OrgPerson(user_id=user_id, created_by_id=actor.id)
    await _apply(session, row, data, actor)
    session.add(row)
    await session.flush()
    return row


async def update_person(
    session: AsyncSession, row: OrgPerson, *, actor: User, data: PersonInput
) -> OrgPerson:
    await _apply(session, row, data, actor)
    await session.flush()
    return row


async def order_people(session: AsyncSession, ids: Sequence[uuid.UUID]) -> None:
    """A new order for some people, usually one team's. Others keep theirs."""
    rows = {p.id: p for p in await people(session)}
    if any(i not in rows for i in ids) or len(set(ids)) != len(ids):
        raise OrgError("Send each person once.")
    for index, person_id in enumerate(ids, start=1):
        rows[person_id].sort_order = index
    await session.flush()


async def delete_person(session: AsyncSession, row: OrgPerson) -> None:
    await session.delete(row)
    await session.flush()


# ── photos ─────────────────────────────────────────────────────────────


def _open(raw: bytes) -> Image.Image:
    try:
        image = Image.open(io.BytesIO(raw))
        if image.width * image.height > MAX_PIXELS:
            raise OrgError("That image is too large. Please use one under 40 megapixels.")
        image.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise OrgError("That file is not an image we can read (use JPG, PNG or WebP).") from exc
    return image


def normalise_original(raw: bytes) -> bytes:
    """The photo as uploaded, upright, at most 2400 px, as WebP with no metadata."""
    if not raw:
        raise OrgError("The photo is empty.")
    if len(raw) > MAX_ORIGINAL_BYTES:
        raise OrgError(f"The photo is too big. The limit is {MAX_ORIGINAL_BYTES // 1_048_576}MB.")
    image = ImageOps.exif_transpose(_open(raw))
    image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
    image.thumbnail((ORIGINAL_MAX_SIDE, ORIGINAL_MAX_SIDE), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    image.save(out, "WEBP", quality=90, method=4)
    return out.getvalue()


def normalise_cutout(raw: bytes) -> bytes:
    """The cut-out: must have a transparent background and be 3:4. Stored as 900 x 1200 WebP."""
    if not raw:
        raise OrgError("The cut-out is empty.")
    if len(raw) > MAX_CUTOUT_BYTES:
        raise OrgError("The cut-out is too big.")
    image = _open(raw)
    if "A" not in image.getbands() and "transparency" not in image.info:
        raise OrgError("The cut-out needs a transparent background (PNG or WebP).")
    image = image.convert("RGBA")
    ratio = image.width / image.height
    if abs(ratio - 0.75) > 0.02:
        raise OrgError("The cut-out should be 3:4 (for example 900 x 1200).")
    if image.getchannel("A").getextrema()[1] == 0:
        raise OrgError("The cut-out is completely transparent.")
    if image.size != CUTOUT_SIZE:
        image = image.resize(CUTOUT_SIZE, Image.Resampling.LANCZOS)
    out = io.BytesIO()
    image.save(out, "WEBP", quality=90, method=4)
    return out.getvalue()


async def set_photo(
    session: AsyncSession, row: OrgPerson, *, original: bytes, cutout: bytes, actor: User
) -> OrgPerson:
    row.photo_original = normalise_original(original)
    row.photo_cutout = normalise_cutout(cutout)
    row.photo_version += 1
    row.photo_updated_at = datetime.now(UTC)
    row.updated_by_id = actor.id
    await session.flush()
    return row


async def clear_photo(session: AsyncSession, row: OrgPerson, *, actor: User) -> OrgPerson:
    row.photo_original = None
    row.photo_cutout = None
    row.photo_version += 1
    row.photo_updated_at = None
    row.updated_by_id = actor.id
    await session.flush()
    return row


async def photo(session: AsyncSession, person_id: uuid.UUID, kind: str) -> bytes | None:
    column = OrgPerson.photo_original if kind == "original" else OrgPerson.photo_cutout
    return await session.scalar(select(column).where(OrgPerson.id == person_id))


# ── the checks, and publishing ─────────────────────────────────────────


@dataclass
class Review:
    """What Publish would put out, and anything in the way."""

    teams: list[OrgTeam]
    people: list[OrgPerson]
    problems: list[str]
    warnings: list[str]


async def _leavers(session: AsyncSession, rows: Sequence[OrgPerson]) -> set[uuid.UUID]:
    """Chart rows whose member of staff has left, or whose account is switched off."""
    linked = [p for p in rows if p.user_id is not None and p.user is not None]
    if not linked:
        return set()
    exits = {
        e.user_id: e
        for e in (
            await session.scalars(
                select(EmployeeExit).where(EmployeeExit.user_id.in_([p.user_id for p in linked]))
            )
        ).all()
    }
    today = office_today()
    return {
        p.id
        for p in linked
        if status_of(p.user, exits.get(p.user_id), today) in ("left", "inactive")  # type: ignore[arg-type]
    }


async def review(session: AsyncSession) -> Review:
    all_teams = await teams(session)
    all_people = await people(session)
    gone = await _leavers(session, all_people)
    problems: list[str] = []
    warnings: list[str] = []

    included: list[OrgPerson] = []
    for p in all_people:
        if not p.on_website:
            continue
        if p.id in gone:
            warnings.append(f"{p.name} has left Hamdaz, so they are left off the page.")
            continue
        included.append(p)
    if not included:
        problems.append("Nobody is marked to show on the website yet.")

    mds = [p for p in included if p.position == OrgPosition.MD]
    if not mds and included:
        problems.append(
            "Choose who heads the company (the CEO): one person at the top, shown on the website."
        )
    elif len(mds) > 1:
        problems.append(
            "Only one person can head the company on the page: "
            + ", ".join(p.name for p in mds)
            + "."
        )
    for p in included:
        if p.position != OrgPosition.MD and p.team_id is None:
            problems.append(f"{p.name} has no team.")
        if not p.title:
            warnings.append(f"{p.name} has no title.")
        if not p.has_photo:
            warnings.append(f"{p.name} has no photo yet; the page will show their initials.")

    # A team shows when someone on the page is in it, or in one of its groups. A department
    # needs at least one head of its own (Sales has two); a group's lead is optional.
    by_id = {t.id: t for t in all_teams}
    shown: set[uuid.UUID] = set()
    for p in included:
        t = by_id.get(p.team_id) if p.team_id and p.position != OrgPosition.MD else None
        if t is not None:
            shown.add(t.id)
            if t.parent_id:
                shown.add(t.parent_id)
    shown_teams: list[OrgTeam] = []
    for d in all_teams:
        if d.parent_id is not None or d.id not in shown:
            continue
        if not any(p.team_id == d.id and p.position == OrgPosition.HEAD for p in included):
            problems.append(f"{d.name} has people on the page but no head.")
        shown_teams.append(d)
        shown_teams += [g for g in all_teams if g.parent_id == d.id and g.id in shown]

    team_index = {t.id: i for i, t in enumerate(shown_teams)}

    def order(p: OrgPerson) -> tuple[int, int, int, int, str]:
        # The MD first, then team by team: each head before their people.
        return (
            0 if p.position == OrgPosition.MD else 1,
            team_index.get(p.team_id, -1) if p.team_id else -1,
            0 if p.position == OrgPosition.HEAD else 1,
            p.sort_order,
            p.name,
        )

    return Review(
        teams=shown_teams, people=sorted(included, key=order), problems=problems, warnings=warnings
    )


def _signature(r: Review) -> str:
    """A hash of everything the page would show, so a changed draft can be noticed."""
    body = {
        "teams": [
            [str(t.id), t.name, t.short_name, str(t.parent_id), t.office, t.note] for t in r.teams
        ],
        "people": [
            [
                str(p.id),
                p.name,
                p.title,
                str(p.team_id),
                p.position,
                p.office,
                p.colour,
                p.bio,
                p.skills,
                p.linkedin_url,
                p.photo_version if p.has_photo else 0,
            ]
            for p in r.people
        ],
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


async def latest(session: AsyncSession) -> OrgPublication | None:
    return (
        await session.scalars(
            select(OrgPublication).order_by(OrgPublication.version.desc()).limit(1)
        )
    ).first()


async def has_changes(session: AsyncSession, r: Review) -> bool:
    last = await latest(session)
    return last is None or last.signature != _signature(r)


async def publish(session: AsyncSession, *, actor: User) -> OrgPublication:
    r = await review(session)
    if r.problems:
        raise NotReadyError(r.problems)

    # The photos: reuse the key this exact photo was published under, or copy it under a new one.
    existing = {
        (row.person_id, row.photo_version): row.key
        for row in (await session.scalars(select(OrgPublishedPhoto))).all()
    }
    keys: dict[uuid.UUID, str] = {}
    for p in r.people:
        if not p.has_photo:
            continue
        key = existing.get((p.id, p.photo_version))
        if key is None:
            image = await session.scalar(select(OrgPerson.photo_cutout).where(OrgPerson.id == p.id))
            if not image:
                continue
            key = secrets.token_urlsafe(18)
            session.add(
                OrgPublishedPhoto(
                    key=key, person_id=p.id, photo_version=p.photo_version, image=image
                )
            )
        keys[p.id] = key

    team_key = {t.id: f"t{i}" for i, t in enumerate(r.teams, start=1)}
    by_id = {t.id: t for t in r.teams}
    version = (await session.scalar(select(func.max(OrgPublication.version))) or 0) + 1
    snapshot: dict[str, Any] = {
        "version": version,
        "teams": [_team_view(t, team_key, by_id) for t in r.teams],
        "people": [
            {
                "key": f"p{i}",
                "name": p.name,
                "title": p.title,
                "team": None if p.position == OrgPosition.MD else team_key.get(p.team_id),  # type: ignore[arg-type]
                "level": WEBSITE_LEVEL[p.position],
                "office": WEBSITE_OFFICE[p.office],
                "colour": p.colour,
                "bio": p.bio or "",
                "skills": list(p.skills or []),
                "linkedin": p.linkedin_url,
                "photo": keys.get(p.id),
            }
            for i, p in enumerate(r.people, start=1)
        ],
    }
    row = OrgPublication(
        version=version, snapshot=snapshot, signature=_signature(r), published_by_id=actor.id
    )
    session.add(row)
    await session.flush()
    # Photos nothing points at any more: the previous publication's replaced ones.
    await session.execute(
        delete(OrgPublishedPhoto).where(OrgPublishedPhoto.key.not_in(list(keys.values()) or [""]))
    )
    await session.flush()
    snapshot["published_at"] = row.published_at.isoformat()
    row.snapshot = dict(snapshot)
    await session.flush()
    return row


def _team_view(
    t: OrgTeam, key: dict[uuid.UUID, str], by_id: dict[uuid.UUID, OrgTeam]
) -> dict[str, Any]:
    """A team as the website gets it: a group names its department, and takes its country."""
    dept = by_id.get(t.parent_id, t) if t.parent_id else t
    return {
        "key": key[t.id],
        "name": t.name,
        "short": t.short_name,
        "parent": key.get(t.parent_id) if t.parent_id else None,
        "office": WEBSITE_OFFICE.get(dept.office) if dept.office else None,
        "note": t.note,
    }


def public_view(row: OrgPublication | None, *, base: str) -> dict[str, Any]:
    """The latest publication as the website reads it: photo keys become URLs."""
    if row is None:
        return {"version": 0, "published_at": None, "teams": [], "people": []}
    snap = dict(row.snapshot)
    snap["people"] = [
        {
            **p,
            "photo": f"{base}/careers/people/photos/{p['photo']}.webp" if p.get("photo") else None,
        }
        for p in snap.get("people", [])
    ]
    return snap


async def published_photo(session: AsyncSession, key: str) -> bytes | None:
    return await session.scalar(select(OrgPublishedPhoto.image).where(OrgPublishedPhoto.key == key))
