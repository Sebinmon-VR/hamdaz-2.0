"""A local preview of the website's Our People chart, from HR's DRAFT in the ERP.

Nothing is published.

Serves, on this computer only (http://127.0.0.1:8790):

* ``GET /careers/people`` — the draft, in the shape the website reads: exactly what Publish
  would put out (the same checks: only faces marked for the website, leavers left off).
* ``GET /careers/people/photos/<person id>.webp`` — that person's current cut-out.

Read-only: it never writes to the database. Point a local build of the website at it:

    python scripts/org_preview.py
    # in the website repo (Hamdaz-1):
    SHOW_PEOPLE=1 PEOPLE_API=http://127.0.0.1:8790 node build.mjs --serve
    # then open http://localhost:8080/people.html; a refresh shows new photos and edits.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

REPO = Path(__file__).resolve().parents[1]
# This checkout's .env, or the main checkout's when this is a worktree without one.
for env in (REPO / ".env", REPO.parent / "hamdaz-2.0" / ".env"):
    if env.exists():
        load_dotenv(env, override=True)
        break
sys.path.insert(0, str(REPO))

from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

import app  # noqa: E402,F401  (the Windows event loop the async database driver needs)
from app.core.db import get_session_factory, init_engine  # noqa: E402
from app.hr import org  # noqa: E402
from app.models.org import OrgPosition  # noqa: E402

HOST = "127.0.0.1"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8790
BASE = f"http://{HOST}:{PORT}"
PHOTO = re.compile(r"^/careers/people/photos/([0-9a-f-]{36})\.webp$")

# One event loop and one database engine for the whole run, on their own thread.
LOOP = asyncio.new_event_loop()
threading.Thread(target=LOOP.run_forever, daemon=True).start()


def run(coro: Any) -> Any:
    return asyncio.run_coroutine_threadsafe(coro, LOOP).result(timeout=60)


async def _start() -> None:
    init_engine()


async def _with_session(fn: Any) -> Any:
    async with get_session_factory()() as session:
        return await fn(session)


async def draft(session: AsyncSession) -> dict[str, Any]:
    """What Publish would put on the website now, with photo links to this server."""
    r = await org.review(session)
    team_key = {t.id: f"t{i}" for i, t in enumerate(r.teams, start=1)}
    by_id = {t.id: t for t in r.teams}
    return {
        "version": 0,
        "published_at": None,
        "preview": True,
        "problems": r.problems,
        "teams": [org._team_view(t, team_key, by_id) for t in r.teams],
        "people": [
            {
                "key": f"p{i}",
                "name": p.name,
                "title": p.title,
                "team": None
                if p.position == OrgPosition.MD
                else team_key.get(p.team_id),  # type: ignore[arg-type]
                "level": org.WEBSITE_LEVEL[p.position],
                "office": org.WEBSITE_OFFICE[p.office],
                "colour": p.colour,
                "bio": p.bio or "",
                "skills": list(p.skills or []),
                "linkedin": p.linkedin_url,
                "photo": f"{BASE}/careers/people/photos/{p.id}.webp?v={p.photo_version}"
                if p.has_photo
                else None,
            }
            for i, p in enumerate(r.people, start=1)
        ],
    }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        try:
            if path == "/careers/people":
                self._send(200, json.dumps(run(_with_session(draft))).encode(), "application/json")
                return
            m = PHOTO.match(path)
            if m:
                person_id = uuid.UUID(m[1])
                image = run(_with_session(lambda s: org.photo(s, person_id, "cutout")))
                if image:
                    self._send(200, image, "image/webp")
                    return
            self._send(404, b"Not found", "text/plain")
        except Exception as exc:  # a preview: show the reason instead of hanging up
            self._send(500, f"{type(exc).__name__}: {exc}".encode(), "text/plain")

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        status = args[1] if len(args) > 1 else ''
        print(f"  {self.command} {self.path.split('?', 1)[0]} -> {status}", flush=True)


if __name__ == "__main__":
    run(_start())
    print(f"Our People preview (HR's draft, read-only) on {BASE}/careers/people", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
