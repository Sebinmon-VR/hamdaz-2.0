"""WhatsApp messages through Azure Communication Services (Advanced Messaging).

Business-started WhatsApp messages must use a template Meta has approved, so
each message here is a template name and its values in order: the
``attendance_checkin``, ``attendance_reminder`` and ``attendance_checkout``
templates the user registers in WhatsApp Manager (2026-12-01).

Sent with the REST API and the resource's access key (HMAC-SHA256, as
Microsoft documents it), so no SDK is added:

    POST {endpoint}/messages/notifications:send?api-version=2024-08-30

``WHATSAPP_ACS_CONNECTION_STRING`` is the resource's connection string
("endpoint=https://….communication.azure.com/;accesskey=…") and
``WHATSAPP_CHANNEL_ID`` the channel registration id from its Channels tab.
Both live in the App Service settings, never in the repository.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from email.utils import formatdate
from typing import Final
from urllib.parse import urlparse

import httpx

from app.core.config import Settings

logger = logging.getLogger("hamdaz.attendance.whatsapp")

API_VERSION: Final = "2024-08-30"
PATH: Final = "/messages/notifications:send"


class WhatsAppError(Exception):
    """The message was refused or could not be sent. Safe to log."""


@dataclass(frozen=True, slots=True)
class Channel:
    endpoint: str
    host: str
    key: bytes
    channel_id: str
    language: str


def channel_from(settings: Settings) -> Channel | None:
    """The configured channel, or None when either setting is missing."""
    raw = (settings.whatsapp_acs_connection_string or "").strip()
    channel_id = (settings.whatsapp_channel_id or "").strip()
    if not raw or not channel_id:
        return None
    parts = dict(
        piece.split("=", 1) for piece in raw.split(";") if "=" in piece
    )
    endpoint = (parts.get("endpoint") or "").rstrip("/")
    key = parts.get("accesskey") or ""
    if not endpoint or not key:
        logger.warning("WHATSAPP_ACS_CONNECTION_STRING has no endpoint or accesskey")
        return None
    try:
        secret = base64.b64decode(key)
    except ValueError:
        logger.warning("WHATSAPP_ACS_CONNECTION_STRING's accesskey isn't base64")
        return None
    return Channel(endpoint=endpoint, host=urlparse(endpoint).netloc, key=secret,
                   channel_id=channel_id, language=settings.whatsapp_language or "en")


def signed_headers(channel: Channel, body: bytes, path_and_query: str, *, date: str | None = None
                   ) -> dict[str, str]:
    """The HMAC-SHA256 headers Azure Communication Services checks: the body's
    hash, the date and the host, signed with the decoded access key."""
    date = date or formatdate(usegmt=True)
    content_hash = base64.b64encode(hashlib.sha256(body).digest()).decode()
    to_sign = f"POST\n{path_and_query}\n{date};{channel.host};{content_hash}"
    signature = base64.b64encode(
        hmac.new(channel.key, to_sign.encode("utf-8"), hashlib.sha256).digest()).decode()
    return {
        "x-ms-date": date,
        "x-ms-content-sha256": content_hash,
        "Authorization": (f"HMAC-SHA256 SignedHeaders=x-ms-date;host;x-ms-content-sha256"
                          f"&Signature={signature}"),
        "Content-Type": "application/json",
    }


def template_body(channel: Channel, *, to: str, template: str, values: list[str]) -> bytes:
    """A template message: the values fill {{1}}, {{2}}, … in order."""
    names = [f"p{i}" for i in range(1, len(values) + 1)]
    return json.dumps({
        "channelRegistrationId": channel.channel_id,
        "to": [to],
        "kind": "template",
        "template": {
            "name": template,
            "language": channel.language,
            "values": [{"name": n, "kind": "text", "text": v} for n, v in zip(names, values,
                                                                              strict=True)],
            "bindings": {"kind": "whatsApp", "body": [{"refValue": n} for n in names]},
        },
    }, separators=(",", ":")).encode("utf-8")


async def send_template(http: httpx.AsyncClient, channel: Channel, *, to: str, template: str,
                        values: list[str]) -> str:
    """Send one template message; the message id Azure gives back."""
    body = template_body(channel, to=to, template=template, values=values)
    path = f"{PATH}?api-version={API_VERSION}"
    try:
        response = await http.post(f"{channel.endpoint}{path}", content=body,
                                   headers=signed_headers(channel, body, path), timeout=30.0)
    except httpx.HTTPError as exc:
        raise WhatsAppError(f"couldn't reach Azure: {exc}") from exc
    if response.status_code != 202:
        raise WhatsAppError(f"Azure answered {response.status_code}: {response.text[:300]}")
    receipts = (response.json() or {}).get("receipts") or []
    return str(receipts[0].get("messageId")) if receipts else ""
