"""The projects as one report: project by project, section by section.

The form is the management report of 29 December 2026. A project is a list of
sections, each with the days work landed on it and what was built, improved and
fixed there in a few words; what is still to do stands under "Next".

**Nothing here is a second record of the work.** A section is a milestone, a
line is a finished task and "Next" is the open tasks, so finishing a task on
the board writes the report and nobody fills in the same thing twice.

The query reads columns rather than whole tasks on purpose: a year of work is
thousands of lines, and none of them needs its milestone, its assignee or its
project loaded beside it.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.project import (
    OPEN_TASK_STATUSES,
    Project,
    ProjectMilestone,
    ProjectStatus,
    ProjectTask,
    TaskStatus,
    WorkKind,
)
from app.models.user import User
from app.projects.access import Viewer, may_log, may_manage
from app.projects.service import ProjectError, _log, _next_position, visible

#: Where finished work goes when nobody put it in a section.
UNPLACED = "Other work"

#: The most months the strip beside a project's name can show and still be read.
MAX_MONTHS = 12

STATUS_LABELS = {
    ProjectStatus.PLANNED: "Planned",
    ProjectStatus.ACTIVE: "Active",
    ProjectStatus.ON_HOLD: "On hold",
    ProjectStatus.DONE: "Delivered",
    ProjectStatus.CANCELLED: "Stopped",
}


@dataclass(frozen=True, slots=True)
class Line:
    """One task, in the few columns the report needs."""

    id: uuid.UUID
    project_id: uuid.UUID
    milestone_id: uuid.UUID | None
    position: int
    title: str
    kind: str
    status: str
    done_at: datetime | None
    due_on: date | None = None
    waiting_for: str | None = None
    who: str | None = None
    assignee_id: uuid.UUID | None = None
    created_by_id: uuid.UUID | None = None

    @property
    def done_on(self) -> date | None:
        return self.done_at.astimezone(UTC).date() if self.done_at else None


@dataclass(slots=True)
class Section:
    id: uuid.UUID | None
    name: str
    lines: list[Line] = field(default_factory=list)

    @property
    def days(self) -> list[date]:
        return sorted({line.done_on for line in self.lines if line.done_on})


@dataclass(slots=True)
class Sheet:
    """One project, as its tab shows it."""

    project: Project
    sections: list[Section]
    next: list[Line]
    months: dict[str, int]

    @property
    def state(self) -> str:
        """The team's own word for where it stands, or the plain status."""
        said = str((self.project.extra or {}).get("stage") or "").strip()
        return said or STATUS_LABELS.get(self.project.status, self.project.status)


def month_key(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def months_between(since: date, until: date) -> list[str]:
    """Every month the period touches, oldest first, the last twelve at most."""
    out, year, month = [], since.year, since.month
    while (year, month) <= (until.year, until.month):
        out.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return out[-MAX_MONTHS:]


_KIND_ORDER = {WorkKind.BUILT: 0, WorkKind.IMPROVED: 1, WorkKind.FIXED: 2}


def sheet(project: Project, milestones: Sequence[ProjectMilestone], lines: Iterable[Line],
          since: date, until: date) -> Sheet:
    """One project's sheet out of its rows. Pure, so the rules can be tested."""
    sections = {m.id: Section(m.id, m.name) for m in sorted(milestones, key=lambda m: m.position)}
    loose = Section(None, UNPLACED)
    todo: list[Line] = []
    months: Counter[str] = Counter()
    for line in lines:
        if line.status in OPEN_TASK_STATUSES:
            todo.append(line)
        elif line.status == TaskStatus.DONE and line.done_on and since <= line.done_on <= until:
            sections.get(line.milestone_id, loose).lines.append(line)
            months[month_key(line.done_on)] += 1
    kept = [s for s in (*sections.values(), loose) if s.lines]
    for section in kept:
        section.lines.sort(key=lambda x: (_KIND_ORDER.get(x.kind, 0), x.done_on, x.position))
    todo.sort(key=lambda x: (x.due_on or date.max, x.position))
    return Sheet(project, kept, todo, dict(months))


def in_order(projects: Iterable[Project]) -> list[Project]:
    """The team's own order where it set one, then the oldest first."""
    def key(project: Project) -> tuple:
        place = (project.extra or {}).get("order")
        first = place if isinstance(place, int) else 10_000
        return first, project.start_on or date.max, project.name.lower()
    return sorted(projects, key=key)


async def sheets(session: AsyncSession, viewer: Viewer, *, since: date, until: date,
                 team_id: uuid.UUID | None = None,
                 project_id: uuid.UUID | None = None) -> list[Sheet]:
    """Every project this person may read, as sheets, in one pass."""
    query = visible(select(Project), viewer)
    if project_id is not None:
        query = query.where(Project.id == project_id)
    else:
        query = query.where(Project.archived_at.is_(None),
                            Project.status != ProjectStatus.CANCELLED)
    if team_id is not None:
        query = query.where(Project.team_id == team_id)
    projects = in_order((await session.scalars(query)).unique().all())
    if not projects:
        return []

    lower = datetime.combine(since, time.min, tzinfo=UTC)
    upper = datetime.combine(until + timedelta(days=1), time.min, tzinfo=UTC)
    rows = await session.execute(
        select(
            ProjectTask.id, ProjectTask.project_id, ProjectTask.milestone_id,
            ProjectTask.position, ProjectTask.title, ProjectTask.kind, ProjectTask.status,
            ProjectTask.done_at, ProjectTask.due_on, ProjectTask.blocked_reason,
            User.display_name, ProjectTask.assignee_id, ProjectTask.created_by_id,
        )
        .outerjoin(User, User.id == ProjectTask.assignee_id)
        .where(
            ProjectTask.project_id.in_([p.id for p in projects]),
            or_(
                ProjectTask.status.in_(OPEN_TASK_STATUSES),
                and_(ProjectTask.status == TaskStatus.DONE, ProjectTask.done_at >= lower,
                     ProjectTask.done_at < upper),
            ),
        )
        .order_by(ProjectTask.position)
    )
    by_project: dict[uuid.UUID, list[Line]] = {}
    for row in rows:
        by_project.setdefault(row[1], []).append(Line(*row))
    return [sheet(p, p.milestones, by_project.get(p.id, ()), since, until) for p in projects]


# ── writing a line down ────────────────────────────────────────────────


def may_change(project: Project, *, created_by_id: uuid.UUID | None, viewer: Viewer) -> bool:
    """Whoever runs the project, or the person who wrote the line."""
    return may_manage(project, viewer) or (
        may_log(project, viewer) and created_by_id == viewer.user_id
    )


def _noon(day: date) -> datetime:
    """Noon, so the day is the same day in Abu Dhabi and in Kerala."""
    return datetime.combine(day, time(12), tzinfo=UTC)


def _checked_day(day: date | None) -> date:
    today = datetime.now(UTC).date()
    if day is None:
        return today
    # A day of grace: it is already tomorrow in Kerala before it is in UTC.
    if day > today + timedelta(days=1):
        raise ProjectError("The day the work was done cannot be in the future.")
    return day


async def section_named(session: AsyncSession, project: Project, name: str) -> ProjectMilestone:
    """The section of that name, made when the project has none like it."""
    name = " ".join(name.split())
    if not name:
        raise ProjectError("Say which section it belongs to.")
    for milestone in project.milestones:
        if milestone.name.strip().lower() == name.lower():
            return milestone
    made = ProjectMilestone(
        project_id=project.id, name=name,
        position=max((m.position for m in project.milestones), default=-1) + 1,
    )
    session.add(made)
    await session.flush()
    return made


async def add_work(session: AsyncSession, project: Project, *, actor: User, viewer: Viewer,
                   section: str, kind: str, items: Sequence[str],
                   done_on: date | None = None) -> int:
    """Write down work that is finished, or, for ``next``, work still to do.

    The person is put on the line only when they are on the project already:
    writing a line down must not quietly make somebody a member.
    """
    said = [" ".join(item.split()) for item in items]
    said = [item for item in said if item]
    if not said:
        raise ProjectError("Write at least one line.")
    ahead = kind == "next"
    day = None if ahead else _checked_day(done_on)
    milestone = await section_named(session, project, section) if section.strip() else None
    if milestone is None and not ahead:
        raise ProjectError("Say which section it belongs to.")
    position = await _next_position(session, project.id)
    holder = actor.id if project.id in viewer.member_of and not ahead else None
    for offset, title in enumerate(said):
        task = ProjectTask(
            project_id=project.id, milestone_id=milestone.id if milestone else None,
            position=position + offset, title=title,
            kind=WorkKind.BUILT if ahead else kind,
            status=TaskStatus.NOT_STARTED if ahead else TaskStatus.DONE,
            percent_complete=0 if ahead else 100,
            done_at=None if ahead else _noon(day), assignee_id=holder, created_by_id=actor.id,
        )
        session.add(task)
        if not ahead:
            await session.flush()
            _log(session, project, kind="task", actor=actor, subject=title, task_id=task.id,
                 percent_before=0, percent_after=100, status_before=TaskStatus.NOT_STARTED,
                 status_after=TaskStatus.DONE)
    await session.flush()
    return len(said)


async def change_work(session: AsyncSession, project: Project, task: ProjectTask, *,
                      actor: User, changes: dict) -> None:
    """Correct a line, or finish one that stood under Next."""
    if changes.get("title") is not None:
        title = " ".join(changes["title"].split())
        if not title:
            raise ProjectError("Write what was done.")
        task.title = title
    if changes.get("section"):
        task.milestone_id = (await section_named(session, project, changes["section"])).id
    if changes.get("kind"):
        task.kind = changes["kind"]
    if changes.get("done") and task.status != TaskStatus.DONE:
        before = task.status, task.percent_complete
        task.status, task.percent_complete = TaskStatus.DONE, 100
        task.done_at = _noon(_checked_day(changes.get("done_on")))
        _log(session, project, kind="task", actor=actor, subject=task.title, task_id=task.id,
             percent_before=before[1], percent_after=100, status_before=before[0],
             status_after=TaskStatus.DONE)
    elif changes.get("done_on") and task.status == TaskStatus.DONE:
        task.done_at = _noon(_checked_day(changes["done_on"]))
    await session.flush()
