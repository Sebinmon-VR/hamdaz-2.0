"""Each Zoho list kept for five minutes, for everyone who may see it.

Zoho allows the whole company 100 requests a minute, and reading every list
takes about two dozen. Searching, sorting and turning pages are done on what is
kept here, so none of them asks Zoho again.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Final

TTL_SECONDS: Final = 300
#: "Read again" pressed twice, or by two people, is one reading.
AGAIN_SECONDS: Final = 20
#: Zoho refuses more than ten calls at one moment, from the whole company.
AT_ONCE: Final = 6
STEP: Final = 3
MAX_PAGES: Final = 50


class BooksCache:
    def __init__(self, ttl: float = TTL_SECONDS, again: float = AGAIN_SECONDS) -> None:
        self._ttl = ttl
        self._again = again
        self._kept: dict[str, tuple[float, datetime, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._pages: dict[str, int] = {}
        self._turn = asyncio.Semaphore(AT_ONCE)

    async def sweep(self, key: str, page_of: Callable[[int], Awaitable[tuple[list, bool]]]) -> list:
        """Every page of a list, several at once. As many as it had last time
        are asked for together, then a few at a time until none follow."""
        async def one(page: int) -> tuple[list, bool]:
            async with self._turn:
                return await page_of(page)

        rows: list = []
        upto, more = 0, True
        while more and upto < MAX_PAGES:
            ahead = self._pages.get(key, STEP) if upto == 0 else STEP
            answers = await asyncio.gather(*(one(upto + n) for n in range(1, ahead + 1)))
            for page, (got, more) in enumerate(answers, upto + 1):
                rows.extend(got)
                self._pages[key] = page
                if not more:
                    break
            upto += ahead
        return rows

    def _fresh(self, key: str, refresh: bool) -> tuple[Any, datetime] | None:
        kept = self._kept.get(key)
        if kept is None or time.monotonic() - kept[0] >= (self._again if refresh else self._ttl):
            return None
        return kept[2], kept[1]

    async def get(
        self, key: str, read: Callable[[], Awaitable[Any]], *, refresh: bool = False
    ) -> tuple[Any, datetime]:
        """What ``read`` gives, and when it was read. One reading at a time."""
        if (hit := self._fresh(key, refresh)) is not None:
            return hit
        async with self._locks.setdefault(key, asyncio.Lock()):
            if (hit := self._fresh(key, refresh)) is not None:
                return hit
            value = await read()
            at = datetime.now(UTC)
            self._kept[key] = (time.monotonic(), at, value)
            return value, at
