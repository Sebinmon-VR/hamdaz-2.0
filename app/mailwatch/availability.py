"""Whether the person who had a tender can take it back today.

A stage change, a match found, a negotiation or an order comes back to
whoever had the tender before. That is right while they are here, and wrong
the moment they are not: a task handed to somebody serving notice, switched
off, or on leave sits with nobody. So before anything is handed back, the
person is checked here, and the reason they can't take it is said in words
the card and the task can carry ("Serving notice, last working day 30 Nov
2026").

Read live, like the labels: from the HR exit record, the account, the labels
that take somebody out of the team's rotation, and approved leave on the
office's day.
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assignment import service as policy_service
from app.hr.staff import office_today
from app.labels.service import effective_labels, leaving_reasons, on_leave_today
from app.models.labels import LabelSource
from app.models.team import Team
from app.models.user import User


async def away_reasons(
    session: AsyncSession, user_ids: list, *, on: date | None = None
) -> dict:
    """:func:`away_reason` for several people at once, by user id: three
    queries for a whole team rather than three each. Only the away are in it."""
    ids = list(dict.fromkeys(user_ids))
    if not ids:
        return {}
    day = on or office_today()
    out = dict(await on_leave_today(session, ids, on=day))
    off = (await session.scalars(
        select(User.id).where(User.id.in_(ids), User.is_active.is_(False)))).all()
    out.update({uid: "Account switched off" for uid in off})
    out.update(await leaving_reasons(session, ids, on=day))
    return out


async def out_of_rotation(session: AsyncSession, user: User, team: Team) -> str | None:
    """Why ``team``'s rotation gives this person no work at all, or ``None``.

    Somebody an admin took out by hand — the 'excluded-from-rotation' label,
    or any label the team's policy excludes or gives no capacity. That is how
    a person who has moved on is usually marked, with no exit recorded and the
    account still on; the rotation skipped them and a tender that came back
    to "whoever had it" did not. Labels given by hand only: leave and notice
    are answered with their dates in :func:`away_reason`, and a new joiner
    who worked on a tender still knows it.
    """
    policy = await policy_service.for_team(session, team.id)
    held = await effective_labels(
        session, [user], team_id=team.id, new_joiner_days=policy.new_joiner_days,
        new_joiner_from_first_seen=policy.new_joiner_from_first_seen,
    )
    keys = {
        label.key for label in held.get(user.id, []) if label.source == LabelSource.MANUAL
    }
    if policy_service.is_excluded(policy, keys) is None:
        return None
    return f"Taken out of the {team.name} rotation"


async def away_reason(
    session: AsyncSession,
    email: str | None,
    *,
    on: date | None = None,
    team: Team | None = None,
) -> str | None:
    """Why ``email`` can't take work today, or ``None`` when they can.

    With ``team``, somebody its rotation gives no work can't either
    (:func:`out_of_rotation`) — asked when a tender is handed back, not when
    a person is only being written to.

    Somebody this app has no account for is not refused: a name on an old
    Proposals row may be spelled differently here, and handing their tender
    to the rotation on a spelling would be worse than the gap it closes.
    """
    address = (email or "").strip().lower()
    if not address:
        return None
    user = await session.scalar(select(User).where(func.lower(User.email) == address))
    if user is None:
        return None
    day = on or office_today()
    leaving = await leaving_reasons(session, [user.id], on=day)
    if user.id in leaving:
        return leaving[user.id]
    if not user.is_active:
        return "Account switched off"
    if team is not None and (out := await out_of_rotation(session, user, team)):
        return out
    away = await on_leave_today(session, [user.id], on=day)
    if user.id in away:
        return away[user.id]
    return None
