"""Who gets each quote in Teams.

The user, 2026-12-22: "build a switch and or a option to add the teams or
specific users to send … or a hybrid option like if i need to see also the
result". Three modes, on Admin > Quote watch:

* ``chosen`` — only the chosen people (people and whole teams). Testing.
* ``owner`` — the person each quote is for: the task's holder, else the
  person whose inbox it came to.
* ``both`` — the person it is for, and the chosen people too.

Everybody who gets a quote gets the same message, in their own one-at-a-time
queue, and may answer its costing question; the first yes makes the draft
and a later one from somebody else is told it exists (costing.py).

The person it is for is never a manager or super user (the user,
2026-12-22: "in the each person list no need of managers or super users in
that team"): the team's own manager (``team_manager`` in it) and anybody
holding the ``manager`` or ``super_admin`` role are not sent their quotes as
the person they are for. They still get them when they are chosen.

Two limits, so a switch never sends old mail to people who were not told:
an owner gets only quotes the watch found after owners were switched on
(``owners_from``), and never a look back's (``backfill``), which goes to the
chosen people only.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy import or_, select

from app.models.role import Role, UserRole
from app.models.team import Team, TeamMembership
from app.models.user import User

CHOSEN: Final = "chosen"
OWNER: Final = "owner"
BOTH: Final = "both"
MODES: Final = (CHOSEN, OWNER, BOTH)

#: The sent ledger's keys: ``quote-watch:<mail id>:<email>`` when the quote
#: went to that person, ``quote-watch-done:<mail id>:<email>`` when they dealt
#: with it. Keys written before 2026-12-22 15:00 carry no email; the
#: ledger row's own ``email`` says whose.
SENT: Final = "quote-watch:"
DONE: Final = "quote-watch-done:"

#: Not sent quotes as the person they are for: the watched team's manager,
#: and managers and super users anywhere.
SKIP_TEAM_ROLES: Final = ("team_manager",)
SKIP_ROLES: Final = ("manager", "super_admin")


@dataclass(frozen=True, slots=True)
class Delivery:
    mode: str
    people: tuple[str, ...]
    teams: tuple[str, ...]
    owners_from: datetime | None

    @property
    def to_owner(self) -> bool:
        return self.mode in (OWNER, BOTH)

    @property
    def to_chosen(self) -> bool:
        return self.mode in (CHOSEN, BOTH)


def _emails(values: Any) -> tuple[str, ...]:
    return tuple(dict.fromkeys(
        str(v).strip().lower() for v in (values or []) if str(v or "").strip()))


def read(config: Any) -> Delivery:
    """The settings row's ``delivery``; an empty one is "only ``send_to``"."""
    raw = dict(getattr(config, "delivery", None) or {})
    mode = raw.get("mode") if raw.get("mode") in MODES else CHOSEN
    people = _emails(raw.get("people"))
    if not raw and getattr(config, "send_to", None):
        people = _emails([config.send_to])
    teams = tuple(dict.fromkeys(str(t).strip() for t in raw.get("teams") or [] if str(t).strip()))
    owners_from = None
    if raw.get("owners_from"):
        try:
            owners_from = datetime.fromisoformat(str(raw["owners_from"]))
        except ValueError:
            owners_from = None
    return Delivery(mode=mode, people=people, teams=teams, owners_from=owners_from)


async def chosen_emails(session: Any, d: Delivery) -> list[str]:
    """The chosen people and the active members of the chosen teams."""
    out = list(d.people)
    if d.teams:
        rows = await session.execute(
            select(User.email)
            .join(TeamMembership, TeamMembership.user_id == User.id)
            .join(Team, Team.id == TeamMembership.team_id)
            .where(Team.slug.in_(d.teams), Team.archived_at.is_(None), User.is_active.is_(True))
            .order_by(User.display_name)
        )
        out += [str(e).lower() for e in rows.scalars().all() if e]
    return list(dict.fromkeys(out))


async def left_out(session: Any, team_slug: str) -> set[str]:
    """Who is never sent a quote as the person it is for: the team's
    manager, and everybody holding the manager or super admin role."""
    team_manager = (
        select(TeamMembership.user_id)
        .join(Team, Team.id == TeamMembership.team_id)
        .join(Role, Role.id == TeamMembership.role_id)
        .where(Team.slug == team_slug, Role.key.in_(SKIP_TEAM_ROLES))
    )
    above = (
        select(UserRole.user_id)
        .join(Role, Role.id == UserRole.role_id)
        .where(Role.key.in_(SKIP_ROLES))
    )
    rows = await session.execute(
        select(User.email).where(or_(User.id.in_(team_manager), User.id.in_(above)))
    )
    return {str(e).lower() for e in rows.scalars().all() if e}


def owner_gets(row: Any, d: Delivery) -> bool:
    """Whether the person the quote is for is sent it."""
    if not d.to_owner or getattr(row, "backfill", False):
        return False
    found = getattr(row, "created_at", None)
    return d.owners_from is None or (found is not None and found >= d.owners_from)


def recipients(row: Any, d: Delivery, *, chosen: list[str], owner: str | None,
               skip: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """Everybody this quote goes to, the person it is for first; the person
    it is for not when they are in ``skip`` (``left_out``)."""
    told = bool(owner and owner.lower() not in skip and owner_gets(row, d))
    out = [owner] if told else []
    if d.to_chosen:
        out += chosen
    return list(dict.fromkeys(e.lower() for e in out if e))


def parse(key: str, email: str | None) -> tuple[str, str, str] | None:
    """A ledger key as ``(sent | done, mail id, email)``."""
    for prefix, kind in ((DONE, "done"), (SENT, "sent")):
        if key.startswith(prefix):
            mail_id, _, who = key[len(prefix):].partition(":")
            who = (who or email or "").lower()
            return (kind, mail_id, who) if mail_id and who else None
    return None


@dataclass(slots=True)
class Sent:
    """What the ledger says: sent to whom, dealt with by whom, and each
    person's newest quote."""

    sent: set[tuple[str, str]]
    done: set[tuple[str, str]]
    last: dict[str, tuple[str, datetime]]

    @classmethod
    def of(cls, rows: list[tuple[str, str | None, datetime]]) -> Sent:
        state = cls(sent=set(), done=set(), last={})
        for key, email, at in rows:
            found = parse(key, email)
            if found is None:
                continue
            kind, mail_id, who = found
            if kind == "done":
                state.done.add((mail_id, who))
                continue
            state.sent.add((mail_id, who))
            if who not in state.last or at > state.last[who][1]:
                state.last[who] = (mail_id, at)
        return state

    def holding(self, email: str, *, since: datetime) -> str | None:
        """The quote this person was shown and has not dealt with yet, while it
        can still hold their next one."""
        last = self.last.get(email)
        if last is None or last[1] < since or (last[0], email) in self.done:
            return None
        return last[0]
