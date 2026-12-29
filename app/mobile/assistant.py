"""The assistant in the phone app: IT Support's brain, without Teams.

The user, 2026-12-28: "include the ai assistant in it for the users who have
the ms account". It is the brain IT Support already has (``itsupport.brain``):
the same providers, the same ERP access **as the person** (what they can't
open in the app it can't read for them; finance and payroll are off), and the
switches of the same settings page. What differs is here:

* **Who.** Anyone signed in to Hamdaz. An employee ID and PIN opens attendance
  only and never gets a Hamdaz sign-in (``auth.phone``), so it can't reach this.
* **Changes wait for a tap.** On a phone every change is put to them with Yes
  and No, also one they asked for in so many words: a dictated number is easily
  a wrong one. The steps are kept on the message, so the yes may come minutes
  later, or reach another server process, and is taken once.
* **An answer isn't lost.** Sending returns at once; the answer is written in
  the background onto its own message, which the phone reads until it is done.
* **Left out**, as they need the Teams chat: files sent in a chat, the PDF
  card, the supplier search that posts as it goes, messages to colleagues.

The conversation is the person's own, kept ``KEPT_DAYS`` days or until they
clear it. Changes and model spend go to IT Support's activity log, as from
Teams, without what was said.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx
from fastapi import FastAPI
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.model import AgentModel
from app.attendance import rules as attendance_rules
from app.attendance import service as attendance_service
from app.comparison.extraction import QuoteExtractor
from app.core.config import Settings
from app.core.llm import TextModel
from app.enquiries.claude import ClaudeEnquiry, cost_of
from app.itsupport import activity, features, smalltalk, talk, tasklist, when, work
from app.itsupport import brain as brain_mod
from app.itsupport import links as app_links
from app.itsupport import lookups as lookups_mod
from app.itsupport import settings as settings_mod
from app.itsupport.brain import Brain, Person, Plan, Step, Turn
from app.itsupport.erp import ERP, Answer, access_for
from app.mobile import voice
from app.models.app_assistant import AppAssistantMessage as Message
from app.models.team import Team, TeamMembership
from app.models.user import User

logger = logging.getLogger("hamdaz.mobile")

#: Its switch on the IT Support page.
FEATURE: Final = "phone_assistant"
#: How long a conversation is kept.
KEPT_DAYS: Final = 30
#: An answer is given up after this long; one still "working" well past it was
#: cut off (the server restarted) and is closed so they can ask again.
ANSWER_SECONDS: Final = 170.0
CUT_OFF: Final = timedelta(seconds=ANSWER_SECONDS + 30)
#: A yes counts this long after the question.
YES_WITHIN: Final = timedelta(minutes=30)
#: The model sees the conversation going on now: back to a silence this long,
#: at most this many messages.
SILENCE: Final = timedelta(hours=2)
REMEMBERED: Final = 20
#: Teams whose tasks are read for someone who oversees them.
MAX_TEAMS: Final = 3
#: Rows of a task list on the phone.
MAX_ROWS: Final = 40

#: The brain's tools that make sense without a Teams chat.
_KEPT: Final = frozenset({"erp_routes", "erp_read", "erp_how", "erp_change", "team_tasks"})
_LEFT_OUT: Final = frozenset({"file_to_task"})
#: What the phone shows while a tool runs.
_DOING: Final = {
    "erp_read": "Looking it up", "erp_change": "Getting it ready",
    "team_tasks": "Reading the team's tasks",
    "update_task": "Getting it ready", "find_tender": "Finding the tender",
    "task_files": "Finding the files", "search_bids": "Searching past bids",
    "past_prices": "Checking past prices", "convert_currency": "Converting",
    "customer_pos": "Checking customer POs", "erp_guide": "Checking how it's done",
}

#: How hard Claude thinks over one: someone is waiting with a phone in their hand
#: (tried 2026-12-28: up to 20 s for a plain question at IT Support's "high").
EFFORT: Final = "medium"
#: Said aloud, a silence is longer than it is on a screen.
EFFORT_ALOUD: Final = "low"

#: A step's own words are read by a person: no ids in them.
_UUID: Final = re.compile(r"\s*\(?\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b\)?", re.I)
#: "{{1.id}}": an earlier step's reply.
_EARLIER: Final = re.compile(r"\{\{(\d+)\.[\w.]+\}\}")

#: The whole message is a yes. "ok but make it 20%" is not.
_YES: Final = re.compile(
    r"\s*(?:(?:yes|yeah|yep|yup|sure|ok|okay|please|pls|go\s+ahead|do\s+it|confirm)[\s.,!]*){1,3}",
    re.IGNORECASE)
_NO: Final = re.compile(r"\s*(?:no|nope|cancel|stop|don'?t|leave\s+it)[\s.,!]*(?:thanks?)?[\s.,!]*",
                        re.IGNORECASE)

SYSTEM: Final = """\
You are the assistant in Hamdaz's phone app. You help one signed-in member of staff with their
work, and you can read the company's ERP for them, as them, through your tools: what they can see
in the web app you can look up, nothing more.

How you write:
- It is read on a phone: answer first, in one to three short sentences, plain words. A list only
  when they asked for one, a line each, starting with "- ".
- No headings, no tables, no "As an AI", no offers at the end. Reply in their language. You are an
  AI assistant; say so if asked.
- Links as [short label](url), only to the pages named here or given by a tool. Never a bare
  address. The app opens its own page for them where it has one.
- They type or dictate fast. Read what they mean. If two readings lead to different results, ask
  one short question naming the choices.

Being right:
- Look it up rather than guess, every time: numbers, names, dates and ids exactly as the ERP has
  them. What an earlier message here said was true then; read again for anything about now. Their
  own tasks and check-ins given below were read a moment ago: answer from them when they are enough.
- In ERP results every date has a "<field>_said" beside it in UAE and India time: use those words,
  never convert a time yourself. A bid's closing date is its BCD. A task marked "BCD not set yet"
  is not due at the time it shows.
- If something can't be read or isn't there, say that plainly.
- Access is per module, listed below. For something outside it say they don't have it, and that
  their manager or an admin can give it.
- Finance, accounts and payroll are never answered here, whoever asks, so don't send them to ask
  for access: say you don't handle it, and that the Work page has it for those who may see it.
- Their own check-ins are given below. Checking in or out is done on the Today page, never by you.

Tools:
- erp_routes with a module lists its routes; erp_read reads one; erp_how gives a route's
  parameters and body.
- A tender by number or name: find_tender. Past bids: search_bids. Who sold us something, at what
  price, a supplier's contact: past_prices, with only the names in it. A task's files: task_files,
  and give them as links. Currency: convert_currency. How to do something in the ERP: erp_guide.
- For someone who oversees a team, any list of the team's tasks: team_tasks. The app shows the
  list itself under your words, so write one short line and don't repeat the rows.
- Their own leave: erp_read /leave/requests/me or /leave/summary/me. Who is off: erp_read
  /leave/calendar. Costings waiting for approval: erp_read
  /quote-requests/queue; approving is done on its page,
  [Quotes to approve]({app}/quote-requests/queue).
- A tool that isn't there is switched off.

Changing something:
- erp_change (or update_task for the status of their own task) never makes the change: the app
  shows them what you added with Yes and No, and it is made on their Yes. So call it for every step
  as soon as you have what it needs, and say in one short line what will change, with the figures
  or dates. Don't ask "shall I?" and never say it is done. Its "what" is read by them above the
  buttons: under fifteen words, the thing by name and what it becomes, no ids.
- What an earlier message here put to them and they said yes to has been made: the app's "Done"
  is true. Never take it back or ask again.
- "The zebra one is submitted", "1952 on hold, waiting for price": that is an update of their own
  task, so update_task, not a list of their tasks. Without update_task, say it is done on the
  tasks page.
- If a detail it needs is missing and can't be looked up, ask for that one thing instead.
- Call erp_how first unless the route is written here. ids and handles exactly as read. A later
  step can use an earlier one's reply: {{{{1.id}}}}.
- Leave, when the context says it can be asked for here: POST /leave/requests with leave_type
  (annual, sick, emergency, unpaid or casual), start_date, end_date (2026-12-31), half_day (null,
  "morning" or "afternoon"), reason. Otherwise give the page for it.
- A costing (quote request): find it with erp_read /quote-requests/mine, or /quote-requests with
  limit=100 for all they may see, and read it with /quote-requests/<id>. Change it with POST
  /quote-requests/<id>/changes, naming only what changes: {{"margin_percent": 15,
  "charges": [{{"action": "add", "label": "Delivery", "amount": 500, "currency": "AED",
  "stage": "destination"}}], "lines": [{{"action": "update", "line": 2, "quantity": 20}}]}}. The
  other actions are update, off and remove for a charge; add and remove for a line. A margin m
  makes the price cost / (1 - m). Never the whole-costing edit.
- Deleting, approving, sending for approval and anything that mails somebody is done in the app:
  say so, with the link.

Pages: {app}/quote-requests/<id> a costing, {app}/quote-requests/queue costings to approve,
{app}/quote-requests/new?task=<task id> make a task's costing, {app}/proposals/my-tasks their
tasks, {app}/suppliers the supplier library, {app}/leave their leave, {app}/leave/request ask for
leave, {app}/directory people, {app}/projects projects, {app}/teams/<handle>/proposals a team's
tasks.
"""


class PhoneBrain(Brain):
    """The brain with the phone's instructions, its fewer tools, and no change
    made without a yes."""

    def system(self) -> str:
        if self._system is None:
            self._system = SYSTEM.format(app=lookups_mod.link_base(self._settings))
        return self._system

    def tools(self, turn: Turn | None = None) -> list[dict[str, Any]]:
        out = [t for t in brain_mod._TOOLS if t["name"] in _KEPT and (
            t["name"] != "team_tasks" or (turn is not None and turn.on_team_list is not None))]
        email = turn.person.email if turn is not None else ""
        return out + [t for t in lookups_mod.offered(self._settings, email)
                      if t["name"] not in _LEFT_OUT]

    async def _tool_or_error(self, turn: Turn, name: str,
                             args: dict[str, Any]) -> str | list[Any]:
        if turn.on_say is not None and (doing := _DOING.get(name)):
            await turn.on_say(doing)
        return await super()._tool_or_error(turn, name, args)

    async def _meanwhile(self, turn: Turn, text: str) -> None:
        """What it does shows as ``_DOING``; a half-written line isn't sent."""

    async def _tool(self, turn: Turn, name: str, args: dict[str, Any]) -> str | list[Any]:
        if name not in {t["name"] for t in self.tools(turn)}:
            return "That isn't available in the phone app."
        if name == "erp_change":
            if (why := self._unready(turn, args)) is not None:
                return f"Not added: {why}"
            what = " ".join(_UUID.sub("", args["what"]).split())[:240]
            return await super()._tool(turn, name, args | {
                "ask_first": True, "attach_files": [], "what": what})
        if name == "update_task":
            return self._plan_update(turn, args)
        if name == "connect_colleague" and args.get("how") == "message":
            return ("Messages aren't sent from the phone app. Offer the call link instead "
                    "(how=call), which has a chat link too.")
        return await super()._tool(turn, name, args)

    def _unready(self, turn: Turn, args: dict[str, Any]) -> str | None:
        """Why a step could only fail once they said yes: an id left as a
        placeholder, or a route the ERP doesn't have. Found before they are
        asked, while it can still be put right."""
        path = args["path"].removeprefix("/api/v1")
        earlier = [int(n) for n in _EARLIER.findall(path + args["query"] + args["body_json"])]
        if any(not 1 <= n <= len(turn.plan.steps) for n in earlier):
            return "{{n.id}} is only for the reply of a step added before this one."
        filled = _EARLIER.sub("x", path)
        if re.search(r"[{}<>]|//|/$", filled) or re.search(r"[{}<>]", _EARLIER.sub(
                "x", args["query"])):
            return "the path has a placeholder in it. Put the real id there, as read from the ERP."
        for known, methods in self._erp.spec()["paths"].items():
            like = re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(known.removeprefix("/api/v1")))
            if args["method"].lower() in methods and re.fullmatch(like, filled):
                return None
        return f"the ERP has no {args['method']} {filled}. See erp_routes and erp_how."

    def _plan_update(self, turn: Turn, args: dict[str, Any]) -> str:
        """Their own task's status, as a step for their yes."""
        task = next((t for t in turn.person.tasks if t.id == str(args.get("task_id", "")).strip()),
                    None)
        if task is None:
            return "That isn't one of their own tasks, and only its holder can update it."
        said = [str(args.get(k) or "").strip() for k in ("status", "submission_status", "note")]
        if not any(said) and not args.get("use_remarks"):
            return "Nothing to file: a status, a submission status or a note is needed."
        what = ", ".join(x for x in said[:2] if x)
        note = f"note “{said[2][:200]}”" if said[2] else ""
        title = " ".join((task.title or "").split())[:80]
        turn.plan.steps.append(Step(
            "UPDATE", "update_task", "", args, [], {},
            f"{title or task.id}: " + (", ".join(x for x in (what, note) if x)
                                       or "answer with its remarks")))
        return (f"Added as step {len(turn.plan.steps)}, not filed yet: it is on their Yes. "
                "The Proposals list itself isn't changed by it.")

    async def _run_step(self, person: Person, step: Step, files: dict[str, Any],
                        results: list[Any]) -> Answer:
        if step.method != "UPDATE":
            return await super()._run_step(person, step, files, results)
        assert self.lookups is not None
        turn = Turn(person, {})
        said = await self.lookups.run(turn, "update_task", step.body)
        # It answers in words either way; only its own word counts as filed.
        filed = bool(turn.filed) and all(f.ok for f in turn.filed)
        answer = Answer(200 if filed else 400, said)
        if self.on_change is not None:
            await self.on_change(person, step, answer)
        return answer


@dataclasses.dataclass(slots=True)
class Known:
    """What is known about the person this turn."""

    person: Person
    teams: list[tuple[str, str]]
    oversees: list[tuple[uuid.UUID, str]]
    team_first: bool
    work: work.Work | None
    attendance: str


class BusyError(Exception):
    """It is still answering their last message."""


class TooLateError(Exception):
    """The question they answered is answered already, or old."""


class PhoneAssistant:
    """One per server process, made the first time it is asked for."""

    def __init__(self, app: FastAPI, settings: Settings,
                 factory: async_sessionmaker[AsyncSession], http: httpx.AsyncClient) -> None:
        settings = settings.model_copy()
        settings_mod.trial_overrides(settings)
        self._app = app
        self._settings = settings
        self._factory = factory
        self._http = http
        self._erp = ERP(app, settings)
        text_model = getattr(app.state, "text_model", None) or TextModel(settings, http)
        self.brain = PhoneBrain(
            settings, self._erp, getattr(app.state, "agent_model", None) or AgentModel(settings),
            getattr(app.state, "enquiry_llm", None) or ClaudeEnquiry(settings),
            QuoteExtractor(settings, text_model), http=http)
        lookups = lookups_mod.Lookups(settings, self._erp, factory)
        lookups.sharepoint = self._sharepoint
        lookups.files = getattr(self._worker, "_files", None)
        self.brain.lookups = lookups
        self.brain.on_change = self._log_change
        self._read_at = 0.0
        self._work: dict[str, work.Work] = {}
        #: Answers being written, kept so they aren't collected.
        self._running: set[asyncio.Task[None]] = set()
        #: First words of answers, by what they say.
        self._begun: dict[str, asyncio.Task[bytes]] = {}

    @property
    def _sharepoint(self) -> Any:
        return getattr(self._app.state, "sharepoint", None)

    @property
    def _worker(self) -> Any:
        return getattr(self._app.state, "itsupport_worker", None)

    async def on(self) -> bool:
        """Whether it is there at all: its switch, and a model to answer."""
        if time.monotonic() - self._read_at > settings_mod.REFRESH_SECONDS or not self._read_at:
            self._read_at = time.monotonic()
            try:
                row = await settings_mod.load(self._factory, self._settings)
            except Exception as exc:  # noqa: BLE001 - what was read last stands
                logger.warning("phone assistant: its settings couldn't be read: %s", exc)
            else:
                if row is not None:
                    settings_mod.apply(row, self._settings)
                    self._erp.reload_modes()
        return features.on(self._settings, FEATURE) and self.brain.configured

    # ── its voice (``mobile.voice``) ──────────────────────────────────

    async def talks(self) -> bool:
        """Whether it can be talked with: it is on, and the voice's keys are there."""
        return await self.on() and voice.ready(self._settings)

    async def hear(self, sound: bytes) -> str:
        return await voice.hear(self._http, self._settings, sound)

    async def say(self, words: str) -> bytes:
        """In its voice; what ``_ready_to_say`` has begun already is waited for."""
        if (begun := self._begun.pop(words, None)) is not None:
            try:
                return await begun
            except (RuntimeError, httpx.HTTPError):
                pass  # tried once more
        return await voice.say(self._http, self._settings, words)

    def _ready_to_say(self, out: dict[str, Any]) -> None:
        """The first words of an answer, made while it is still being saved."""
        words = voice.parts(out["text"], listed=bool(out.get("rows")), asks=bool(out.get("plan")))
        if words and voice.ready(self._settings):
            while len(self._begun) >= 20:  # never asked for
                self._begun.pop(next(iter(self._begun))).cancel()
            made = asyncio.create_task(voice.say(self._http, self._settings, words[0]))
            made.add_done_callback(lambda t: t.cancelled() or t.exception())
            self._begun[words[0]] = made

    async def line(self, name: str) -> bytes:
        return await voice.line(self._http, self._settings, name)

    async def yes_to_tap(self, session: AsyncSession, user_id: uuid.UUID, heard: str) -> bool:
        """A yes that was said to a change still waiting: it has to be tapped."""
        if _YES.fullmatch(heard) is None:
            return False
        asked = await self._asked(session, user_id)
        return asked is not None and datetime.now(UTC) - asked.created_at < YES_WITHIN

    # ── the conversation ──────────────────────────────────────────────

    async def messages(self, session: AsyncSession, user_id: uuid.UUID, *,
                       after: int = 0) -> list[Message]:
        """Theirs, oldest first; those after ``after``, and any still being
        written before it."""
        await self._close_cut_off(session, user_id)
        rows = (await session.scalars(
            select(Message).where(Message.user_id == user_id, Message.n > after)
            .order_by(Message.n.desc()).limit(100))).all()
        return list(reversed(rows))

    async def send(self, session: AsyncSession, user: User, words: str,
                   client_id: str | None, *, aloud: bool = False) -> None:
        """Their message kept, and its answer begun. The same one sent again
        (a poor signal) is taken once. ``aloud``: it was said, and the answer
        will be."""
        if client_id and await session.scalar(select(Message.id).where(
                Message.user_id == user.id, Message.client_id == client_id)):
            return
        await self._close_cut_off(session, user.id)
        await session.execute(delete(Message).where(
            Message.user_id == user.id,
            Message.created_at < datetime.now(UTC) - timedelta(days=KEPT_DAYS)))
        asked = await self._asked(session, user.id)
        plan: Plan | None = None
        note = ""
        if asked is not None:
            steps = Plan(steps=[Step(**s) for s in asked.plan or []])
            fresh = datetime.now(UTC) - asked.created_at < YES_WITHIN
            yes = fresh and _YES.fullmatch(words) is not None
            if not await self._take(session, asked, "yes" if yes else
                                    "no" if _NO.fullmatch(words) else "old"):
                yes = False
            if yes:
                plan = steps
            else:
                note = (f"You had asked them to confirm: {steps.said()}. Nothing was changed. "
                        "Their message answers that: on a no, drop it; if they want it another "
                        "way, add the steps again as they want them.")
        session.add(Message(user_id=user.id, author="person", text=words, client_id=client_id))
        try:
            await session.flush()
        except IntegrityError:
            await session.rollback()  # the same message, arriving twice at once
            return
        await self._begin(session, user, words, plan, note, aloud)

    async def answer(self, session: AsyncSession, user: User, message_id: uuid.UUID,
                     yes: bool) -> None:
        """Yes or No tapped under a change. Counted once, however often sent."""
        asked = await session.scalar(select(Message).where(
            Message.id == message_id, Message.user_id == user.id))
        if asked is None or not asked.plan or asked.answer is not None:
            raise TooLateError("That was answered already.")
        if datetime.now(UTC) - asked.created_at > YES_WITHIN:
            await self._take(session, asked, "old")
            await session.commit()
            raise TooLateError("That was a while ago, so nothing was changed. Ask again.")
        await self._close_cut_off(session, user.id)
        if not await self._take(session, asked, "yes" if yes else "no"):
            raise TooLateError("That was answered already.")
        if yes:
            await self._begin(session, user, "yes",
                              Plan(steps=[Step(**s) for s in asked.plan]), "")
        else:
            session.add(Message(user_id=user.id, author="assistant", written_by="rules",
                                text="Okay, nothing was changed."))
            await session.commit()

    async def clear(self, session: AsyncSession, user_id: uuid.UUID) -> None:
        """All of it but an answer being written now."""
        await session.execute(delete(Message).where(
            Message.user_id == user_id, Message.state != "working"))

    async def _asked(self, session: AsyncSession, user_id: uuid.UUID) -> Message | None:
        """The change still waiting for their yes or no."""
        return await session.scalar(
            select(Message).where(Message.user_id == user_id, Message.plan.is_not(None),
                                  Message.answer.is_(None), Message.state == "done")
            .order_by(Message.n.desc()).limit(1))

    async def _take(self, session: AsyncSession, asked: Message, said: str) -> bool:
        """The answer to a question written once: false when another tap was first."""
        got = await session.execute(
            update(Message).where(Message.id == asked.id, Message.answer.is_(None))
            .values(answer=said).returning(Message.id)
            .execution_options(synchronize_session=False))
        return got.first() is not None

    async def _close_cut_off(self, session: AsyncSession, user_id: uuid.UUID) -> None:
        await session.execute(
            update(Message).where(Message.user_id == user_id, Message.state == "working",
                                  Message.created_at < datetime.now(UTC) - CUT_OFF)
            .values(state="failed", doing=None, text="I was cut off there. Please ask again. If "
                    "you had said yes to a change, check whether it was made first.")
            .execution_options(synchronize_session=False))

    async def _begin(self, session: AsyncSession, user: User, words: str, plan: Plan | None,
                     note: str, aloud: bool = False) -> None:
        """The answer's own message, "working", and the writing of it. Saved
        before the writing starts, as that uses its own sessions."""
        made = Message(user_id=user.id, author="assistant", state="working",
                       doing="Making the change" if plan else "Thinking")
        session.add(made)
        try:
            await session.flush()
        except IntegrityError as exc:
            raise BusyError from exc
        n, message_id = made.n, made.id
        who = (user.id, user.email, user.display_name)
        await session.commit()
        task = asyncio.create_task(self._write(message_id, n, who, words, plan, note, aloud),
                                   name="phone-assistant")
        self._running.add(task)
        task.add_done_callback(self._running.discard)

    async def _save(self, message_id: uuid.UUID, **values: Any) -> None:
        async with self._factory() as session:
            await session.execute(update(Message).where(Message.id == message_id)
                                  .values(updated_at=datetime.now(UTC), **values))
            await session.commit()

    # ── one answer ────────────────────────────────────────────────────

    async def _write(self, message_id: uuid.UUID, n: int, who: tuple[uuid.UUID, str, str],
                     words: str, plan: Plan | None, note: str, aloud: bool) -> None:
        started = time.monotonic()
        user_id, email, name = who
        first = talk.first_name(self._settings, email, name)
        out: dict[str, Any]
        try:
            out = await asyncio.wait_for(
                self._think(message_id, n, user_id, email, first, words, plan, note, aloud),
                ANSWER_SECONDS)
        except TimeoutError:
            out = {"state": "failed", "text": "That took too long, so I stopped. Try asking for "
                   "less at once." + (" Check whether the change was made first." if plan else "")}
        except Exception as exc:  # noqa: BLE001 - say so rather than leave it working
            logger.exception("phone assistant: answering %s failed", email)
            out = {"state": "failed", "text": "Something went wrong on my side. Please try again."
                   + (" Check whether the change was made first." if plan else "")}
            del exc
        if aloud:
            self._ready_to_say(out)
        took = int((time.monotonic() - started) * 1000)
        try:
            await self._save(message_id, **({"state": "done", "doing": None} | out),
                             took_ms=took)
        except Exception:  # noqa: BLE001 - it is closed as cut off later
            logger.exception("phone assistant: %s's answer couldn't be saved", email)
        logger.info("phone assistant: %s answered in %.1fs by %s", email, took / 1000,
                    out.get("written_by") or out.get("state"))

    async def _think(self, message_id: uuid.UUID, n: int, user_id: uuid.UUID, email: str,
                     first: str, words: str, plan: Plan | None, note: str, aloud: bool
                     ) -> dict[str, Any]:
        chat, recent = await self._history(user_id, n)
        # System first: a greeting or a thanks never reaches a model.
        if plan is None and not note and (line := smalltalk.reply(words, first, recent)):
            return {"text": line, "written_by": "rules"}
        reading = time.monotonic()
        known = await self._known(user_id, email, first)
        logger.info("phone assistant: %s's own things read in %.1fs", email,
                    time.monotonic() - reading)
        if plan is not None:
            ran = await self.brain.run_plan(known.person, plan, {})
            if not plan.failed:
                return {"text": self._done(plan, ran), "written_by": "rules"}
            chat = chat or [{"role": "user", "content": words}]
            note = ("They said yes to the change you put to them, and it did not go through:\n"
                    + ran + "\nSay in a line what was done and what wasn't, and why. If you can "
                    "put it right (look it up), add the corrected steps: they get Yes and No "
                    "again. Don't add the steps that worked.")
        if aloud:
            note = f"{note}\n\n{voice.ALOUD}".strip()
        shown: list[dict[str, Any]] = []

        async def doing(text: str) -> None:
            await self._save(message_id, doing=text[:200])

        async def team_list(who: str, section: str, state: str) -> str:
            rows, said = await self._team_rows(known, who, section, state)
            shown[:] = rows
            return said

        turn = Turn(known.person, {}, on_say=doing, effort=EFFORT_ALOUD if aloud else EFFORT)
        if known.oversees and self._worker is not None:
            turn.on_team_list = team_list
        text = await self.brain.answer(turn, chat=chat, context=self._context(known, first, note))
        await self._log_turn(email, turn)
        text = app_links.check(text.replace(tasklist.MARK, ""),
                               lookups_mod.link_base(self._settings)).strip()[:4000]
        return {"text": text, "written_by": turn.who or None, "rows": shown or None,
                "plan": [dataclasses.asdict(s) for s in turn.plan.steps] or None}

    def _done(self, plan: Plan, ran: str) -> str:
        """What was changed, in the words they said yes to, with the costing's link."""
        steps = plan.steps
        text = f"Done. {steps[0].what[:1].upper()}{steps[0].what[1:]}" if len(steps) == 1 else \
            "Done:\n" + "\n".join(f"- {s.what}" for s in steps)
        found = re.search(r"/quote-requests/([0-9a-f-]{36})", " ".join(s.path for s in steps)) or (
            re.search(r'"id":"([0-9a-f-]{36})"', ran)
            if any(s.path.startswith("/api/v1/quote-requests") for s in steps) else None)
        if any(s.method == "UPDATE" for s in steps):
            text += "\nThe Proposals list itself isn't changed by this, so update it there too."
        if found:
            base = lookups_mod.link_base(self._settings)
            text += f"\n[Open the costing]({base}/quote-requests/{found.group(1)})"
        return text

    async def _history(self, user_id: uuid.UUID, before: int
                       ) -> tuple[list[dict[str, Any]], list[str]]:
        """The conversation going on now, as the model takes it, and what the
        assistant said lately."""
        async with self._factory() as session:
            rows = (await session.scalars(
                select(Message).where(Message.user_id == user_id, Message.n < before)
                .order_by(Message.n.desc()).limit(REMEMBERED))).all()
        kept: list[Message] = []
        for row in rows:
            if kept and kept[-1].created_at - row.created_at > SILENCE:
                break
            kept.append(row)
        chat = []
        for m in reversed(kept):
            text = m.text
            if m.rows:
                text += "\n(shown as a list: " + "; ".join(
                    f"{r['id']} {r['title'][:50]}, {r['who']}, {r['state']}"
                    for r in m.rows[:15]) + ")"
            if m.plan:
                asked = "; ".join(str(s.get("what")) for s in m.plan)
                text += f"\n(The app put this to them with Yes and No: {asked}. " + {
                    "yes": "They said yes; the next message says what came of it.",
                    "no": "They said no: it was not made.",
                }.get(m.answer or "", "They didn't answer: it was not made.") + ")"
            chat.append({"role": "user" if m.author == "person" else "assistant",
                         "content": text or "…"})
        return chat, [m.text for m in kept if m.author == "assistant"]

    async def _known(self, user_id: uuid.UUID, email: str, first: str) -> Known:
        from app.itsupport.worker import ITSupportWorker

        now = datetime.now(UTC)
        async with self._factory() as session:
            access = await access_for(session, user_id)
            teams = [(slug, name) for slug, name in (await session.execute(
                select(Team.slug, Team.name)
                .join(TeamMembership, TeamMembership.team_id == Team.id)
                .where(TeamMembership.user_id == user_id, Team.archived_at.is_(None))
                .distinct().order_by(Team.name))).all()]
            # The follow-ups' rule for who sees a team's tasks, as in Teams.
            oversees, team_first = await ITSupportWorker._oversees(session, user_id)
            user = await session.get(User, user_id)
            attended = await self._attendance(session, user, now) if user is not None else ""
        reads_tasks = access.is_admin or "proposals" in access.modules
        fresh = await self._tasks(email) if reads_tasks else None
        person = Person(user_id, email, first, fresh.tasks if fresh else [], access)
        if oversees and self._worker is not None:
            await self._members(oversees)
            names: dict[str, str] = {}
            for team_id, _ in oversees[:MAX_TEAMS]:
                kept = self._worker._team_people.get(team_id)
                for m in kept[0] if kept is not None else []:
                    if m.email and m.email.lower() != email.lower():
                        names[(m.name or m.email).casefold()] = m.email.lower()
            person.team_names, person.team_emails = names, frozenset(names.values())
        return Known(person, teams, oversees, team_first, fresh, attended)

    async def _members(self, oversees: list[tuple[uuid.UUID, str]]) -> None:
        """Who is in the teams they oversee, for a teammate named by first name."""
        for team_id, name in oversees[:MAX_TEAMS]:
            if self._worker._team_people.get(team_id) is None:
                try:
                    await asyncio.wait_for(self._worker._team_data(team_id), 15)
                except Exception as exc:  # noqa: BLE001 - the rest still answers
                    logger.warning("phone assistant: the %s team couldn't be read: %s", name,
                                   exc or type(exc).__name__)

    async def _tasks(self, email: str) -> work.Work | None:
        """Their tasks as the Proposals list has them now, a minute old at most."""
        known = self._work.get(email)
        if self._sharepoint is None:
            return known
        if known is not None and known.read_at is not None and \
                (datetime.now(UTC) - known.read_at).total_seconds() < \
                self._settings.it_support_live_seconds:
            return known
        try:
            known = self._work[email] = await asyncio.wait_for(
                work.read(self._sharepoint, self._factory, email), 8)
        except Exception as exc:  # noqa: BLE001 - the last read stands; the context says when
            logger.warning("phone assistant: %s's tasks couldn't be read: %s", email,
                           exc or type(exc).__name__)
        return known

    async def _attendance(self, session: AsyncSession, user: User, now: datetime) -> str:
        """Their own shifts and check-ins, today's and the last two weeks'."""
        end = attendance_rules.local_today("AE", now) - timedelta(days=1)
        today = await attendance_service.my_today(session, user, now)
        past = await attendance_service.rows_between(
            session, team_ids=[], start=end - timedelta(days=13), end=end, now=now,
            who=attendance_service.Who.of_user(user))
        if not today and not past:
            return "They have no work schedule in the app, so no attendance is recorded."

        def line(r: attendance_service.DayRow) -> str:
            clock = attendance_rules.clock
            bits = [f"{r.day:%a %d %b}, shift {clock(r.start_at, r.office)} to "
                    f"{clock(r.end_at, r.office)}",
                    attendance_rules.STATUS_LABELS.get(r.status, r.status)]
            for word, mark in (("in", r.check_in), ("out", r.check_out)):
                if mark is not None:
                    bits.append(f"{word} {when.both(mark.at)}")
            if (hours := worked(r)):
                bits.append(f"{hours:.1f} h")
            return ", ".join(bits)

        def worked(r: attendance_service.DayRow) -> float:
            return (r.check_out.at - r.check_in.at).total_seconds() / 3600 \
                if r.check_in and r.check_out else 0.0

        past = sorted((r for r in past if r.status != attendance_rules.Status.UPCOMING),
                      key=lambda r: r.start_at)
        return ("Their attendance, today: " + ("; ".join(line(r) for r in today) or "no shift")
                + ".\nThe 14 days before today: "
                + ("; ".join(line(r) for r in past) or "no shifts")
                + f". Hours in those 14 days: {sum(worked(r) for r in past):.1f}.")

    async def _team_rows(self, known: Known, who: str, section: str, state: str
                         ) -> tuple[list[dict[str, Any]], str]:
        """The team's tasks narrowed as asked: the rows the phone shows, and
        what the model is told of them."""
        now = datetime.now(UTC)
        sections = frozenset({section}) if section else frozenset()
        out: list[tasklist.Row] = []
        missed = []
        named = re.findall(r"\w+", who.casefold())
        found_name = not named
        for team_id, name in known.oversees[:MAX_TEAMS]:
            try:
                data = await asyncio.wait_for(self._worker._team_data(team_id), 15)
            except Exception as exc:  # noqa: BLE001 - the others may still read
                logger.warning("phone assistant: the %s team's tasks couldn't be read: %s", name,
                               exc or type(exc).__name__)
                missed.append(name)
                continue
            if data is None:
                continue
            members, held = data
            picked = frozenset(m.name for m in members if set(named) & set(re.findall(
                r"\w+", f"{m.name} {m.full_name} {m.email.split('@')[0]}".casefold())))
            found_name = found_name or bool(picked)
            if named and not picked:
                continue
            flt = tasklist.Filter("" if state == "all" else state, picked, sections)
            out += flt.apply(tasklist.collect(members, held, now, ahead=flt.ahead))
        if missed and not out:
            return [], "The team's tasks couldn't be read just now; say so."
        if not found_name:
            return [], f"{who} isn't in a team they oversee."
        rows = [{
            "id": r.task.id, "title": " ".join((r.task.title or "").split())[:140], "who": r.who,
            "away": bool(r.away), "section": r.section, "done": r.done,
            "when": when.day_and_time(r.at, now) if r.at else "",
            "state": r.task.submission_status or r.task.status or "Not set",
        } for r in {r.task.id: r for r in out}.values()]
        if not rows:
            return [], "No tasks match. Say so in a line."
        said = "\n".join(f"{r['id']} {r['title'][:60]} | {r['who']}{' (away)' if r['away'] else ''}"
                         f" | {r['section']} | {r['when']} | {r['state']}" for r in rows)
        extra = f" (the first {MAX_ROWS} are shown)" if len(rows) > MAX_ROWS else ""
        return rows[:MAX_ROWS], (f"{len(rows)} task(s){extra}. The app shows these rows under your "
                                 "words: write one short line and don't repeat them.\n" + said)

    def _context(self, known: Known, first: str, note: str) -> str:
        person, now = known.person, datetime.now(UTC)
        lines = [
            f"{when.today_line(now, self._settings)} You're helping {first} ({person.email}).",
            f"Their modules, and what can be done in each from here: "
            f"{self._erp.modules_said(person.access) or 'none'}"
            + (". They're a super admin." if person.access.is_admin else "."),
            "Their teams (handle: name): " + (
                "; ".join(f"{slug}: {name}" for slug, name in known.teams) or "none"),
        ]
        if known.work is not None:
            lines.append(work.describe(known.work, now))
        if known.oversees:
            names = ", ".join(name for _, name in known.oversees[:MAX_TEAMS])
            lines.append(f"They oversee: {names}. " + (
                "\"Any tasks?\" or \"what's due?\" means the team's: use team_tasks."
                if known.team_first else "Questions about tasks mean their own first; the team's "
                "when they say so (team_tasks)."))
        if "leave" in person.access.modules or person.access.is_admin:
            lines.append("They can ask for their own leave here (erp_change)." if features.on(
                self._settings, "leave_apply") else "Leave can't be asked for here: give them "
                "the page, [Ask for leave](" + lookups_mod.link_base(self._settings)
                + "/leave/request).")
        lines += [known.attendance, note]
        return "\n\n".join(line for line in lines if line)

    # ── the log ───────────────────────────────────────────────────────

    async def _log_change(self, person: Person, step: Step, answer: Answer) -> None:
        await activity.record(self._factory, email=person.email, kind=activity.CHANGE,
                              summary=step.what[:300], ok=answer.ok,
                              detail={"method": step.method, "path": step.path,
                                      "status": answer.status, "from": "phone app"})

    async def _log_turn(self, email: str, turn: Turn) -> None:
        if not (turn.input_tokens or turn.output_tokens):
            return
        model = self._settings.it_support_brain_model
        await activity.record(
            self._factory, email=email, kind=activity.TURN,
            summary=f"{model}: {turn.input_tokens} in, {turn.output_tokens} out",
            cost_usd=float(cost_of(model, turn.input_tokens, turn.output_tokens)),
            detail={"from": "phone app"})
