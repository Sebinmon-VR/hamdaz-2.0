"""Mail watch → Teams: a negotiation from the CEO's mail, posted to a channel.

**Posted as a person.** Graph will not let an application post to a channel on
its own (only a per-team Teams app could), so a super admin connects their own
account once: Microsoft sign-in asking for ``ChannelMessage.Send`` and
``offline_access``, both already admin-consented for this app. The refresh
token is kept encrypted in ``mailwatch_teams`` and turned into an access token
when a post is due. Posts therefore appear as that person.

The sign-in returns through the app's one registered redirect address,
``/auth/callback``; the signed login-state cookie carries ``purpose: teams`` and
the auth router hands those back here (:func:`finish`). Nothing about ordinary
sign-in changes.

**The channel is chosen on the Mail watch page**, the test channel
(:data:`TEST_CHANNEL`) until changed. Teams and channels are listed and
resolved with the app's own read permission; the connected account must be a
member of the team to post there. Cards carry a TESTING banner only while
they go to the test channel.

**Once each.** A negotiation mail is posted once; a failure is tried again on
the next pass, three times at most. Only mail received after posting was
switched on is posted — switching on never sends the backlog.

**Orders** (a customer's purchase order) get a card of their own, and go to
the test channel only, whatever the page has chosen for the others — until
``orders_test_only`` is switched off on the page; then where the other cards
go. One order is one card: SAP Business Network sends the purchase
order and a short notice of it a minute apart, and the card is made from the
purchase order, with the notice's order date; the other mail is marked posted
with it.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import html
import io
import json
import logging
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Request
from fastapi.responses import RedirectResponse
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.oidc import generate_pkce_pair
from app.core.config import Settings, get_settings
from app.core.mail import GRAPH_BASE, GraphMailer
from app.core.security import sign
from app.greetings import festive
from app.mailwatch import assign
from app.mailwatch.availability import away_reason
from app.mailwatch.classify import (
    NEGOTIATION,
    NEW_TENDER,
    ORDER,
    ORDER_CANCELLED,
    ORDER_CHANGED,
    ORDER_KINDS,
    ORDER_NOTICE,
    PURCHASE_ORDER,
    Order,
    read_order,
)
from app.mailwatch.matching import EXISTING
from app.models.mailwatch import MailWatchTeams, MailWatchTestTask, WatchedMail
from app.proposals.sharepoint import SharePointConsentError, SharePointError, SharePointProposals
from app.quoting.storage import DriveError, QuoteDrive, safe_file_name

logger = logging.getLogger("hamdaz.mailwatch.teams")

#: The only channel a post may go to: (team, channel), by display name.
TEST_CHANNEL: Final = ("Test", "test channel")

#: A short new-order notice whose purchase order has not come by then is
#: posted on its own; the purchase order normally follows within a minute.
NOTICE_WAIT: Final = timedelta(minutes=30)

#: Mails about one order arrive together; a later one is a later version.
ORDER_WINDOW: Final = timedelta(hours=1)

#: Where an Ariba order is confirmed. The mail's own "Process order" link is
#: a sign-in to the company's account, and is not put on a card.
BUSINESS_NETWORK: Final = "https://supplier.ariba.com"

#: Where cards go (MailWatchTeams.target_kind): a team channel or a group chat.
CHANNEL, CHAT = "channel", "chat"


@dataclass(frozen=True, slots=True)
class Mention:
    """Who a card's post @mentions: a person (``user_id``, their directory
    id) or, with no id, the whole team the channel belongs to."""

    name: str
    user_id: str | None = None


def _granted(tokens: dict[str, Any]) -> str:
    """The scopes a token response granted, by name, for asking again."""
    names = [s.rsplit("/", 1)[-1] for s in str(tokens.get("scope") or "").split()]
    return " ".join(dict.fromkeys(["offline_access", *names]))

#: What the connected account is asked for. Admin consent already covers it.
SCOPES: Final = (
    "openid profile offline_access User.Read ChannelMessage.Send ChatMessage.Send Chat.ReadBasic"
)

#: What a connection made before group chats asked for. A refresh asks for
#: what the connection was granted, so an older one keeps working unchanged.
CHANNEL_SCOPES: Final = "openid profile offline_access User.Read ChannelMessage.Send"


def can_chat(row: MailWatchTeams) -> bool:
    """The connection may post to group chats (granted when connected)."""
    granted = row.granted_scopes or ""
    return "ChatMessage.Send" in granted and "Chat.ReadBasic" in granted

#: Marks a login-state cookie as a Teams connection rather than a sign-in.
PURPOSE: Final = "teams"

#: A mail that failed this many times is left alone; the page shows why.
MAX_ATTEMPTS: Final = 3
#: "Already on the list" cards start here. Without it, switching them on would
#: post every existing-match tender since assigning was switched on.
EXISTING_CARDS_FROM: Final = datetime(2026, 11, 9, 7, 0, tzinfo=UTC)

#: An unused connection is renewed after this; Microsoft's limit is 90 days.
KEEP_ALIVE_AFTER: Final = timedelta(days=7)


class TeamsError(Exception):
    """Something a super admin can be shown as it is."""


# ── the stored connection ───────────────────────────────────────────


def _fernet(settings: Settings) -> Fernet:
    """A key of our own from the session secret: the token in the database is
    useless without the server's configuration as well."""
    digest = hashlib.sha256(b"mailwatch-teams:" + settings.session_secret.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


async def get_connection(session: AsyncSession) -> MailWatchTeams:
    row = await session.get(MailWatchTeams, 1)
    if row is None:
        row = MailWatchTeams(id=1)
        session.add(row)
        await session.flush()
    return row


def is_connected(row: MailWatchTeams) -> bool:
    return bool(row.refresh_token_enc)


# ── connecting: start here, finish in the auth callback ────────────


def start(
    *, settings: Settings, user_id: uuid.UUID, login_state_cookie: str, audience: str
) -> RedirectResponse:
    """Send the super admin to Microsoft to connect their account."""
    state = secrets.token_urlsafe(32)
    verifier, challenge = generate_pkce_pair()
    query = urlencode(
        {
            "client_id": settings.azure_client_id,
            "response_type": "code",
            "redirect_uri": settings.azure_redirect_uri,
            "response_mode": "query",
            "scope": SCOPES,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "prompt": "select_account",
        }
    )
    response = RedirectResponse(
        f"{settings.authority}/oauth2/v2.0/authorize?{query}", status_code=307
    )
    response.set_cookie(
        key=login_state_cookie,
        value=sign(
            {"state": state, "verifier": verifier, "purpose": PURPOSE, "user_id": str(user_id)},
            secret=settings.session_secret,
            ttl_minutes=settings.login_state_ttl_minutes,
            audience=audience,
        ),
        max_age=settings.login_state_ttl_minutes * 60,
        httponly=True,
        secure=settings.cookie_secure,
        samesite=settings.cookie_samesite,
        domain=settings.cookie_domain,
        path="/",
    )
    return response


def _back(settings: Settings, **query: str) -> RedirectResponse:
    response = RedirectResponse(
        f"{settings.frontend_url}/admin/mail-watch?{urlencode(query)}", status_code=303
    )
    response.delete_cookie(
        key=settings.login_state_cookie_name, httponly=True, secure=settings.cookie_secure,
        samesite=settings.cookie_samesite, domain=settings.cookie_domain, path="/",
    )
    return response


async def finish(
    request: Request,
    session: AsyncSession,
    settings: Settings,
    *,
    code: str,
    login_state: dict[str, Any],
) -> RedirectResponse:
    """The code Microsoft sent back: keep the account's refresh token, and
    find the locked channel. The state was already checked by the caller."""
    http: httpx.AsyncClient = request.app.state.http
    response = await http.post(
        f"{settings.authority}/oauth2/v2.0/token",
        data={
            "client_id": settings.azure_client_id,
            "client_secret": settings.azure_client_secret,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.azure_redirect_uri,
            "code_verifier": login_state.get("verifier", ""),
            "scope": SCOPES,
        },
    )
    if response.status_code != 200:
        logger.warning("teams connect: token exchange failed %s %s", response.status_code, response.text[:300])
        return _back(settings, teams_error="sign_in_failed")
    tokens = response.json()
    if "ChannelMessage.Send" not in tokens.get("scope", "") or not tokens.get("refresh_token"):
        return _back(settings, teams_error="permission_not_granted")

    me = await http.get(
        f"{GRAPH_BASE}/me", params={"$select": "id,displayName,mail,userPrincipalName"},
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    who = me.json() if me.status_code == 200 else {}

    row = await get_connection(session)
    row.refresh_token_enc = _fernet(settings).encrypt(tokens["refresh_token"].encode()).decode()
    row.granted_scopes = _granted(tokens)
    row.account_email = (who.get("mail") or who.get("userPrincipalName") or "").lower() or None
    row.account_name = who.get("displayName")
    row.account_id = who.get("id")
    row.connected_at = datetime.now(UTC)
    with_user = login_state.get("user_id")
    row.connected_by_id = uuid.UUID(with_user) if with_user else None
    row.last_error = None
    try:
        await _resolve_channel(row, request.app.state.mail_reader)
    except TeamsError as exc:
        row.last_error = str(exc)
    await session.commit()
    return _back(settings, teams="connected")


def is_test_channel(row: MailWatchTeams) -> bool:
    """Posts go to the test channel — the default, while none is chosen."""
    if row.target_kind == CHAT and row.chat_id:
        return False
    if not row.channel_id:
        return True
    team, channel = TEST_CHANNEL
    return (row.team_name or "").strip().lower() == team.lower() and (
        (row.channel_name or "").strip().lower() == channel.lower()
    )


async def _graph_get(graph: GraphMailer, path: str, params: dict[str, str]) -> list[dict]:
    """A Graph listing with the app's own token, every page of it."""
    headers = {"Authorization": f"Bearer {await graph._access_token()}"}
    url: str | None = f"{GRAPH_BASE}{path}"
    out: list[dict] = []
    query: dict[str, str] | None = params
    while url:
        response = await graph._http.get(url, params=query, headers=headers)
        if response.status_code != 200:
            raise TeamsError(f"Microsoft refused the listing ({response.status_code}).")
        payload = response.json()
        out += payload.get("value", [])
        url, query = payload.get("@odata.nextLink"), None
    return out


async def list_teams(graph: GraphMailer) -> list[dict[str, str]]:
    """Every team in the organisation, by name."""
    groups = await _graph_get(graph, "/groups", {
        "$filter": "resourceProvisioningOptions/Any(x:x eq 'Team')",
        "$select": "id,displayName", "$top": "999",
    })
    return sorted(
        ({"id": g["id"], "name": g.get("displayName") or ""} for g in groups),
        key=lambda t: t["name"].lower(),
    )


async def list_channels(graph: GraphMailer, team_id: str) -> list[dict[str, str]]:
    """A team's channels, General first."""
    channels = await _graph_get(
        graph, f"/teams/{team_id}/channels", {"$select": "id,displayName,membershipType"}
    )
    return sorted(
        ({"id": c["id"], "name": c.get("displayName") or "",
          "kind": c.get("membershipType") or "standard"} for c in channels),
        key=lambda c: (c["name"].lower() != "general", c["name"].lower()),
    )


async def choose_channel(
    row: MailWatchTeams, graph: GraphMailer, *, team_id: str, channel_id: str
) -> None:
    """Set where cards are posted, after checking the team and channel exist."""
    team = next((t for t in await list_teams(graph) if t["id"] == team_id), None)
    if team is None:
        raise TeamsError("No such team.")
    channel = next(
        (c for c in await list_channels(graph, team_id) if c["id"] == channel_id), None
    )
    if channel is None:
        raise TeamsError(f"No such channel in {team['name']}.")
    row.team_id, row.team_name = team["id"], team["name"]
    row.channel_id, row.channel_name = channel["id"], channel["name"]
    row.target_kind = CHANNEL


async def _resolve_channel(row: MailWatchTeams, graph: GraphMailer) -> None:
    """Make the test channel — the default — the row's channel."""
    row.team_id, row.team_name, row.channel_id, row.channel_name = await _test_channel(graph)


async def _test_channel(graph: GraphMailer) -> tuple[str, str, str, str]:
    """The test channel's (team id, team name, channel id, channel name),
    found with the app's own read permission."""
    team_name, channel_name = TEST_CHANNEL
    token = await graph._access_token()
    headers = {"Authorization": f"Bearer {token}"}
    http = graph._http
    teams = await http.get(
        f"{GRAPH_BASE}/groups",
        params={
            "$filter": f"displayName eq '{team_name}' and resourceProvisioningOptions/Any(x:x eq 'Team')",
            "$select": "id,displayName",
        },
        headers=headers,
    )
    found = teams.json().get("value", []) if teams.status_code == 200 else []
    if not found:
        raise TeamsError(f"No team called {team_name!r} was found.")
    team_id = found[0]["id"]
    channels = await http.get(
        f"{GRAPH_BASE}/teams/{team_id}/channels",
        params={"$select": "id,displayName"}, headers=headers,
    )
    match = next(
        (c for c in channels.json().get("value", [])
         if (c.get("displayName") or "").strip().lower() == channel_name.lower()),
        None,
    ) if channels.status_code == 200 else None
    if match is None:
        raise TeamsError(f"No channel called {channel_name!r} in {team_name!r}.")
    return team_id, found[0]["displayName"], match["id"], match["displayName"]


def disconnect(row: MailWatchTeams) -> None:
    row.refresh_token_enc = None
    row.account_email = row.account_name = row.account_id = None
    row.connected_at = None
    row.post_negotiations = False
    row.post_orders = False


# ── posting ─────────────────────────────────────────────────────────


@dataclass
class TaskFile:
    name: str
    url: str | None
    where: str  # "Attachment", or the subfolder it sits in
    modified: str | None


@dataclass
class TaskFiles:
    files: list[TaskFile] = field(default_factory=list)
    folder_url: str | None = None
    #: The task has list attachments that could not be read.
    attachments_hidden: bool = False


@dataclass
class _Cached:
    token: str
    expires: float


class TeamsPoster:
    """Turns the stored refresh token into access tokens, and posts."""

    def __init__(
        self,
        settings: Settings,
        http: httpx.AsyncClient,
        graph: GraphMailer,
        *,
        sharepoint: SharePointProposals | None = None,
        drive: QuoteDrive | None = None,
    ) -> None:
        self._settings = settings
        self._http = http
        self._graph = graph
        self._sharepoint = sharepoint
        self._drive = drive
        self._cached: _Cached | None = None
        #: The test channel's ids, for test-only posts; found once.
        self._test_ids: tuple[str, str, str, str] | None = None

    async def people(self, emails: list[str]) -> dict[str, dict[str, str]]:
        """Directory entries for the card's people, by lower-case email, so
        Teams can draw them with their photo. Whoever can't be found is left
        out and shown by name."""
        out: dict[str, dict[str, str]] = {}
        wanted = {e.strip().lower() for e in emails if e and e.strip()}
        if not wanted or self._graph is None:
            return out
        try:
            headers = {"Authorization": f"Bearer {await self._graph._access_token()}"}
        except Exception as exc:  # noqa: BLE001 - only the photos on a card
            logger.info("teams card: no directory token: %s", exc)
            return out
        for email in wanted:
            response = await self._http.get(
                f"{GRAPH_BASE}/users/{email}",
                params={"$select": "id,displayName,userPrincipalName,jobTitle,department"},
                headers=headers,
            )
            if response.status_code == 200:
                entry = response.json()
                entry["photo"] = await self._photo(entry.get("id"), headers)
                out[email] = entry
        return out

    async def _photo(self, user_id: str | None, headers: dict[str, str]) -> str | None:
        """Their Microsoft 365 photo, small, as an address the card carries
        itself: Teams can't fetch a Graph photo, which needs a token. None
        when they have none, it is too big, or it can't be read."""
        if not user_id:
            return None
        try:
            response = await self._http.get(
                f"{GRAPH_BASE}/users/{user_id}/photos/64x64/$value", headers=headers
            )
        except httpx.HTTPError:
            return None
        if response.status_code != 200 or not response.content:
            return None
        if len(response.content) > PHOTO_BYTES:
            return None
        kind = (response.headers.get("content-type") or "image/jpeg").split(";")[0]
        return f"data:{kind};base64,{base64.b64encode(response.content).decode()}"

    async def task_files(self, task: dict[str, Any]) -> TaskFiles:
        """The task's documents, read only: its list attachments, then its
        Proposal Team Channel folder, newest first. Whatever can't be read is
        left out — a post never waits on, or fails for, its file list."""
        out = TaskFiles()
        if self._sharepoint is not None and task.get("item_id"):
            host = "https://" + self._settings.sharepoint_site_id.split(",")[0]
            try:
                try:
                    attached = await self._sharepoint.attachments_of(str(task["item_id"]))
                except SharePointError:
                    # SharePoint fails a call now and then; once more before
                    # the card goes without its attachments.
                    await asyncio.sleep(2)
                    attached = await self._sharepoint.attachments_of(str(task["item_id"]))
                for att in attached:
                    out.files.append(
                        TaskFile(
                            att["file_name"], host + quote(att["server_url"]),
                            "Attached to the task",
                            None,
                        )
                    )
            except (SharePointConsentError, SharePointError) as exc:
                logger.info("teams card: attachments not read: %s", exc)
                # Say on the card that there are some, when the list knows.
                try:
                    found = await self._sharepoint.task(str(task["item_id"]))
                    out.attachments_hidden = bool(found.has_attachments)
                except Exception:  # noqa: BLE001 - only a hint on the card
                    pass
        if self._drive is not None and self._drive.enabled and task.get("title"):
            try:
                folder = await self._drive.find_task_folder(task["title"])
                if folder.how != "created":
                    out.folder_url = folder.web_url
                    found = await self._drive.list_files(folder.name, limit=100)
                    found.sort(key=lambda f: f.get("modified") or "", reverse=True)
                    # An attachment's copy in the folder (app/proposals/folders.py)
                    # is the same file: listed once, as the attachment.
                    attached_names = {
                        safe_file_name(f.name).casefold()
                        for f in out.files if f.where == "Attached to the task"
                    }
                    for f in found:
                        if "/" not in f["path"] and f["name"].casefold() in attached_names:
                            continue
                        where = f["path"].rpartition("/")[0] or "Task folder"
                        out.files.append(
                            TaskFile(f["name"], f["web_url"], where, f.get("modified"))
                        )
            except DriveError as exc:
                logger.info("teams card: task folder not read: %s", exc)
        return out

    async def _token(self, row: MailWatchTeams) -> str:
        if self._cached and time.monotonic() < self._cached.expires:
            return self._cached.token
        if not row.refresh_token_enc:
            raise TeamsError("No Teams account is connected.")
        try:
            refresh = _fernet(self._settings).decrypt(row.refresh_token_enc.encode()).decode()
        except InvalidToken as exc:
            raise TeamsError("The stored Teams connection can't be read; connect again.") from exc
        response = await self._http.post(
            f"{self._settings.authority}/oauth2/v2.0/token",
            data={
                "client_id": self._settings.azure_client_id,
                "client_secret": self._settings.azure_client_secret,
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "scope": row.granted_scopes or CHANNEL_SCOPES,
            },
        )
        if response.status_code != 200:
            error = (response.json() if response.headers.get("content-type", "").startswith("application/json") else {}).get("error", "")
            if error in ("invalid_grant", "interaction_required"):
                raise TeamsError(
                    "The Teams connection has lapsed (password or MFA change, or long unused). "
                    "Connect again."
                )
            raise TeamsError(f"Microsoft refused a Teams token ({response.status_code}).")
        payload = response.json()
        if payload.get("scope"):
            row.granted_scopes = _granted(payload)
        if payload.get("refresh_token"):
            row.refresh_token_enc = (
                _fernet(self._settings).encrypt(payload["refresh_token"].encode()).decode()
            )
        self._cached = _Cached(
            payload["access_token"], time.monotonic() + int(payload.get("expires_in", 3600)) - 300
        )
        return self._cached.token

    async def chats(self, row: MailWatchTeams) -> list[dict[str, str]]:
        """The connected account's group chats, by name — where cards can go
        instead of a channel. Read as that account (Chat.ReadBasic)."""
        if not can_chat(row):
            raise TeamsError("Connect the account again to allow group chats.")
        headers = {"Authorization": f"Bearer {await self._token(row)}"}
        url: str | None = f"{GRAPH_BASE}/me/chats"
        params: dict[str, str] | None = {
            "$filter": "chatType eq 'group'", "$select": "id,topic,chatType", "$top": "50",
        }
        out: list[dict[str, str]] = []
        while url and len(out) < 500:
            response = await self._http.get(url, params=params, headers=headers)
            if response.status_code != 200:
                raise TeamsError(f"Microsoft refused the chat list ({response.status_code}).")
            payload = response.json()
            out += [
                {"id": c["id"], "name": c.get("topic") or "(group chat without a name)"}
                for c in payload.get("value", [])
            ]
            url, params = payload.get("@odata.nextLink"), None
        return sorted(out, key=lambda c: c["name"].lower())

    async def choose_chat(self, row: MailWatchTeams, chat_id: str) -> None:
        """Send cards to this group chat, after checking the account is in it."""
        chat = next((c for c in await self.chats(row) if c["id"] == chat_id), None)
        if chat is None:
            raise TeamsError("The connected account is not in that group chat.")
        row.chat_id, row.chat_name = chat["id"], chat["name"]
        row.target_kind = CHAT

    def can_read(self, row: MailWatchTeams) -> bool:
        """Whether this server can open the stored connection. One whose
        session secret differs (a laptop sharing the live database) can't, and
        leaves posting to the server that made it."""
        if not row.refresh_token_enc:
            return False
        try:
            _fernet(self._settings).decrypt(row.refresh_token_enc.encode())
        except InvalidToken:
            return False
        return True

    async def keep_alive(self, row: MailWatchTeams) -> bool:
        """Swap the refresh token for a fresh one when it has gone unused for a
        while. Microsoft drops a refresh token left unused for 90 days, and a
        quiet spell with no negotiations must not cost the connection. True
        when it was renewed."""
        if not self.can_read(row):
            return False
        last = row.last_used_at or row.connected_at
        if last is not None and datetime.now(UTC) - last < KEEP_ALIVE_AFTER:
            return False
        self._cached = None
        try:
            await self._token(row)
        except TeamsError as exc:
            row.last_error = str(exc)[:500]
            logger.warning("mail watch Teams keep-alive: %s", exc)
            return False
        row.last_used_at = datetime.now(UTC)
        return True

    async def post(
        self, row: MailWatchTeams, content_html: str, *, card: dict | None = None,
        test_only: bool = False, mention: Mention | None = None,
    ) -> str:
        """Post to the chosen channel or group chat (the test channel until
        one is chosen); the new message's id. With ``card``, the message is
        that Adaptive Card and ``content_html`` is ignored. ``test_only``
        posts to the test channel whatever is chosen, and leaves the choice
        as it is."""
        url = await self._messages_url(row, test_only)
        if card is not None:
            card = await festive.dress(card)
        message = self._message(row, content_html, card, test_only)
        token = await self._token(row)
        mentioned = self._with_mention(message, row, mention, test_only)
        response = await self._http.post(
            url, headers={"Authorization": f"Bearer {token}"}, json=mentioned
        )
        if response.status_code == 400 and mentioned is not message:
            # A mention Teams won't take (somebody outside the team, say)
            # must not cost the card: posted again without it.
            logger.warning("Teams refused the mention, posting without it: %s", response.text[:200])
            response = await self._http.post(
                url, headers={"Authorization": f"Bearer {token}"}, json=message
            )
        if response.status_code == 401:
            self._cached = None
        if response.status_code >= 400:
            raise TeamsError(f"Teams refused the post ({response.status_code}): {response.text[:300]}")
        row.last_used_at = datetime.now(UTC)
        row.last_error = None
        return str(response.json().get("id") or "")

    async def edit(
        self, row: MailWatchTeams, message_id: str, *, card: dict, test_only: bool = False,
        mention: Mention | None = None,
    ) -> None:
        """Replace a card this account posted with ``card`` — the same
        message, edited in place, where cards go now. A chat message needs
        Chat.ReadWrite; a channel one ChannelMessage.ReadWrite."""
        url = f"{await self._messages_url(row, test_only)}/{message_id}"
        message = self._message(row, "", await festive.dress(card), test_only)
        token = await self._token(row)
        mentioned = self._with_mention(message, row, mention, test_only)
        response = await self._http.patch(
            url, headers={"Authorization": f"Bearer {token}"}, json=mentioned
        )
        if response.status_code == 400 and mentioned is not message:
            response = await self._http.patch(
                url, headers={"Authorization": f"Bearer {token}"}, json=message
            )
        if response.status_code == 401:
            self._cached = None
        if response.status_code == 404:
            raise TeamsError("That card is not where cards go now, so it can't be updated.")
        if response.status_code == 403:
            raise TeamsError(
                "Microsoft won't let the connected account edit its cards here "
                f"(403): {response.text[:200]}"
            )
        if response.status_code >= 400:
            raise TeamsError(f"Teams refused the update ({response.status_code}): {response.text[:300]}")
        row.last_used_at = datetime.now(UTC)
        row.last_error = None

    async def post_message(
        self, row: MailWatchTeams, where: str, message: dict[str, Any]
    ) -> str:
        """Post a ready message to one place, wherever the cards go: ``where``
        is "chats/{id}" or "teams/{id}/channels/{id}".
        TeamsError only when nothing was posted; no answer, or a server error,
        raises httpx.HTTPError, because the message may be there."""
        if where.startswith("chats/") and not can_chat(row):
            raise TeamsError("Posting to a chat needs the Teams account connected again.")
        try:
            token = await self._token(row)
        except httpx.HTTPError as exc:
            raise TeamsError("Microsoft didn't answer the Teams sign-in.") from exc
        response = await self._http.post(
            f"{GRAPH_BASE}/{where}/messages",
            headers={"Authorization": f"Bearer {token}"}, json=message, timeout=60,
        )
        if response.status_code == 401:
            self._cached = None
        if response.status_code >= 500:
            response.raise_for_status()
        if response.status_code >= 400:
            raise TeamsError(f"Teams refused the post ({response.status_code}): {response.text[:300]}")
        row.last_used_at = datetime.now(UTC)
        return str(response.json().get("id") or "")

    async def chat_with(self, row: MailWatchTeams, person_id: str) -> str:
        """The connected account's one-to-one chat with a person (their
        directory id): Graph gives back the existing one."""
        if not can_chat(row) or not row.account_id:
            raise TeamsError("Posting to a chat needs the Teams account connected again.")
        try:
            response = await self._http.post(
                f"{GRAPH_BASE}/chats",
                headers={"Authorization": f"Bearer {await self._token(row)}"},
                json={"chatType": "oneOnOne", "members": [{
                    "@odata.type": "#microsoft.graph.aadUserConversationMember",
                    "roles": ["owner"],
                    "user@odata.bind": f"{GRAPH_BASE}/users('{who}')",
                } for who in (row.account_id, person_id)]},
            )
        except httpx.HTTPError as exc:
            raise TeamsError("Teams didn't answer.") from exc
        if response.status_code >= 400:
            raise TeamsError(f"Teams refused the chat ({response.status_code}): {response.text[:300]}")
        return str(response.json()["id"])

    async def in_team(self, row: MailWatchTeams, team_id: str) -> bool | None:
        """Whether the connected account is a member of the team, without
        which Teams refuses its posts; None when Microsoft won't say."""
        try:
            response = await self._http.get(
                f"{GRAPH_BASE}/me/joinedTeams", params={"$select": "id"},
                headers={"Authorization": f"Bearer {await self._token(row)}"},
            )
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        return any(t["id"] == team_id for t in response.json().get("value", []))

    async def _messages_url(self, row: MailWatchTeams, test_only: bool) -> str:
        """Where cards are posted: the chosen group chat or channel, or the
        test channel for a test-only card."""
        to_chat = not test_only and row.target_kind == CHAT and bool(row.chat_id)
        if to_chat and not can_chat(row):
            raise TeamsError("Posting to a group chat needs the account connected again.")
        if to_chat:
            return f"{GRAPH_BASE}/chats/{row.chat_id}/messages"
        if test_only:
            if self._test_ids is None:
                self._test_ids = await _test_channel(self._graph)
            team_id, _, channel_id, _ = self._test_ids
        else:
            if not row.channel_id or not row.team_id:
                await _resolve_channel(row, self._graph)
            team_id, channel_id = row.team_id, row.channel_id
        return f"{GRAPH_BASE}/teams/{team_id}/channels/{channel_id}/messages"

    def _with_mention(
        self, message: dict[str, Any], row: MailWatchTeams, mention: Mention | None,
        test_only: bool,
    ) -> dict[str, Any]:
        """The message with an @mention on the line above the card: a person
        by their directory id, or everybody — the whole team the channel
        belongs to, or, in a group chat (Quote Alerts), everyone in the chat.
        The message itself is returned untouched when there is nothing to add."""
        if mention is None:
            return message
        if mention.user_id:
            name = mention.name
            mentioned: dict[str, Any] = {"user": {
                "id": mention.user_id, "displayName": name, "userIdentityType": "aadUser",
            }}
        elif not test_only and row.target_kind == CHAT and row.chat_id:
            name = "Everyone"
            mentioned = {"conversation": {
                "id": row.chat_id, "displayName": name, "conversationIdentityType": "chat",
            }}
        else:
            if test_only and self._test_ids is not None:
                team_id, team_name = self._test_ids[0], self._test_ids[1]
            else:
                team_id, team_name = row.team_id, row.team_name
            if not team_id:
                return message
            name = team_name or "team"
            mentioned = {"conversation": {
                "id": team_id, "displayName": name, "conversationIdentityType": "team",
            }}
        body = message["body"]["content"]
        return {
            **message,
            "body": {"contentType": "html", "content": f'<at id="0">{_e(name)}</at> {body}'},
            "mentions": [{"id": 0, "mentionText": name, "mentioned": mentioned}],
        }

    @staticmethod
    def _message(
        row: MailWatchTeams, content_html: str, card: dict | None, test_only: bool
    ) -> dict[str, Any]:
        if card is None:
            return {"body": {"contentType": "html", "content": content_html}}
        if not test_only and not is_test_channel(row):
            # A real channel: no TESTING banner.
            card = {**card, "body": [b for b in card.get("body", []) if b.get("id") != "testing"]}
        attachment_id = uuid.uuid4().hex
        return {
            "body": {
                "contentType": "html",
                "content": f'<attachment id="{attachment_id}"></attachment>',
            },
            "attachments": [
                {
                    "id": attachment_id,
                    "contentType": "application/vnd.microsoft.card.adaptive",
                    "content": json.dumps(card),
                }
            ],
        }


# ── what a negotiation post says ────────────────────────────────────

_AMOUNT = re.compile(r"\b(?:AED|USD|EUR|GBP|SAR|QAR|OMR)\s?[\d,]+(?:\.\d+)?", re.I)
_BOILERPLATE = re.compile(
    r"(You are receiving this email|This message has one or more attachments|Click Here|"
    r"For details about this event|Please visit the)",
    re.I,
)


def ask_of(body: str | None) -> tuple[str, str, list[str]]:
    """(the CEO's own note above the forward, what the customer wrote, amounts)."""
    text = body or ""
    note = ""
    header = re.search(r"^_{5,}|^\s*From:\s", text, re.M)
    if header:
        note = re.sub(r"\s+", " ", text[: header.start()]).strip()
    subject = re.search(r"^\s*Subject:.*$", text, re.M)
    rest = text[subject.end():] if subject else text
    cut = _BOILERPLATE.search(rest)
    if cut:
        rest = rest[: cut.start()]
    rest = re.sub(r"\s+", " ", rest).strip()
    return note[:300], rest[:700], list(dict.fromkeys(_AMOUNT.findall(rest)))


def _e(value: Any) -> str:
    return html.escape(str(value)) if value not in (None, "") else "—"


#: Remarks lines shown on the card, newest last, as the list keeps them.
REMARK_LINES: Final = 12

#: Files listed per tab at most; the rest are a click away in the folder.
FILE_ROWS: Final = 6

#: Put on the banner's image addresses. Teams fetches card images through
#: its own proxy, which keeps what it got — the site's page, for an image not
#: yet deployed — so a changed or newly deployed image needs a new number.
CARD_IMAGES_VERSION: Final = "2"

#: Teams refuses a message over 28 KB; the card keeps under this, leaving
#: room for the message around it.
CARD_BYTES: Final = 26_000

#: A person's photo goes in the card itself; a bigger one is left out, to
#: keep the card under Teams' limit.
PHOTO_BYTES: Final = 9_000

#: Wide clients get columns, narrow ones (phones, a narrow pane) get rows.
WIDE: Final = "atLeast:standard"
NARROW: Final = "atMost:narrow"

_FILE_ICONS: Final = {
    "pdf": "DocumentPdf", "xls": "DocumentTable", "xlsx": "DocumentTable",
    "csv": "DocumentTable", "doc": "DocumentText", "docx": "DocumentText",
    "png": "Image", "jpg": "Image", "jpeg": "Image", "zip": "FolderZip",
    "msg": "Mail", "eml": "Mail",
}


def _v(value: Any) -> str:
    """A card value: plain text, never empty."""
    return str(value).strip() if value not in (None, "") else "—"


def _when(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        pass
    # The app's copy of the list can give "2026-06-04T10:06:54+00:00T00:00:00Z".
    try:
        return datetime.fromisoformat((value or "")[:10]).replace(tzinfo=UTC)
    except ValueError:
        return None


def _day(value: str | None) -> str:
    """An ISO date or time from the list as "21 Oct 2026"."""
    when = _when(value)
    return when.strftime("%d %b %Y") if when else _v(value)


def _text(value: str, **extra: Any) -> dict[str, Any]:
    return {"type": "TextBlock", "text": value, "wrap": True, **extra}


def _caption(value: str, **extra: Any) -> dict[str, Any]:
    """The grey name above a value, as in "Account / Fabrikam"."""
    return _text(value, isSubtle=True, **extra)


def _icon(name: str, *, size: str = "xSmall", color: str = "Default", filled: bool = True,
          **extra: Any) -> dict[str, Any]:
    return {
        "type": "Icon", "name": name, "size": size, "color": color,
        "style": "Filled" if filled else "Regular", **extra,
    }


def _with_icon(icon: dict[str, Any], text: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """An icon and a line of text side by side."""
    return {
        "type": "ColumnSet", **extra,
        "columns": [
            {"type": "Column", "width": "auto", "verticalContentAlignment": "Center",
             "items": [icon]},
            {"type": "Column", "width": "stretch", "verticalContentAlignment": "Center",
             "spacing": "Small", "items": [text]},
        ],
    }


#: Where a list attachment says it came from, as opposed to a folder path.
ATTACHED: Final = "Attached to the task"


def _file_tile(f: TaskFile) -> dict[str, Any]:
    """One file as a clickable tile: its type's icon, its name as a link, and
    where it sits."""
    ext = f.name.rpartition(".")[2].lower() if "." in f.name else ""
    icon = _FILE_ICONS.get(ext, "Document")
    where = ext.upper() or "File"
    if f.where != ATTACHED:
        where += f" · {f.where}"
    if f.modified:
        where += f" · {_day(f.modified)}"
    tile: dict[str, Any] = {
        "type": "Container", "style": "emphasis", "roundedCorners": True, "spacing": "Small",
        "items": [{
            "type": "ColumnSet",
            "columns": [
                {"type": "Column", "width": "auto", "verticalContentAlignment": "Center",
                 "items": [_icon(icon, size="Medium", color="Accent", filled=False)]},
                {
                    "type": "Column", "width": "stretch", "spacing": "Small",
                    "items": [
                        _text(f.name, weight="Bolder", color="Accent" if f.url else "Default",
                              maxLines=2),
                        _caption(where, size="Small", spacing="None"),
                    ],
                },
            ],
        }],
    }
    if f.url:
        tile["selectAction"] = {"type": "Action.OpenUrl", "url": f.url, "tooltip": f.name}
    return tile


def _file_grid(files: list[TaskFile], shown: int) -> list[dict[str, Any]]:
    """Two tiles a row. Built once, not once per width: file links are long,
    and Teams refuses a card over 28 KB."""
    tiles = [_file_tile(f) for f in files[:shown]]
    rows = [
        {
            "type": "ColumnSet", "spacing": "Small",
            "columns": [
                {"type": "Column", "width": 1, "items": [pair]}
                for pair in tiles[i:i + 2]
            ]
            # A lone last tile keeps half the width, as in the rows above it.
            + ([{"type": "Column", "width": 1, "items": []}] if i + 1 == len(tiles) else []),
        }
        for i in range(0, len(tiles), 2)
    ]
    if len(files) > shown:
        rows.append(_caption(f"+{len(files) - shown} more — open the task or its folder",
                             size="Small"))
    return rows


# ── the card's design ───────────────────────────────────────────────
#
# Every card is laid out the same way: a square with the card's key date (the BCD, the day a reply
# came, the order's date); a top line saying what happened; the title; the
# person it is for, with their photo, job title and a Chat button; where the
# tender stands (received → submitted → negotiation → order); then square
# tabs, and the buttons. No customer's words on the face of a card, and no
# note from the CEO.

UAE: Final = ZoneInfo("Asia/Dubai")

#: The work types, read from the tender's own words by this code, no model.
#: A guess, and the card says so: there is nowhere to keep a corrected one.
SUPPLY, PROJECT, STAFFING = "Supply", "Project", "Staffing"
_STAFFING_WORDS: Final = re.compile(
    r"\b(man ?power|staffing|deputation|secondment|outsourc\w*|man[- ]?days?|"
    r"resources? (?:supply|deployment)|on[- ]?site (?:engineers?|technicians?|staff))\b",
    re.I,
)
_PROJECT_WORDS: Final = re.compile(
    r"\b(install\w*|commission\w*|implementation|integration|programming|site works?|"
    r"civil works?|labou?r|turn[- ]?key|design and build|supply and fix\w*|retrofit\w*|"
    r"migration|amc|annual maintenance|maintenance (?:contract|services?)|"
    r"service contract|support services?|erection|dismantl\w*|relocat\w*)\b",
    re.I,
)


def work_type(*texts: str | None) -> str:
    """Supply (products only), Project (products with work on site, or a
    service) or Staffing (people), from the tender's words."""
    text = " ".join(t for t in texts if t)
    if _STAFFING_WORDS.search(text):
        return STAFFING
    if _PROJECT_WORDS.search(text):
        return PROJECT
    return SUPPLY


#: The mark before the work type on a card's top line.
_WORK_MARK: Final = {SUPPLY: "▣", PROJECT: "◆", STAFFING: "●"}


def _runs(*runs: tuple[str, dict[str, Any]], **extra: Any) -> dict[str, Any]:
    """Text in parts, each styled its own way ("18 days" and a grey "RFQ to
    order")."""
    return {"type": "RichTextBlock", **extra,
            "inlines": [{"type": "TextRun", "text": text, **style} for text, style in runs]}


def _work_cell(work: str) -> list[dict[str, Any]]:
    """The work type, and that it is a guess: there is nowhere yet to keep a
    corrected one."""
    return [_runs((work, {"weight": "Bolder", "color": "Accent"}),
                  ("  guessed", {"size": "Small", "isSubtle": True}), spacing="None")]


def _days(n: int) -> str:
    return f"{n} day{'s' if n != 1 else ''}"


def _key_date(when: datetime | date) -> tuple[date, str]:
    """The day, and its time in UAE ("14:00"); the weekday instead for a day
    with no time (the list keeps those at midnight UTC)."""
    if not isinstance(when, datetime):
        return when, when.strftime("%a")
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    utc = when.astimezone(UTC)
    if (utc.hour, utc.minute, utc.second) == (0, 0, 0):
        return utc.date(), utc.strftime("%a")
    local = when.astimezone(UAE)
    return local.date(), local.strftime("%H:%M")


def _short(day: date) -> str:
    return f"{day.day} {day:%b}"


#: A tile's container style and text colour. Never red: on its day a BCD is
#: amber, a cancelled order grey.
_TILE_LOOKS: Final = {
    "plain": ("emphasis", "Default"), "soon": ("warning", "Warning"),
    "reply": ("accent", "Accent"), "won": ("good", "Good"), "stop": ("emphasis", "Default"),
}


def _tile(label: str, big: str, small: str | None, look: str) -> dict[str, Any]:
    """The square on the left: what its date is (BCD, RECEIVED, ORDERED…),
    the day, and the time. As wide as its words."""
    style, colour = _TILE_LOOKS[look]
    return {
        "type": "Column", "width": "auto", "style": style, "roundedCorners": True,
        "verticalContentAlignment": "Center",
        "items": [
            _text(label, size="Small", weight="Bolder", color=colour, isSubtle=True,
                  horizontalAlignment="Center", wrap=False),
            _text(big, size="Medium", weight="Bolder", color=colour, spacing="None",
                  horizontalAlignment="Center", wrap=False),
            *([_text(small, size="Small", color=colour, spacing="None",
                     horizontalAlignment="Center", wrap=False)] if small else []),
        ],
    }


#: What the top line says on its right: text, colour, and an icon or None.
Right = tuple[str, str, str | None]


def _bcd(when: datetime | date | None, *, from_mail: bool = True
         ) -> tuple[dict[str, Any], Right | None]:
    """The BCD square, and the days left for the top line's right."""
    if when is None:
        return _tile("BCD", "Not given", None, "plain"), None
    day, small = _key_date(when)
    if not from_mail:
        return (_tile("BCD", _short(day), "to be set", "soon"),
                ("BCD not in the mail", "Warning", "Timer"))
    days = (day - datetime.now(UAE).date()).days
    if days < 0:
        return (_tile("BCD", _short(day), small, "plain"),
                (f"Closed {_days(-days)} ago", "Default", "Timer"))
    if days == 0:
        return _tile("BCD", "Today", small, "soon"), ("Closes today", "Warning", "Timer")
    soon = days <= 3
    return (_tile("BCD", _short(day), small, "soon" if soon else "plain"),
            (f"{_days(days)} left", "Warning" if soon else "Default", "Timer"))


def _dated(label: str, when: datetime | date | None, look: str) -> dict[str, Any]:
    """A square for the day something came: RECEIVED, CHANGED, CANCELLED."""
    if when is None:
        return _tile(label, "—", None, look)
    day, small = _key_date(when)
    return _tile(label, _short(day), small, look)


def _day_short(value: str | None) -> str:
    """An ISO date or time from the list as "21 Oct"."""
    when = _when(value)
    return _short(_key_date(when)[0]) if when else _v(value)


def _when_text(when: datetime | date | None) -> str:
    """"1 Dec, 12:00" in UAE time; "1 Dec" for a day with no time."""
    if when is None:
        return "—"
    day, small = _key_date(when)
    return _short(day) + ("" if len(small) == 3 else f", {small}")


def _header(tile: dict[str, Any], *, work: str, event: str, right: Right | None,
            title: str, sub: str) -> dict[str, Any]:
    """The tile, then the top line ("◆ PROJECT · NEW TASK", and on its right
    the days left or the like), the title, and the customer line."""
    top: list[dict[str, Any]] = [{
        "type": "Column", "width": "stretch", "verticalContentAlignment": "Center",
        "items": [_runs(
            (f"{_WORK_MARK.get(work, '◆')} {work.upper()}",
             {"size": "Small", "weight": "Bolder", "color": "Accent"}),
            (f"  ·  {event.upper()}", {"size": "Small", "weight": "Bolder", "isSubtle": True}),
        )],
    }]
    if right:
        text, colour, icon = right
        words = _text(text, size="Small", weight="Bolder", color=colour, wrap=False)
        top.append({"type": "Column", "width": "auto", "verticalContentAlignment": "Center",
                    "items": [_with_icon(_icon(icon, size="xxSmall", color=colour), words)
                              if icon else words]})
    return {
        "type": "ColumnSet",
        "columns": [tile, {
            "type": "Column", "width": "stretch", "spacing": "Medium",
            "verticalContentAlignment": "Center",
            "items": [
                {"type": "ColumnSet", "columns": top},
                _text(title, size="Medium", weight="Bolder", maxLines=2, spacing="Small"),
                _caption(sub, size="Small", spacing="None", maxLines=1),
            ],
        }],
    }


#: A notice's bar colour (an image in the frontend's teams/ folder), and the
#: icon and colour it gets instead when there are no images.
_NOTICE_LOOKS: Final = {
    "warning": ("amber", "Warning", "Warning"), "good": ("green", "CheckmarkCircle", "Good"),
    "next": ("purple", "", ""), "changed": ("amber", "", ""), "stop": ("grey", "", ""),
}


def _barred(items: list[dict[str, Any]], look: str) -> dict[str, Any]:
    """A calm grey box with a thin coloured bar down its left edge."""
    bar, icon, colour = _NOTICE_LOOKS[look]
    box: dict[str, Any] = {"type": "Container", "style": "emphasis", "spacing": "Medium",
                           "items": items}
    images = get_settings().teams_card_images_url.rstrip("/")
    if images:
        box["backgroundImage"] = {"url": f"{images}/bar-{bar}.png?v={CARD_IMAGES_VERSION}",
                                  "fillMode": "repeatVertically", "horizontalAlignment": "left"}
    elif icon:
        box["items"] = [_with_icon(_icon(icon, color=colour),
                                   {"type": "Container", "items": items})]
    return box


def _notice(text: str, look: str = "warning") -> dict[str, Any]:
    return _barred([_text(text, size="Small")], look)


def _away(holder: str | None, away: str) -> dict[str, Any]:
    """The task's holder can't take this: said, with why, and that the whole
    team is mentioned so somebody picks it up. Amber, not red."""
    who = holder or "The task's holder"
    return _notice(f"**{who} can't take this: {away}.** The whole team is mentioned so "
                   "somebody picks it up.")


def _chat_url(email: str, about: str | None) -> str:
    """A Teams chat with the person, a line about the task typed in but not
    sent: whoever clicks sends it, or not."""
    query = {"users": email}
    if about:
        query["message"] = f"About: {about}"[:200]
    return "https://teams.microsoft.com/l/chat/0/0?" + urlencode(query, quote_via=quote)


#: Colours for an initials avatar, picked by name, as Teams' own.
_AVATAR_COLOURS: Final = ("#c239b3", "#2f7fd0", "#00a39a", "#8764b8", "#ca5010", "#498205",
                          "#4f6bed", "#b4009e")


@functools.lru_cache(maxsize=128)
def _initials(name: str) -> str | None:
    """A stand-in for somebody with no photo: their initials ("JA" for
    Jasna, "SM" for Sebin Mon) on a colour picked by name, as a small
    picture the card carries itself."""
    words = [w for w in name.split() if w[:1].isalpha()]
    if not words:
        return None
    letters = (words[0][:2] if len(words) == 1 else words[0][0] + words[1][0]).upper()
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:  # pragma: no cover - Pillow comes with reportlab
        return None
    picture = Image.new("RGB", (64, 64), _AVATAR_COLOURS[sum(map(ord, name)) % 8])
    ImageDraw.Draw(picture).text((32, 33), letters, fill="white", anchor="mm",
                                 font=ImageFont.load_default(size=24),
                                 stroke_width=1, stroke_fill="white")
    out = io.BytesIO()
    picture.save(out, "PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()


def _profile(label: str, person: dict[str, str] | None, name: str | None,
             email: str | None, about: str | None) -> dict[str, Any]:
    """Who it is for: their round photo (or initials), then "ASSIGNED TO"
    over their name and their job title and department; Chat on the right."""
    person = person or {}
    shown = person.get("displayName") or _v(name)
    job = " · ".join(v for v in (person.get("jobTitle"), person.get("department")) if v)
    picture = person.get("photo") or _initials(shown)
    columns: list[dict[str, Any]] = []
    if picture:
        columns.append({"type": "Column", "width": "auto", "verticalContentAlignment": "Center",
                        "items": [{"type": "Image", "url": picture, "style": "Person",
                                   "width": "32px", "height": "32px", "altText": shown}]})
    columns.append({
        "type": "Column", "width": "stretch", "verticalContentAlignment": "Center",
        "items": [
            _caption(label.upper(), size="Small", weight="Bolder", maxLines=1),
            _runs((shown, {"weight": "Bolder"}),
                  *([(f"  {job}", {"size": "Small", "isSubtle": True})] if job else []),
                  spacing="None"),
        ],
    })
    if email:
        columns.append({
            "type": "Column", "width": "auto", "verticalContentAlignment": "Center",
            "items": [{"type": "ActionSet", "actions": [{
                "type": "Action.OpenUrl", "title": "Chat", "url": _chat_url(email, about),
                "iconUrl": "icon:Chat", "tooltip": f"Chat with {name or 'them'} in Teams",
            }]}],
        })
    return {"type": "Container", "style": "emphasis", "roundedCorners": True,
            "spacing": "Medium", "items": [{"type": "ColumnSet", "columns": columns}]}


#: A progress step's icon, colour and whether it is filled.
_STEP_LOOKS: Final = {
    "done": ("CheckmarkCircle", "Good", True), "now": ("RadioButton", "Accent", True),
    "next": ("Circle", "Default", False), "won": ("Trophy", "Good", True),
    "skip": ("SubtractCircle", "Default", False), "changed": ("ErrorCircle", "Warning", True),
    "stop": ("DismissCircle", "Default", True),
}
_STEP_STRONG: Final = ("now", "won", "changed", "stop")


def _progress(steps: list[tuple[str, str]]) -> dict[str, Any]:
    """Where the tender stands, in one slim bordered strip: a green tick
    done, a purple dot now, an empty circle to come, a dash skipped, an
    amber "!" changed, a grey cross cancelled — and a line between, as long
    as there is room. A narrow card gets the steps as words."""
    columns: list[dict[str, Any]] = []
    for i, (name, state) in enumerate(steps):
        if i:
            columns.append(_joint(done=state != "next"))
        icon, colour, filled = _STEP_LOOKS[state]
        columns += [
            {"type": "Column", "width": "auto", "spacing": "Small" if i else "None",
             "verticalContentAlignment": "Center",
             "items": [_icon(icon, size="xxSmall", color=colour, filled=filled)]},
            {"type": "Column", "width": "auto", "spacing": "Small",
             "verticalContentAlignment": "Center",
             # Wraps rather than turning into "…" on a narrow card.
             "items": [_text(name, size="Small",
                             weight="Bolder" if state in _STEP_STRONG else "Default",
                             color={"now": "Accent", "won": "Good",
                                    "changed": "Warning"}.get(state, "Default"),
                             isSubtle=state in ("next", "skip"))]},
        ]
    words = " → ".join(f"**{n}**" if s in _STEP_STRONG else n for n, s in steps)
    return {"type": "Container", "showBorder": True, "roundedCorners": True,
            "spacing": "Medium", "items": [
                {"type": "ColumnSet", "targetWidth": WIDE, "columns": columns},
                _text(words, size="Small", targetWidth=NARROW),
            ]}


def _joint(*, done: bool) -> dict[str, Any]:
    """The line between two steps, filling the room between them: green up
    to where the tender is, grey ahead. A card has no line of its own, so it
    is a thin image (the frontend's teams/ folder) repeated across; without
    those images, the line above an empty box, under one as tall."""
    images = get_settings().teams_card_images_url.rstrip("/")
    if images:
        return {
            "type": "Column", "width": "stretch", "spacing": "Small", "items": [],
            "backgroundImage": {
                "url": f"{images}/line-{'done' if done else 'next'}.png?v={CARD_IMAGES_VERSION}",
                "fillMode": "repeatHorizontally", "verticalAlignment": "center",
            },
        }
    return {
        "type": "Column", "width": "stretch", "spacing": "Small",
        "verticalContentAlignment": "Center",
        "items": [
            {"type": "Container", "minHeight": "8px", "items": []},
            {"type": "Container", "minHeight": "8px", "separator": True, "spacing": "None",
             "items": []},
        ],
    }


def _fresh(stage: str, *, verb: str = "received", was: str | None = None
           ) -> list[tuple[str, str]]:
    """A task just made: received now, the rest to come — after the earlier
    stage's, on a stage change."""
    return [*([(was, "done")] if was else []), (f"{stage} {verb}", "now"),
            ("Submitted", "next"), ("Negotiation", "next"), ("Order", "next")]


def _stages(task: dict[str, Any], *, at: str) -> list[tuple[str, str]]:
    """Where a task on the list stands, for a card about it: a negotiation
    ("reply"), its tender mailed again ("existing"), or an order ("won",
    "changed", "stop"). With no task, what isn't known is left to come."""
    received = f"{task.get('current_type') or 'Enquiry'} received"
    submitted = "submit" in (task.get("submission_status") or "").lower()
    negotiated = (task.get("negotiation") or "").strip().lower() not in ("", "no", "none")
    ordered = bool(task.get("order_status"))
    missed = "skip" if task else "next"
    if at == "reply":
        return [(received, "done"), ("Submitted", "done" if submitted else missed),
                ("Negotiation", "now"), ("Order", "done" if ordered else "next")]
    if at == "existing":
        reached = 3 if ordered else 2 if negotiated else 1 if submitted else 0
        names = [received, "Submitted", "Negotiation", "Order"]
        return [(n, "done" if i < reached or (ordered and i == 3) else
                 "now" if i == reached else "next") for i, n in enumerate(names)]
    last = {"won": ("Order won", "won"), "changed": ("Order changed", "changed"),
            "stop": ("Order cancelled", "stop")}[at]
    return [(received, "done"), ("Submitted", "done" if submitted else missed),
            ("Negotiation", "done" if negotiated else missed), last]


def _next_step(text: str, look: str = "next") -> dict[str, Any]:
    """What to do next, in a calm grey box with a bar: purple, amber for a
    changed order, grey for a cancelled one."""
    return _barred([_text("NEXT", size="Small", weight="Bolder", isSubtle=True),
                    _text(text, size="Small", spacing="None")], look)


Cell = tuple[str, Any] | tuple[str, Any, bool]


def _grid(cells: list[Cell]) -> dict[str, Any]:
    """Captioned values in a bordered grid, three to a row with lines
    between; a wide cell has its row to itself."""
    rows: list[tuple[list[tuple[str, Any]], bool]] = []
    row: list[tuple[str, Any]] = []
    for title, value, *wide in cells:
        if wide and wide[0]:
            if row:
                rows.append((row, False))
                row = []
            rows.append(([(title, value)], True))
            continue
        row.append((title, value))
        if len(row) == 3:
            rows.append((row, False))
            row = []
    if row:
        rows.append((row, False))
    items = []
    for r, (cols, wide) in enumerate(rows):
        columns = [
            {"type": "Column", "width": "stretch", "separator": c > 0,
             "items": [_caption(title, size="Small"),
                       *(value if isinstance(value, list)
                         else [_text(_v(value), spacing="None")])]}
            for c, (title, value) in enumerate(cols)
        ]
        if not wide:
            columns += [{"type": "Column", "width": "stretch", "separator": True, "items": []}
                        for _ in range(3 - len(cols))]
        items.append({"type": "ColumnSet", "separator": r > 0,
                      "spacing": "Small" if r else "None", "columns": columns})
    return {"type": "Container", "showBorder": True, "spacing": "Small", "items": items}


def _with_open(text: str, url: str | None) -> list[dict[str, Any]]:
    """A grid value with an Open button beside it."""
    if not url:
        return [_text(text, spacing="None")]
    return [{"type": "ColumnSet", "spacing": "None", "columns": [
        {"type": "Column", "width": "auto", "verticalContentAlignment": "Center",
         "items": [_text(text)]},
        {"type": "Column", "width": "auto", "spacing": "Small",
         "verticalContentAlignment": "Center",
         "items": [{"type": "ActionSet", "actions": [_link("Open", url, "Open")]}]},
    ]}]


def _mail_files(names: list[str]) -> list[dict[str, Any]]:
    """The mail's attachments, by name: the card has no link to them."""
    return [
        _with_icon(_icon(_FILE_ICONS.get(n.rpartition(".")[2].lower(), "Document"),
                         color="Accent", filled=False), _text(n), spacing="Small")
        for n in names[:15]
    ]


def _files_tab(files: TaskFiles, mail_names: list[str], shown: int
               ) -> tuple[str, str, list[dict[str, Any]]] | None:
    """One Files tab: the task's own (attached, then its folder), then the
    mail's; None when there are none at all."""
    count = len(files.files) + len(mail_names)
    panel: list[dict[str, Any]] = []
    if files.files:
        attached = sum(f.where == ATTACHED for f in files.files)
        where = " · ".join(filter(None, [
            f"{attached} attached to the task" if attached else None,
            f"{len(files.files) - attached} in the task folder"
            if len(files.files) > attached else None,
        ]))
        panel += [_caption(where, size="Small"), *_file_grid(files.files, shown)]
    elif files.attachments_hidden:
        panel.append(_caption("The task has attachments — open the task to see them.",
                              size="Small"))
    if mail_names:
        panel += [_caption(f"{len(mail_names)} from the mail", size="Small",
                           spacing="Medium" if panel else "Default"),
                  *_mail_files(mail_names)]
    if not panel:
        return None
    return ("files", f"Files ({count})" if count else "Files", panel)


def _tabs(tabs: list[tuple[str, str, list[dict[str, Any]]]], opened: int = 0
          ) -> list[dict[str, Any]]:
    """A strip of square tabs side by side, a line between each, the chosen
    one bold with a purple bar under it; and their panels. There is one strip
    per tab, drawn with that tab chosen, so a strip always knows what is
    showing: a click hides this strip and its panel and shows the clicked
    tab's. All in the card (ToggleVisibility), so nothing has to answer — and
    short ids, as Teams caps a card at 28 KB."""
    images = get_settings().teams_card_images_url.rstrip("/")
    out: list[dict[str, Any]] = []
    for a, _ in enumerate(tabs):
        columns = []
        for k, (_, title, _) in enumerate(tabs):
            chosen = k == a
            column: dict[str, Any] = {
                "type": "Column", "width": "stretch", "separator": k > 0, "spacing": "None",
                "verticalContentAlignment": "Center",
                "items": [_text(title, size="Small", weight="Bolder", maxLines=1,
                                horizontalAlignment="Center", isSubtle=not chosen)],
            }
            if images:
                column["style"] = "default" if chosen else "emphasis"
                if chosen:
                    column["backgroundImage"] = {
                        "url": f"{images}/tab-on.png?v={CARD_IMAGES_VERSION}",
                        "fillMode": "repeatHorizontally", "verticalAlignment": "bottom",
                    }
            else:
                column["items"].append(_text("━━━━━━" if chosen else "\u00a0", size="Small",
                                             wrap=False, color="Accent", spacing="None",
                                             horizontalAlignment="Center"))
            if not chosen:
                column["selectAction"] = {
                    "type": "Action.ToggleVisibility",
                    "targetElements": [f"s{a}", f"p{a}", f"s{k}", f"p{k}"],
                }
            columns.append(column)
        strip: dict[str, Any] = {"type": "Container", "id": f"s{a}", "isVisible": a == opened,
                                 "spacing": "Medium",
                                 "items": [{"type": "ColumnSet", "columns": columns}]}
        if not images:
            strip["style"] = "emphasis"
        out.append(strip)
    for k, (_, _, panel) in enumerate(tabs):
        out.append({"type": "Container", "id": f"p{k}", "isVisible": k == opened,
                    "spacing": "Small", "items": panel})
    return out


def _link(title: str, url: str, icon: str, *, main: bool = False) -> dict[str, Any]:
    action = {"type": "Action.OpenUrl", "title": title, "url": url, "iconUrl": f"icon:{icon}"}
    if main:
        action["style"] = "positive"
    return action


def create_quote_url(item_id: str) -> str:
    """Quote requests, with "Create a quote with the agent" open on this
    task. Production's address: a card reaches people whichever server sent
    it."""
    return (f"{get_settings().followup_link_url.rstrip('/')}/quote-requests"
            f"?create={quote(str(item_id))}")


def _designed(*, top: list[dict[str, Any]], inner: list[dict[str, Any]], ai: bool,
              actions: list[dict[str, Any]]) -> dict[str, Any]:
    """The card: the TESTING note and a won order's banner on top, then the
    rest, the footer, the buttons."""
    card: dict[str, Any] = {
        "type": "AdaptiveCard",
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "version": "1.5",
        "msteams": {"width": "Full"},
        "body": [*top, {"type": "Container", "spacing": "Medium", "items": inner},
                 *_footer(ai=ai)],
    }
    if actions:
        card["actions"] = actions
    return card


def negotiation_card(
    mail: WatchedMail,
    files: TaskFiles | None = None,
    people: dict[str, dict[str, str]] | None = None,
    *,
    existing: bool = False,
    away: str | None = None,
) -> dict[str, Any]:
    """The card, with as many files as fit under Teams' size limit.

    ``existing``: the same card for a new-tender mail whose tender is already
    on the list — no task is made, and the card says the match was found."""
    shown = FILE_ROWS
    while True:
        card = _negotiation_card(mail, files, people, shown, existing=existing, away=away)
        if shown == 0 or len(json.dumps(card, ensure_ascii=False)) <= CARD_BYTES:
            return card
        shown -= 1


def _negotiation_card(
    mail: WatchedMail,
    files: TaskFiles | None,
    people: dict[str, dict[str, str]] | None,
    shown: int,
    *,
    existing: bool = False,
    away: str | None = None,
) -> dict[str, Any]:
    """The Teams post for a negotiation: the day the reply came, the task
    and its owner, where the tender stands; then tabs — the task, its files,
    its remarks, and the customer's message (the only place their words are).

    ``existing``: a new-tender mail whose tender is already on the list — no
    task is made; the card says so, with the BCD in the square."""
    task = mail.task or {}
    files = files or TaskFiles()
    people = people or {}
    _, ask, amounts = ask_of(mail.body)
    refs = " · ".join(mail.reference_numbers) or "no reference"
    customer = _v(mail.customer or task.get("customer"))
    title = _v(task.get("title") or mail.title or mail.subject)
    work = work_type(task.get("title"), mail.title, mail.subject)
    bcd = _when(task.get("bid_closing_date"))
    if existing:
        tile, right = _bcd(bcd)
        event = "Already on the list"
    else:
        tile = _dated("RECEIVED", mail.received_at, "reply")
        right = (f"Quote {task['quote_no']}", "Default", None) if task.get("quote_no") else None
        event = "Negotiation"

    inner: list[dict[str, Any]] = [
        _header(tile, work=work, event=event, right=right, title=title, sub=f"{customer} · {refs}"),
    ]
    if existing:
        inner.append(_notice(
            "**This tender is already on the Proposals list.** No new task was made. "
            f"Matched by {mail.match_reason or 'reference'}.", "good",
        ))
    if not task:
        inner.append(_notice(
            "**No task found on the Proposals list for this "
            + ("tender" if existing else "negotiation")
            + ".** Please check which task it belongs to."
        ))
    else:
        if away:
            inner.append(_away(task.get("assignee"), away))
        inner.append(_profile(
            "Task owner", people.get((task.get("assignee_email") or "").lower()),
            task.get("assignee"), task.get("assignee_email"), title,
        ))
    inner.append(_progress(_stages(task, at="existing" if existing else "reply")))

    tabs: list[tuple[str, str, list[dict[str, Any]]]] = []
    if task:
        status = _v(task.get("status"))
        if task.get("submission_status"):
            status += f" · {task['submission_status']}"
        listed = ("Proposals list",
                  _with_open(f"#{task.get('item_id') or '—'}", task.get("url")))
        tabs.append(("task", "Task", [_grid([
            ("Status", status), ("Stage", task.get("current_type")),
            ("Work type", _work_cell(work)),
            ("Created", _day_short(task.get("created_at"))), ("Quote no.", task.get("quote_no")),
            listed,
            *([("Negotiation so far", task["negotiation"], True)]
              if task.get("negotiation") else []),
            *([("Order status", task["order_status"], True)] if task.get("order_status") else []),
        ] if existing else [
            ("Status", status), ("Quote no.", task.get("quote_no")),
            ("Work type", _work_cell(work)),
            ("BCD", _when_text(bcd)), ("Created", _day_short(task.get("created_at"))), listed,
            ("Negotiation so far", task.get("negotiation"), True),
            *([("Order status", task["order_status"], True)] if task.get("order_status") else []),
        ])]))
        if tab := _files_tab(files, [] if existing else mail.attachment_names or [], shown):
            tabs.append(tab)
    remarks = [line.strip() for line in (task.get("remarks") or "").splitlines() if line.strip()]
    if remarks:
        lines = remarks[-REMARK_LINES:]
        panel = [_text(f"• {line}", spacing="Small") for line in lines]
        if len(remarks) > len(lines):
            panel.insert(0, _caption("Earlier remarks are on the task.", size="Small"))
        tabs.append(("remarks", f"Remarks ({len(remarks)})", panel))
    if not existing:
        when = _when_text(mail.received_at)
        panel = [
            _text(f"“{ask}”" if ask else "The mail had no message text.", isSubtle=not ask),
            *([_with_icon(_icon("Money", color="Good"),
                          _text("  ·  ".join(amounts), weight="Bolder"))] if amounts else []),
            _caption(f"{customer} · {when} UAE", size="Small"),
        ]
        tabs.append(("message", "Message", panel))
    if tabs:
        inner += _tabs(tabs)

    actions = []
    if task.get("url"):
        actions.append(_link("Open task", task["url"], "Open", main=True))
    if files.folder_url:
        actions.append(_link("Folder", files.folder_url, "Folder"))
    return _designed(
        top=_testing_note("Posted to the test channel only; nothing is written anywhere."),
        inner=inner, ai=_ai_helped(mail), actions=actions,
    )


# ── what a new-tender post says ─────────────────────────────────────


def new_tender_card(
    mail: WatchedMail,
    task: MailWatchTestTask,
    files: TaskFiles | None = None,
    people: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """The card, with as many of the earlier task's files as fit."""
    shown = FILE_ROWS
    while True:
        card = _new_tender_card(mail, task, files, people, shown)
        if shown == 0 or len(json.dumps(card, ensure_ascii=False)) <= CARD_BYTES:
            return card
        shown -= 1


def _new_tender_card(
    mail: WatchedMail,
    task: MailWatchTestTask,
    files: TaskFiles | None,
    people: dict[str, dict[str, str]] | None,
    shown: int,
) -> dict[str, Any]:
    """The Teams post for a new tender: its BCD, who it went to, where it
    stands (just received); then tabs — the task as it went on the list, the
    mail's files, and the team's standing (or, on a stage change, the earlier
    task and its files). Why it went to that person is not said: the card
    for a task added by hand says that one."""
    files = files or TaskFiles()
    people = people or {}
    earlier = mail.task or {}
    found = task.action == "match_found"
    # A match found is shown as a stage change is: the earlier task and its files.
    staged = task.action == "stage_change" or found
    customer = _v(mail.customer or task.end_user)
    refs = " · ".join([*mail.reference_numbers, *([mail.ariba_doc] if mail.ariba_doc else [])])
    stage = (mail.stage or "").upper() or "Tender"
    was = (task.previous_stage or "?").upper()
    title = _v(mail.title or task.title)
    work = work_type(mail.title, task.title, mail.subject)
    event = (f"{was} → {stage}" if staged and not found else
             "New task · match found" if found else "New task")
    tile, right = _bcd(task.bcd, from_mail=mail.closing_at is not None)

    inner: list[dict[str, Any]] = [
        _header(tile, work=work, event=event, right=right, title=title,
                sub=f"{customer} · {refs or 'no reference'}"),
    ]
    if task.action == "unsure":
        closest = assign.closest_task(mail)
        inner.append(_notice(
            f"**Match unsure.** Check this is not {closest or 'an earlier task'}."
        ))
    inner += [
        _profile("Assigned to", people.get((task.assigned_to_email or "").lower()),
                 task.assigned_to_name, task.assigned_to_email, title),
        _progress(_fresh(stage, was=was if staged and not found else None)),
    ]

    listed = (f"#{task.list_item_id}" + ("" if _in_real_list(task) else " (Test list)")
              if task.list_item_id else "Kept in the app only")
    tabs: list[tuple[str, str, list[dict[str, Any]]]] = [("task", "Task", [_grid([
        ("Status", task.status),
        ("Stage", f"{task.current_type or stage}" + (f" (was {was})" if staged and not found
                                                    else "")),
        ("Work type", _work_cell(work)),
        ("End user", task.end_user),
        ("Start", task.start_date and _short(_key_date(task.start_date)[0])),
        ("Proposals list", _with_open(listed, task.list_item_url)),
        *([("Previous owner", task.previous_owner)] if task.previous_owner else []),
        ("Remarks", task.remarks, True),
    ])])]
    if tab := _files_tab(TaskFiles(), mail.attachment_names or [], shown):
        tabs.append(tab)
    if staged:
        status = _v(earlier.get("status"))
        if earlier.get("submission_status"):
            status += f" · {earlier['submission_status']}"
        panel: list[dict[str, Any]] = [_grid([
            ("Quote no.", earlier.get("quote_no")),
            ("Status", [_text(status, spacing="None",
                              color="Good" if "submit" in status.lower() else "Default")]),
            ("Created", _day_short(earlier.get("created_at"))),
            ("Task", task.previous_title, True),
            ("Owner", earlier.get("assignee")),
            ("Stage", was),
        ])]
        if files.files:
            panel += [_caption(f"Its files ({len(files.files)})", size="Small",
                               spacing="Medium"), *_file_grid(files.files, shown)]
        elif files.attachments_hidden:
            panel.append(_caption("It has attachments — open the task to see them.",
                                  size="Small"))
        tabs.append(("earlier", "Earlier task", panel))
    elif task.standing:
        tabs.append(("standing", "Presale standing",
                     [_standing_row(person) for person in task.standing]))
    # A stage change opens on the earlier task: what was done on it matters most.
    inner += _tabs(tabs, opened=len(tabs) - 1 if staged and not found else 0)

    actions = []
    if task.list_item_id and _in_real_list(task):
        actions.append(_link("Create quote with agent", create_quote_url(task.list_item_id),
                             "Sparkle", main=True))
    if task.list_item_url:
        actions.append(_link("Open task" if _in_real_list(task) else "Open in Proposals Test",
                             task.list_item_url, "Open", main=not actions))
    if staged and earlier.get("url"):
        actions.append(_link("Earlier task", earlier["url"], "History"))
    return _designed(
        top=_testing_note(
            "Posted to the test channel. The task is created in the real Proposals list."
            if _in_real_list(task) else
            "The task is created in the Proposals Test list (Test site), not the real list."
            if task.list_item_id else
            "The task is kept in the app only, not written to any list."
        ),
        inner=inner, ai=_ai_helped(mail), actions=actions,
    )


# ── what an order post says ─────────────────────────────────────────


def order_card(
    mail: WatchedMail,
    order: Order,
    task: dict[str, Any] | None,
    files: TaskFiles | None = None,
    people: dict[str, dict[str, str]] | None = None,
    *,
    away: str | None = None,
) -> dict[str, Any]:
    """The card, with as many of the task's files as fit."""
    shown = FILE_ROWS
    while True:
        card = _order_card(mail, order, task, files, people, shown, away=away)
        if shown == 0 or len(json.dumps(card, ensure_ascii=False)) <= CARD_BYTES:
            return card
        shown -= 1


def _money(order: Order) -> str:
    if not order.amount:
        return "—"
    return f"{order.currency} {order.amount}" if order.currency else order.amount


def _ordered_on(order: Order, mail: WatchedMail) -> str:
    """The order date as the network gives it ("29 Oct 2026 9:55:13 AM
    GMT+04:00"), as a day; the mail's arrival when it gives none."""
    if order.order_date and (m := re.match(r"\d{1,2} \w{3} \d{4}", order.order_date)):
        return m.group(0)
    return mail.received_at.strftime("%d %b %Y") if mail.received_at else "—"


def _won_in(task: dict[str, Any], order: Order, mail: WatchedMail) -> str | None:
    """From the task's start to the order, as "12 days"; None when either
    date is unknown."""
    start = _when(task.get("created_at"))
    try:
        end = datetime.strptime(_ordered_on(order, mail), "%d %b %Y").date()
    except ValueError:
        return None
    if start is None or end < start.date():
        return None
    days = (end - start.date()).days
    return "Same day" if days == 0 else f"{days} day{'s' if days != 1 else ''}"


def _congrats(name: str | None, customer: str, value: str) -> dict[str, Any]:
    """The top of a won order's card, one compact band: a party popper,
    congratulations to whoever's task it was, and the order's value on the
    right. With ``teams_card_images_url`` the band is a violet image, the
    same in light and dark Teams, so its text is white; without it, the CDN
    popper on a plain band in the theme's own colours."""
    who = name.split()[0] if name and name.split() else None
    settings = get_settings()
    images = settings.teams_card_images_url.rstrip("/")
    light = {"color": "Light"} if images else {}
    popper = (f"{images}/popper-left.png?v={CARD_IMAGES_VERSION}" if images
              else settings.teams_card_popper_url)
    banner: dict[str, Any] = {
        # Under the image, "accent" only shows if it can't be fetched.
        "type": "Container", "style": "accent", "bleed": True, "spacing": "None",
    }
    if images:
        banner["backgroundImage"] = {
            "url": f"{images}/banner.jpg?v={CARD_IMAGES_VERSION}", "fillMode": "cover",
            "horizontalAlignment": "center", "verticalAlignment": "center",
        }
    return {
        **banner,
        "items": [{
            "type": "ColumnSet",
            "columns": [
                {"type": "Column", "width": "auto", "verticalContentAlignment": "Center",
                 "items": [{"type": "Image", "url": popper, "width": "40px",
                            "altText": "Party popper"}]},
                {
                    "type": "Column", "width": "stretch", "verticalContentAlignment": "Center",
                    "items": [
                        _text(f"Congratulations, {who or 'team'}!", size="Medium",
                              weight="Bolder", **light),
                        _text(
                            (f"Your quote won an order from **{customer}**." if who
                             else f"We've won an order from **{customer}**."),
                            size="Small", spacing="None", **light,
                        ),
                    ],
                },
                {"type": "Column", "width": "auto", "verticalContentAlignment": "Center",
                 "items": [_text(value, size="Large", weight="Bolder", wrap=False, **light)]},
            ],
        }],
    }


def _order_tile(order: Order, mail: WatchedMail, *, cancelled: bool, changed: bool
                ) -> dict[str, Any]:
    """A won order's square is its order date — with the time when the
    network gives it in UAE time; a changed or cancelled one's, the day the
    mail came."""
    if cancelled:
        return _dated("CANCELLED", mail.received_at, "stop")
    if changed:
        return _dated("CHANGED", mail.received_at, "soon")
    try:
        day = datetime.strptime(_ordered_on(order, mail), "%d %b %Y").date()
    except ValueError:
        return _dated("ORDERED", mail.received_at, "won")
    at = re.search(r"\b(\d{1,2}):(\d{2})(?::\d{2})?\s*([AP]M)?\s*GMT\+04", order.order_date or "")
    if at:
        hour = int(at[1]) % 12 + (12 if at[3] == "PM" else 0) if at[3] else int(at[1])
        return _tile("ORDERED", _short(day), f"{hour:02d}:{at[2]}", "won")
    return _tile("ORDERED", _short(day), day.strftime("%a"), "won")


def _order_card(
    mail: WatchedMail,
    order: Order,
    task: dict[str, Any] | None,
    files: TaskFiles | None,
    people: dict[str, dict[str, str]] | None,
    shown: int,
    *,
    away: str | None = None,
) -> dict[str, Any]:
    """The Teams post for a customer's order. A new order opens with
    congratulations to whoever's task won it — party poppers, the order's
    value. Then the order's day, the task and its owner, the terms, how far
    the tender came — now at the order; what to do next; then tabs — the
    order in full, the task, its files and the mail's. The customer's words
    are not on it."""
    task = task or {}
    files = files or TaskFiles()
    people = people or {}
    customer = _v(order.customer or mail.customer or task.get("customer"))
    number = f"PO {order.number}" if order.number else "Purchase order"
    on_network = "ariba" in (mail.original_sender or "").lower()
    cancelled = mail.kind == ORDER_CANCELLED or order.status == "Cancelled"
    changed = not cancelled and (mail.kind == ORDER_CHANGED or order.status == "Changed")
    won = not cancelled and not changed
    buyer = order.buyer if order.buyer and order.buyer != customer else None
    person = people.get((task.get("assignee_email") or "").lower())
    title = _v(task.get("title") or order.project or f"Order from {customer}")
    work = work_type(task.get("title"), order.project, order.header)

    top = _testing_note("Order cards go to the test channel only; nothing is written anywhere.")
    if won:
        top.append(_congrats(
            ((person or {}).get("displayName") or task.get("assignee")) if task else None,
            customer, _money(order),
        ))
    right: Right | None = (
        None if cancelled else
        (f"Version {order.version}", "Warning", None) if changed and order.version else
        None if changed else
        ("SAP Business Network", "Default", None) if on_network else None
    )
    event = "Order cancelled" if cancelled else "Order changed" if changed else "Purchase order"
    inner: list[dict[str, Any]] = [_header(
        _order_tile(order, mail, cancelled=cancelled, changed=changed),
        work=work, event=event, right=right, title=title,
        sub=" · ".join(filter(None, [customer, number, buyer])),
    )]
    if not task:
        inner.append(_notice(
            "**No task on the Proposals list carries this order's tender, PR or order "
            "number.** Please check whose order it is."
        ))
    else:
        if away:
            inner.append(_away(task.get("assignee"), away))
        inner.append(_profile(
            "Won by" if won else "Task owner", person, task.get("assignee"),
            task.get("assignee_email"), title,
        ))
    took = _won_in(task, order, mail) if won and task else None
    inner.append(_grid([
        *([] if won else [("Value", [_text(f"**{_money(order)}**", spacing="None")])]),
        ("Payment terms", order.payment_terms),
        ("Quote no.", task.get("quote_no")),
        *([("Won in", [_runs(
            (took, {}),
            (f"  {task.get('current_type') or 'Enquiry'} to order",
             {"size": "Small", "isSubtle": True}),
            spacing="None",
        )])] if took else []),
    ]))
    inner.append(_progress(_stages(task, at="won" if won else "changed" if changed else "stop")))

    if cancelled:
        inner.append(_next_step(
            "The customer **cancelled** this order. Stop any purchase made for it.", "stop"))
    elif changed:
        inner.append(_next_step(
            "The customer **changed** this order"
            + (f" (version {order.version})" if order.version else "")
            + ". Check what changed before confirming it.", "changed"))
    elif on_network:
        inner.append(_next_step(
            "Confirm this order on SAP Business Network, then raise the purchase."))
    else:
        inner.append(_next_step("Acknowledge the order to the customer, then raise the purchase."))

    refs = [*(f"RFQ {n}" for n in order.tenders), *(f"PR {n}" for n in order.prs)]
    # The value and terms are above the tabs: not again here.
    order_cells: list[Cell] = [
        (t, v) for t, v in (
            ("Order no.", order.number), ("Status", order.status),
            ("Version", order.version), ("Customer", order.customer or mail.customer),
            ("Ordered by", order.buyer), ("Ordered on", _ordered_on(order, mail).lstrip("0")),
        ) if v
    ]
    order_cells += [(t, v, True) for t, v in (
        ("References", " · ".join(refs)), ("Project", order.project),
        ("Header text", order.header),
    ) if v]
    tabs: list[tuple[str, str, list[dict[str, Any]]]] = [("order", "Order", [_grid(order_cells)])]
    if task:
        status = _v(task.get("status"))
        if task.get("submission_status"):
            status += f" · {task['submission_status']}"
        tabs.append(("task", "Task", [_grid([
            ("Task", task.get("title"), True),
            ("Status", status),
            ("Quote no.", task.get("quote_no")),
            ("Stage", task.get("current_type")),
            ("Negotiation", task.get("negotiation")),
            ("Created", _day_short(task.get("created_at"))),
            ("Order status", task.get("order_status")),
            ("Proposals list", _with_open(f"#{task.get('item_id') or '—'}", task.get("url"))),
        ])]))
    if tab := _files_tab(files, mail.attachment_names or [], shown):
        tabs.append(tab)
    inner += _tabs(tabs)

    actions = []
    if on_network:
        actions.append(_link("Open SAP Business Network", BUSINESS_NETWORK, "Open", main=True))
    if task.get("url"):
        actions.append(_link("Open task", task["url"], "TaskListLtr", main=not actions))
    if files.folder_url:
        actions.append(_link("Folder", files.folder_url, "Folder"))
    return _designed(top=top, inner=inner, ai=_ai_helped(mail), actions=actions)


def sample_order_card(
    name: str, email: str, people: dict[str, dict[str, str]] | None = None
) -> dict[str, Any]:
    """A made-up order, all TEST text, as its card: what a won order looks
    like, congratulating ``name``. For the sample button on the page."""
    now = datetime.now(UTC)
    mail = WatchedMail(
        category=ORDER, kind=PURCHASE_ORDER, body="", subject="TEST order",
        reference_numbers=["PO TEST-0001"], original_sender="ordersender-prod@ansmtp.ariba.com",
        attachment_names=["TEST-PO-0001.pdf"], received_at=now,
    )
    order = Order(
        number="TEST-0001", status="New", customer="TEST Customer LLC",
        buyer="TEST Buyer Department", amount="1,234.56", currency="AED", version="1",
        payment_terms="TEST Net 30", order_date=now.strftime("%d %b %Y"),
        tenders=["TEST-RFQ-0001"], prs=["TEST-PR-0001"],
        message="TEST — a sample order card with made-up text. Nothing to do.",
    )
    task = {
        "title": "TEST order card — sample task", "assignee": name, "assignee_email": email,
        "created_at": (now - timedelta(days=12)).isoformat(), "current_type": "RFQ",
        "status": "Completed", "submission_status": "Submitted", "negotiation": "Yes",
        "quote_no": "TEST-QT-0001",
    }
    card = order_card(mail, order, task, None, people)
    card["body"] = [
        *_testing_note("A sample card with made-up TEST text — nothing to do."),
        *(b for b in card["body"] if b.get("id") != "testing"),
    ]
    return card


def _po_of(mail: WatchedMail) -> str | None:
    return next((r for r in mail.reference_numbers or [] if r.startswith("PO ")), None)


async def order_group(session: AsyncSession, mail: WatchedMail) -> list[WatchedMail]:
    """The mails about this one order — the purchase order, its short notice,
    a second forward of either — the fullest first: a purchase order before a
    notice, then the earliest."""
    group = [mail]
    po = _po_of(mail)
    if po and mail.received_at is not None:
        group += (
            await session.scalars(
                select(WatchedMail).where(
                    WatchedMail.id != mail.id,
                    WatchedMail.category == ORDER,
                    WatchedMail.kind.in_(ORDER_KINDS),
                    WatchedMail.reference_numbers.overlap([po]),
                    WatchedMail.received_at.between(
                        mail.received_at - ORDER_WINDOW, mail.received_at + ORDER_WINDOW
                    ),
                )
            )
        ).all()
    last = datetime.max.replace(tzinfo=UTC)
    return sorted(group, key=lambda m: (m.kind == ORDER_NOTICE, m.received_at or last))


def merged_order(group: list[WatchedMail]) -> Order:
    """The order as its mails say it together: the first's details, and what
    only the others have (the notice's order date)."""
    readings = [read_order(m.subject, m.body) for m in group]
    out = readings[0]
    for other in readings[1:]:
        for name in out.__dataclass_fields__:
            if not getattr(out, name) and getattr(other, name):
                setattr(out, name, getattr(other, name))
    return out


async def _order_ready(session: AsyncSession, mail: WatchedMail) -> bool:
    """Whether this order mail's card is due now. A notice waits for its
    purchase order, which makes the card and marks the notice posted; it is
    posted itself only when none has come within NOTICE_WAIT."""
    if mail.kind != ORDER_NOTICE:
        return True
    group = await order_group(session, mail)
    if group[0].kind != ORDER_NOTICE:
        return False
    return mail.received_at is None or datetime.now(UTC) - mail.received_at >= NOTICE_WAIT


def _standing_row(person: dict[str, Any]) -> dict[str, Any]:
    """One person in the team's standing: rank, name and labels, and what
    shapes their share — open work, capacity, the ceiling on open tasks."""
    first = person.get("rank") == 1
    labels = person.get("labels") or []
    capacity = person.get("capacity")
    limit = person.get("limit")
    share = (f"Capacity {capacity:g}" if capacity is not None else "Capacity —") + " · " + (
        f"Limit {limit} open" if limit is not None else "No limit"
    )
    tags: dict[str, Any] = (
        {
            "type": "ColumnSet", "spacing": "Small",
            "columns": [
                {"type": "Column", "width": "auto", "spacing": "Small", "items": [{
                    "type": "Badge", "text": label, "size": "Medium", "shape": "Rounded",
                    "style": "Informative", "appearance": "Tint",
                    "fallback": _caption(label, size="Small"),
                }]}
                for label in labels[:4]
            ],
        }
        if labels else _caption("No labels", size="Small", spacing="None")
    )
    return {
        "type": "Container", "spacing": "Small", "roundedCorners": True,
        "style": "emphasis" if first else "default",
        "items": [{
            "type": "ColumnSet",
            "columns": [
                {"type": "Column", "width": "auto", "verticalContentAlignment": "Center",
                 "items": [_text(f"#{person.get('rank')}", size="Medium", weight="Bolder",
                                 color="Good" if first else "Default")]},
                {"type": "Column", "width": "stretch", "verticalContentAlignment": "Center",
                 "items": [_text(_v(person.get("name")), weight="Bolder"), tags]},
                {"type": "Column", "width": "auto", "verticalContentAlignment": "Center",
                 "items": [
                     _text(f"{person.get('active', 0)} active · {person.get('open', 0)} open",
                           size="Small", horizontalAlignment="Right"),
                     _caption(share, size="Small", spacing="None", horizontalAlignment="Right"),
                 ]},
            ],
        }],
    }


def _footer(*, ai: bool) -> list[dict[str, Any]]:
    """Only when a model had a hand in the card, a line at its foot saying
    so; the post itself says who sent it."""
    if not ai:
        return []
    return [{"type": "Container", "spacing": "Medium", "items": [_with_icon(
        _icon("Sparkle", size="xxSmall", color="Accent"),
        _caption("A model helped read this mail. Please check before acting on it.",
                 size="Small"),
    )]}]


def _in_real_list(task: MailWatchTestTask) -> bool:
    return bool(task.list_id) and task.list_id == get_settings().sharepoint_proposals_list_id


def _list_name(task: MailWatchTestTask) -> str:
    return "Proposals" if _in_real_list(task) else "Proposals Test"


def _ai_helped(mail: WatchedMail) -> bool:
    """Whether a model read the mail or picked its task."""
    return mail.decided_by == "model" or mail.match_method == "model"


def destination(row: MailWatchTeams) -> str:
    """Where cards go, as a person would say it."""
    if row.target_kind == CHAT and row.chat_id:
        return f"the group chat {row.chat_name or ''}".strip()
    return f"{row.team_name or TEST_CHANNEL[0]} → {row.channel_name or TEST_CHANNEL[1]}"


def _testing_note(detail: str) -> list[dict[str, Any]]:
    """The banner at the top of a card; taken off when it is posted to a
    channel other than the test one (:meth:`TeamsPoster.post`)."""
    return [{
        "type": "Container", "id": "testing", "style": "warning", "bleed": True,
        "items": [_with_icon(
            _icon("Beaker", color="Warning"),
            _text(f"**TESTING** — {detail}", size="Small"),
        )],
    }]


def test_html(row: MailWatchTeams) -> str:
    return (
        ("<p><b>TESTING</b></p>" if is_test_channel(row) else "")
        + "<p><b>Hamdaz ERP — Teams connection test</b></p>"
        f"<p>Posted as {_e(row.account_name)} to {_e(destination(row))}. "
        "Negotiation updates from the CEO's mail will appear here.</p>"
    )


async def post_mail(
    session: AsyncSession, mail: WatchedMail, *, poster: TeamsPoster, settings: Settings
) -> str:
    """Post one mail's card now — a negotiation, an order, or a new tender
    with its test task — and record it on the mail. An order's card covers
    the other mails about the same order, which are recorded as posted too."""
    row = await get_connection(session)
    if not is_connected(row):
        raise TeamsError("No Teams account is connected.")
    test_task = None
    group: list[WatchedMail] = [mail]
    if mail.category == NEW_TENDER:
        test_task = await assign.test_task_of(session, mail)
        if test_task is None and not is_existing_tender(mail):
            raise TeamsError("This new tender has no task assigned yet.")
    elif mail.category == ORDER:
        if mail.kind not in ORDER_KINDS:
            raise TeamsError("The weekly list of unconfirmed orders gets no card.")
        group = await order_group(session, mail)
    elif mail.category != NEGOTIATION:
        raise TeamsError("Only negotiations, orders and assigned new tenders are posted to Teams.")
    mail.teams_attempts = (mail.teams_attempts or 0) + 1
    try:
        away = await _holder_away(session, mail, group, test_task)
        card, test_only, mention = await _card_of(
            mail, group, test_task, row=row, poster=poster, away=away
        )
        message_id = await poster.post(row, "", card=card, test_only=test_only, mention=mention)
    except TeamsError as exc:
        mail.teams_error = str(exc)[:500]
        row.last_error = str(exc)[:500]
        raise
    now = datetime.now(UTC)
    for each in group:
        if each is mail or each.teams_posted_at is None:
            each.teams_posted_at, each.teams_message_id, each.teams_error = now, message_id, None
    return message_id


def _holder_task(mail: WatchedMail, group: list[WatchedMail]) -> dict[str, Any] | None:
    """The earlier task a negotiation or order card is about."""
    if mail.category == ORDER:
        return next((m.task for m in group if m.task), None)
    return mail.task


async def _holder_away(
    session: AsyncSession,
    mail: WatchedMail,
    group: list[WatchedMail],
    test_task: MailWatchTestTask | None,
) -> str | None:
    """Why the earlier task's holder can't take this card's work, or None.
    A new task already went to somebody who can (``assign.plan``)."""
    if test_task is not None:
        return None
    task = _holder_task(mail, group)
    if not task:
        return None
    try:
        team = await assign._team(session)
    except assign.AssignError:
        team = None
    return await away_reason(session, task.get("assignee_email"), team=team)


def _mention_of(
    task: dict[str, Any] | None, people: dict[str, dict[str, str]], away: str | None
) -> Mention | None:
    """The holder, when they can take it; the whole team when they can't."""
    if not task:
        return None
    if away:
        return Mention(name="team")
    person = people.get((task.get("assignee_email") or "").lower())
    if person and person.get("id"):
        return Mention(
            name=person.get("displayName") or task.get("assignee") or "", user_id=person["id"]
        )
    return None


async def _card_of(
    mail: WatchedMail,
    group: list[WatchedMail],
    test_task: MailWatchTestTask | None,
    *,
    row: MailWatchTeams,
    poster: TeamsPoster,
    away: str | None = None,
) -> tuple[dict[str, Any], bool, Mention | None]:
    """The mail's card as it would be posted now, whether it goes to the test
    channel only (an order, until that is switched off), and who its post
    @mentions: a negotiation's or order's holder, or the team when they can't
    take it (``away``)."""
    if test_task is not None:
        files = (
            await poster.task_files(mail.task)
            if mail.task and test_task.action in ("stage_change", "match_found") else None
        )
        people = await poster.people([test_task.assigned_to_email or ""])
        return new_tender_card(mail, test_task, files, people), False, None
    task = _holder_task(mail, group)
    files = await poster.task_files(task) if task else None
    people = await poster.people([(task or {}).get("assignee_email") or ""])
    mention = _mention_of(task, people, away)
    if mail.category == ORDER:
        card = order_card(group[0], merged_order(group), task, files, people, away=away)
        return card, row.orders_test_only, mention
    existing = mail.category == NEW_TENDER
    return negotiation_card(mail, files, people, existing=existing, away=away), False, mention


def is_existing_tender(mail: WatchedMail) -> bool:
    """A new-tender mail whose tender is already on the list, and the first
    mail about it — reminders and updates for the same event are not posted
    again (``duplicate_of_id`` names the earlier mail)."""
    return (
        mail.category == NEW_TENDER
        and mail.verdict == EXISTING
        and bool(mail.matched_item_id)
        and mail.duplicate_of_id is None
    )


async def update_mail(
    session: AsyncSession, mail: WatchedMail, *, poster: TeamsPoster
) -> str:
    """Make this mail's card again from what is known now and put it in place
    of the one already posted — the same message, edited, not a new post.
    Only where cards go now: a card posted before the destination changed
    is not found there."""
    if not mail.teams_message_id:
        raise TeamsError("This mail has no card in Teams to update.")
    row = await get_connection(session)
    if not is_connected(row):
        raise TeamsError("No Teams account is connected.")
    test_task = None
    group: list[WatchedMail] = [mail]
    if mail.category == NEW_TENDER:
        test_task = await assign.test_task_of(session, mail)
        if test_task is None and not is_existing_tender(mail):
            raise TeamsError("This new tender has no task assigned any more.")
    elif mail.category == ORDER:
        group = await order_group(session, mail)
    away = await _holder_away(session, mail, group, test_task)
    card, test_only, mention = await _card_of(
        mail, group, test_task, row=row, poster=poster, away=away
    )
    await poster.edit(
        row, mail.teams_message_id, card=card, test_only=test_only, mention=mention
    )
    return mail.teams_message_id


async def post_sample_order(
    session: AsyncSession, *, name: str, email: str, poster: TeamsPoster
) -> str:
    """Post the sample order card, congratulating whoever asked, to the test
    channel — always, whatever is chosen for real cards. No mail is touched."""
    row = await get_connection(session)
    if not is_connected(row):
        raise TeamsError("No Teams account is connected.")
    card = sample_order_card(name, email, await poster.people([email]))
    return await poster.post(row, "", card=card, test_only=True)


async def post_pending(session: AsyncSession, *, poster: TeamsPoster, settings: Settings) -> int:
    """Post what is due and not yet posted: negotiations received since their
    posting was switched on, orders since theirs was, and new tenders given a
    task since assigning was. Locked row by row, so two instances never post
    one twice."""
    row = await get_connection(session)
    if not poster.can_read(row):
        # Not connected, or connected on another server: posting is theirs.
        return 0
    due = []
    if row.post_negotiations and row.posting_from is not None:
        due.append(and_(
            WatchedMail.category == NEGOTIATION, WatchedMail.received_at >= row.posting_from
        ))
    if row.assign_new_tenders and row.assign_from is not None:
        due.append(and_(
            WatchedMail.category == NEW_TENDER,
            WatchedMail.received_at >= row.assign_from,
            WatchedMail.id.in_(select(MailWatchTestTask.mail_id)),
        ))
        # Already on the list: a card saying the match was found, no task.
        due.append(and_(
            WatchedMail.category == NEW_TENDER,
            WatchedMail.received_at >= row.assign_from,
            WatchedMail.received_at >= EXISTING_CARDS_FROM,
            WatchedMail.verdict == EXISTING,
            WatchedMail.matched_item_id.is_not(None),
            WatchedMail.duplicate_of_id.is_(None),
        ))
    if row.post_orders and row.orders_from is not None:
        due.append(and_(
            WatchedMail.category == ORDER,
            WatchedMail.kind.in_(ORDER_KINDS),
            WatchedMail.received_at >= row.orders_from,
        ))
    if not due:
        return 0
    mails = (
        await session.scalars(
            select(WatchedMail)
            .where(
                or_(*due),
                WatchedMail.teams_posted_at.is_(None),
                WatchedMail.teams_attempts < MAX_ATTEMPTS,
            )
            .order_by(WatchedMail.received_at.asc())
            .limit(10)
            .with_for_update(skip_locked=True)
        )
    ).all()
    posted = 0
    for mail in mails:
        if mail.teams_posted_at is not None:
            continue  # covered by an earlier card in this pass: the same order
        if mail.category == ORDER and not await _order_ready(session, mail):
            continue
        try:
            await post_mail(session, mail, poster=poster, settings=settings)
            posted += 1
        except TeamsError as exc:
            logger.warning("mail watch could not post to Teams: %s", exc)
            if "Connect again" in str(exc):
                break
    return posted
