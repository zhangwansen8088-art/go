"""Meta gateway: WhatsApp Cloud API and Messenger share one webhook shape.

Both are Graph API products, both verify a webhook with a GET handshake and
sign every POST with ``X-Hub-Signature-256`` (HMAC-SHA256 of the raw body,
keyed by the app secret), and both send with a Graph API call. Only the
payload layouts differ, so parsing is platform-specific and everything else
is shared.

Nothing here raises on a malformed payload: a gateway that 500s makes Meta
retry the same broken delivery for days. Unparseable entries are skipped and
counted; the endpoint answers 200 regardless, which is also Meta's documented
expectation.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

logger = logging.getLogger(__name__)


def _settings():
    # Lazy for the same reason as app.embeddings: app.config builds Settings
    # at import time, and pure parsing tests must not need a full environment.
    from app.config import settings

    return settings

#: Graph API version pinned so a Meta-side default change cannot move us.
GRAPH_VERSION = "v21.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"


@dataclass(frozen=True)
class InboundMessage:
    """One message extracted from a webhook payload."""

    sender_id: str
    text: str
    happened_at: datetime
    platform_message_id: str
    sender_name: str | None = None


def verify_signature(
    raw_body: bytes, signature_header: str | None, app_secret: str
) -> bool:
    """True when ``X-Hub-Signature-256`` matches HMAC-SHA256 of the raw body.

    Meta computes the digest over the exact bytes it sent, so this must be
    given the raw body, never a re-serialisation of the parsed JSON.
    """
    if not signature_header or not app_secret:
        return False
    prefix = "sha256="
    if not signature_header.startswith(prefix):
        return False
    expected = hmac.new(
        app_secret.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature_header[len(prefix):])


def _ts(value: str | int | None) -> datetime:
    """Meta timestamps, normalised to seconds.

    WhatsApp sends seconds as a string, Messenger sends milliseconds as an
    integer. Anything above 1e11 is milliseconds (1e11 seconds is year 5138;
    1e11 ms is 1973, and no real message predates that).
    """
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)
    if number <= 0:
        return datetime.now(timezone.utc)
    if number > 10**11:
        number //= 1000
    return datetime.fromtimestamp(number, tz=timezone.utc)


def parse_whatsapp(payload: dict) -> list[InboundMessage]:
    """Messages from a ``whatsapp_business_account`` webhook."""
    found: list[InboundMessage] = []
    if payload.get("object") != "whatsapp_business_account":
        return found
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            contacts = {
                contact.get("wa_id"): (contact.get("profile") or {}).get("name")
                for contact in value.get("contacts") or []
                if isinstance(contact, dict)
            }
            for message in value.get("messages") or []:
                if not isinstance(message, dict):
                    continue
                # Only text carries something to distill; media, reactions and
                # status updates are skipped rather than stored as empty rows.
                text = ((message.get("text") or {}).get("body") or "").strip()
                sender = str(message.get("from") or "").strip()
                if not text or not sender:
                    continue
                found.append(
                    InboundMessage(
                        sender_id=sender,
                        text=text,
                        happened_at=_ts(message.get("timestamp")),
                        platform_message_id=str(message.get("id") or ""),
                        sender_name=contacts.get(sender),
                    )
                )
    return found


def parse_messenger(payload: dict) -> list[InboundMessage]:
    """Messages from a ``page`` webhook (Messenger Platform)."""
    found: list[InboundMessage] = []
    if payload.get("object") != "page":
        return found
    for entry in payload.get("entry") or []:
        for event in entry.get("messaging") or []:
            if not isinstance(event, dict):
                continue
            message = event.get("message") or {}
            # `is_echo` is the page's own sent message coming back; storing it
            # would make the assistant remember its own words as the user's.
            if message.get("is_echo"):
                continue
            text = (message.get("text") or "").strip()
            sender = str((event.get("sender") or {}).get("id") or "").strip()
            if not text or not sender:
                continue
            found.append(
                InboundMessage(
                    sender_id=sender,
                    text=text,
                    happened_at=_ts(event.get("timestamp")),
                    platform_message_id=str(message.get("mid") or ""),
                )
            )
    return found


def _post_graph(path: str, payload: dict, access_token: str) -> dict:
    response = httpx.post(
        f"{GRAPH_BASE}/{path}",
        json=payload,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=20.0,
    )
    if response.status_code >= 400:
        logger.warning(
            "graph api %s returned %s: %s",
            path,
            response.status_code,
            response.text[:200],
        )
        raise RuntimeError(f"graph api {path} returned {response.status_code}")
    return response.json()


def send_whatsapp(to: str, text: str) -> dict:
    """Send a text message through WhatsApp Cloud API.

    Outside the 24-hour customer-service window WhatsApp rejects free-form
    text with error 131047; the caller sees the RuntimeError and can ask the
    user to reply first or use an approved template.
    """
    settings = _settings()
    return _post_graph(
        f"{settings.whatsapp_phone_number_id}/messages",
        {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "text",
            "text": {"preview_url": False, "body": text},
        },
        settings.whatsapp_access_token or "",
    )


def send_messenger(to: str, text: str) -> dict:
    return _post_graph(
        "me/messages",
        {"recipient": {"id": to}, "message": {"text": text}},
        _settings().facebook_page_access_token or "",
    )


def parse_payload(platform: str, raw_body: bytes) -> list[InboundMessage]:
    """Parse raw webhook bytes for ``platform``; ``[]`` when unparseable."""
    try:
        payload = json.loads(raw_body)
    except (ValueError, TypeError):
        logger.warning("gateway webhook body was not JSON")
        return []
    if not isinstance(payload, dict):
        return []
    if platform == "whatsapp":
        return parse_whatsapp(payload)
    if platform == "facebook":
        return parse_messenger(payload)
    return []
