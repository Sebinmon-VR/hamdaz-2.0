"""The only way the quote watch touches a mailbox: reading.

The user, 2026-12-21: "no mails should have write option". So this module is
handed a :class:`ReadOnlyMailbox`, which offers reads and nothing else
— the shared ``MailReader`` it wraps can also send mail and subscribe, and
none of that is reachable from here. Every call is an HTTP GET to Graph;
reading through Graph does not mark a mail read, move it, or flag it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Final

from app.core.mail import GRAPH_BASE
from app.intake.graph_mail import MESSAGE_FIELDS, PAGE_SIZE, MailReader

#: A look back reads at most this many mails per inbox.
BACKFILL_LIMIT: Final = 400


class ReadOnlyMailbox:
    def __init__(self, reader: MailReader) -> None:
        self.__reader = reader

    async def delta(
        self, mailbox: str, *, delta_link: str | None, since: datetime | None
    ) -> tuple[list[dict[str, Any]], str | None]:
        """New inbox mail since the bookmark (GET)."""
        return await self.__reader.delta(mailbox, delta_link=delta_link, since=since)

    async def since(self, mailbox: str, *, since: datetime, until: datetime | None = None,
                    limit: int = BACKFILL_LIMIT) -> list[dict[str, Any]]:
        """Inbox mail received in a window, newest first, with bodies (GET)."""
        window = f"receivedDateTime ge {since.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"
        if until is not None:
            window += f" and receivedDateTime le {until.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"
        url: str | None = f"{GRAPH_BASE}/users/{mailbox}/mailFolders/inbox/messages"
        params: dict[str, str] | None = {
            "$filter": window,
            "$orderby": "receivedDateTime desc",
            "$select": f"{MESSAGE_FIELDS},body",
            "$top": str(PAGE_SIZE),
        }
        out: list[dict[str, Any]] = []
        while url and len(out) < limit:
            payload = await self.__reader._graph(url, params)
            params = None
            out.extend(payload.get("value", []))
            url = payload.get("@odata.nextLink")
        return out[:limit]

    async def message(self, mailbox: str, message_id: str) -> dict[str, Any]:
        """One mail with its text body (GET)."""
        return await self.__reader.message(mailbox, message_id)

    async def attachment_names(self, mailbox: str, message_id: str) -> list[str]:
        """The names of a mail's files, not the files (GET)."""
        return await self.__reader.attachment_names(mailbox, message_id, immutable=False)

    async def attachments(
        self, mailbox: str, message_id: str
    ) -> list[tuple[str, str | None, bytes]]:
        """A mail's files, downloaded: ``(name, content type, bytes)`` (GETs).
        For reading a quote's prices; the mail itself is untouched."""
        return await self.__reader.attachments(mailbox, message_id)
