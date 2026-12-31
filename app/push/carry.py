"""Getting a notification to a phone. Two ways, by what the phone runs.

* **The Android app**: Expo's push service, which hands it to Google. Expo is
  where the app is built, and holds the Google key; nothing secret is needed
  here. Expo gives a ticket for each, asked about a while later.
* **The iPhone's home screen page**: web push, straight to Apple. The text is
  locked for that one phone (RFC 8291), so Apple carries it without reading it.
  Who we are is a signature with a key worked out from the server's own secret
  (RFC 8292), so there is nothing more to set up or to keep.

``NotYetError``: nothing left this server, or the service said to come back, so the
same send may be tried again. Anything else is never tried twice.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import struct
import time
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Final
from urllib.parse import urlsplit

import httpx
import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

logger = logging.getLogger("hamdaz.push")

EXPO: Final = "https://exp.host/--/api/v2/push"
EXPO_TOKEN: Final = re.compile(r"^Expo(nent)?PushToken\[[\w-]{10,80}\]$")
#: Expo's own limit for one call.
EXPO_BATCH: Final = 100
#: A browser hands us an address to post to. Only the browsers' own services:
#: anything else would have this server call wherever a phone tells it to.
WEB_HOSTS: Final = re.compile(
    r"(^|\.)(push\.apple\.com|fcm\.googleapis\.com|push\.services\.mozilla\.com|"
    r"notify\.windows\.com)$")
#: How long a phone that is off or has no signal may still get it.
KEEP_SECONDS: Final = 24 * 3600
_ORDER: Final = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


class NotYetError(Exception):
    """Not sent; the same one may go later. Safe to show."""


@dataclass(frozen=True, slots=True)
class Note:
    """What a phone shows, and what a tap on it needs."""

    title: str
    body: str
    link: str | None
    #: The send's id: the phone says it was opened with it.
    send_id: str
    #: "messages" or "alerts": Android lets a person silence one of them.
    lane: str


@dataclass(frozen=True, slots=True)
class Result:
    ok: bool
    ticket: str | None = None
    error: str | None = None
    #: That phone can't be reached any more: the app is gone, or it was refused.
    gone: bool = False


# ── the Android app ────────────────────────────────────────────────────


async def by_expo(http: httpx.AsyncClient, notes: Sequence[tuple[str, Note]]) -> list[Result]:
    """Up to ``EXPO_BATCH``, answered in the same order."""
    payload = [{
        "to": token, "title": note.title, "body": note.body, "sound": "default",
        "priority": "high", "channelId": note.lane, "ttl": KEEP_SECONDS,
        "data": {"link": note.link, "id": note.send_id, "title": note.title, "body": note.body},
    } for token, note in notes]
    try:
        reply = await http.post(f"{EXPO}/send", json=payload, timeout=30,
                                headers={"Accept": "application/json"})
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        raise NotYetError("Expo's push service could not be reached.") from exc
    if reply.status_code == 429 or reply.status_code >= 500:
        raise NotYetError(f"Expo's push service is busy ({reply.status_code}).")
    try:
        rows = reply.json().get("data")
    except ValueError:
        rows = None
    if not isinstance(rows, list) or len(rows) != len(payload):
        logger.warning("expo refused %s notifications: %s", len(payload), reply.text[:300])
        return [Result(ok=False, error=f"Expo refused it ({reply.status_code}).")] * len(payload)
    return [_expo(row) for row in rows]


def _expo(row: dict[str, Any]) -> Result:
    if row.get("status") == "ok":
        return Result(ok=True, ticket=str(row.get("id") or "")[:80] or None)
    code = (row.get("details") or {}).get("error")
    if code == "DeviceNotRegistered":
        return Result(ok=False, gone=True, error="The app is no longer on this phone.")
    if code == "InvalidCredentials":
        return Result(ok=False, error="Expo has no Google key for the app yet.")
    return Result(ok=False, error=str(row.get("message") or code or "Refused.")[:300])


async def expo_receipts(http: httpx.AsyncClient, tickets: Sequence[str]) -> dict[str, Result]:
    """What became of them. Those Expo hasn't heard about yet are left out."""
    try:
        reply = await http.post(f"{EXPO}/getReceipts", json={"ids": list(tickets)}, timeout=30)
        found = reply.json().get("data") if reply.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return {}
    return {k: _expo(v) for k, v in found.items()} if isinstance(found, dict) else {}


# ── the iPhone's page ──────────────────────────────────────────────────


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _raw(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _hkdf(salt: bytes | None, secret: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(secret)


def _point(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


@lru_cache(maxsize=2)
def _signer(session_secret: str) -> ec.EllipticCurvePrivateKey:
    made = int.from_bytes(_hkdf(b"hamdaz", session_secret.encode(), b"web push key 1", 48), "big")
    return ec.derive_private_key(made % (_ORDER - 1) + 1, ec.SECP256R1())


def web_key(session_secret: str) -> str:
    """Our public half: what a browser ties its address to, so only we may use it."""
    return _b64(_point(_signer(session_secret).public_key()))


def web_address_ok(address: str, keys: dict[str, Any]) -> bool:
    try:
        url = urlsplit(address)
        return (url.scheme == "https" and url.port in (None, 443) and not url.username
                and bool(WEB_HOSTS.search(url.hostname or ""))
                and len(_raw(str(keys["auth"]))) == 16
                and ec.EllipticCurvePublicKey.from_encoded_point(
                    ec.SECP256R1(), _raw(str(keys["p256dh"]))) is not None)
    except (KeyError, ValueError, TypeError, UnsupportedAlgorithm):
        return False


def lock(text: bytes, keys: dict[str, Any], *, salt: bytes | None = None,
         ours: ec.EllipticCurvePrivateKey | None = None) -> bytes:
    """``aes128gcm`` for one phone (RFC 8291). ``salt`` and ``ours`` are for the
    standard's own worked example; always fresh otherwise."""
    salt = salt or os.urandom(16)
    ours = ours or ec.generate_private_key(ec.SECP256R1())
    theirs = _raw(str(keys["p256dh"]))
    mine = _point(ours.public_key())
    shared = ours.exchange(ec.ECDH(),
                           ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), theirs))
    secret = _hkdf(_raw(str(keys["auth"])), shared, b"WebPush: info\x00" + theirs + mine, 32)
    sealed = AESGCM(_hkdf(salt, secret, b"Content-Encoding: aes128gcm\x00", 16)).encrypt(
        _hkdf(salt, secret, b"Content-Encoding: nonce\x00", 12), text + b"\x02", None)
    return salt + struct.pack("!IB", 4096, len(mine)) + mine + sealed


async def by_web(http: httpx.AsyncClient, address: str, keys: dict[str, Any], note: Note, *,
                 session_secret: str, contact: str) -> Result:
    url = urlsplit(address)
    said = jwt.encode({"aud": f"{url.scheme}://{url.netloc}", "exp": int(time.time()) + 12 * 3600,
                       "sub": contact}, _signer(session_secret), algorithm="ES256")
    text = json.dumps({"title": note.title, "body": note.body, "link": note.link,
                       "id": note.send_id}, ensure_ascii=False).encode()
    try:
        reply = await http.post(address, content=lock(text, keys), timeout=20,
                                follow_redirects=False, headers={
            "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
            "TTL": str(KEEP_SECONDS), "Urgency": "high",
            "Authorization": f"vapid t={said}, k={web_key(session_secret)}"})
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        raise NotYetError("Apple's push service could not be reached.") from exc
    if reply.status_code in (404, 410):
        return Result(ok=False, gone=True, error="Notifications were switched off on this phone.")
    if reply.status_code == 429 or reply.status_code >= 500:
        raise NotYetError(f"The phone's push service is busy ({reply.status_code}).")
    if reply.status_code >= 400:
        logger.warning("web push refused (%s): %s", reply.status_code, reply.text[:200])
        return Result(ok=False, error=f"The phone's push service refused it ({reply.status_code}).")
    return Result(ok=True)
