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


@dataclass(frozen=True)
class MetaAccount:
    """The credentials one send should use.

    Sending used to read ``settings`` directly, which meant a per-account
    channel configured in the console only affected *receiving*: a reply went
    out through whatever number ``.env`` named, even after the operator had
    pointed the account at a different one. This carries the resolved pair so
    both halves agree.

    ``phone_number_id`` is WhatsApp-only; Messenger sends through the page
    token and ignores it.
    """

    access_token: str = ""
    phone_number_id: str = ""
    page_token: str = ""


def account_from_settings() -> MetaAccount:
    settings = _settings()
    return MetaAccount(
        access_token=settings.whatsapp_access_token or "",
        phone_number_id=settings.whatsapp_phone_number_id or "",
        page_token=settings.facebook_page_access_token or "",
    )


def account_for(session, user_id: int | None, platform: str) -> MetaAccount:
    """The credentials ``user_id`` should send ``platform`` with.

    Falls back to ``.env`` when the account has no database row, which is what
    keeps an unconfigured deployment working exactly as before.
    """
    from app import channels

    if session is None or user_id is None:
        return account_from_settings()
    fields = channels.effective(session, user_id, platform).fields
    base = account_from_settings()
    if not fields:
        return base
    if platform == "whatsapp":
        return MetaAccount(
            access_token=fields.get("access_token") or base.access_token,
            phone_number_id=fields.get("phone_number_id") or base.phone_number_id,
            page_token=base.page_token,
        )
    return MetaAccount(
        access_token=base.access_token,
        phone_number_id=base.phone_number_id,
        #: Messenger stores the page token under its own field name; reading
        #: "access_token" here would silently fall back to the .env page token
        #: every time, which is the bug this whole change exists to fix.
        page_token=fields.get("page_access_token") or base.page_token,
    )


#: Graph API version pinned so a Meta-side default change cannot move us.
GRAPH_VERSION = "v21.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"


@dataclass(frozen=True)
class InboundMessage:
    """One message extracted from a webhook payload.

    Text messages carry ``text``. Image messages carry no text but a
    ``media_id`` (WhatsApp) or ``media_url`` (Messenger) for the caller to
    download and OCR; ``kind`` says which.
    """

    sender_id: str
    text: str
    happened_at: datetime
    platform_message_id: str
    sender_name: str | None = None
    kind: str = "text"
    media_id: str | None = None
    media_url: str | None = None
    #: Set when the message was said in a group/chat rather than to the sender
    #: directly; replies must go here, not to ``sender_id``.
    chat_id: str | None = None
    chat_title: str | None = None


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
                sender = str(message.get("from") or "").strip()
                if not sender:
                    continue
                common = dict(
                    sender_id=sender,
                    happened_at=_ts(message.get("timestamp")),
                    platform_message_id=str(message.get("id") or ""),
                    sender_name=contacts.get(sender),
                )
                if message.get("type") == "image":
                    media_id = str(
                        (message.get("image") or {}).get("id") or ""
                    ).strip()
                    if media_id:
                        found.append(
                            InboundMessage(
                                text="", kind="image", media_id=media_id, **common
                            )
                        )
                    continue
                if message.get("type") == "video":
                    media_id = str(
                        (message.get("video") or {}).get("id") or ""
                    ).strip()
                    if media_id:
                        found.append(
                            InboundMessage(
                                text="", kind="video", media_id=media_id, **common
                            )
                        )
                    continue
                if message.get("type") in ("voice", "audio"):
                    payload = message.get("voice") or message.get("audio") or {}
                    media_id = str(payload.get("id") or "").strip()
                    if media_id:
                        found.append(
                            InboundMessage(
                                text="", kind="audio", media_id=media_id, **common
                            )
                        )
                    continue
                # Only text carries something to distill; media other than
                # images, reactions and status updates are skipped rather
                # than stored as empty rows.
                text = ((message.get("text") or {}).get("body") or "").strip()
                if not text:
                    continue
                found.append(InboundMessage(text=text, **common))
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
            if not sender:
                continue
            common = dict(
                sender_id=sender,
                happened_at=_ts(event.get("timestamp")),
                platform_message_id=str(message.get("mid") or ""),
            )
            if not text:
                for kind in ("image", "audio", "video"):
                    media_url = _attachment_url(message, kind)
                    if media_url:
                        found.append(
                            InboundMessage(
                                text="", kind=kind, media_url=media_url, **common
                            )
                        )
                        break
                continue
            found.append(InboundMessage(text=text, **common))
    return found


def _attachment_url(message: dict, wanted: str) -> str | None:
    for attachment in message.get("attachments") or []:
        if not isinstance(attachment, dict):
            continue
        if attachment.get("type") != wanted:
            continue
        url = str((attachment.get("payload") or {}).get("url") or "").strip()
        if url:
            return url
    return None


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


def send_whatsapp(
    to: str, text: str, account: "MetaAccount | None" = None
) -> dict:
    """Send a text message through WhatsApp Cloud API.

    Outside the 24-hour customer-service window WhatsApp rejects free-form
    text with error 131047; the caller sees the RuntimeError and can ask the
    user to reply first or use an approved template.
    """
    acct = account or account_from_settings()
    return _post_graph(
        f"{acct.phone_number_id}/messages",
        {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "text",
            "text": {"preview_url": False, "body": text},
        },
        acct.access_token,
    )


def _upload_whatsapp_media(
    image: bytes, mime: str, token: str, phone_number_id: str | None = None
) -> str | None:
    """Upload bytes to WhatsApp and return the media id.

    The Cloud API has no "attach bytes to a message" call: an image must be
    uploaded first and referenced by id. Returns ``None`` on failure so the
    caller can fall back to text rather than losing the whole reply.

    The filename carries the extension that matches ``mime``. It used to be the
    literal "image" for every upload, so an audio attachment arrived labelled
    ``image`` with a MIME of ``audio/mpeg`` — Meta answered 131000
    ("Something went wrong") on the send, with nothing pointing at the name.
    """
    settings = _settings()
    pid = phone_number_id or settings.whatsapp_phone_number_id
    extension = {
        "audio/mpeg": "mp3",
        "audio/ogg": "ogg",
        "audio/aac": "aac",
        "audio/mp4": "m4a",
        "audio/amr": "amr",
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/webp": "webp",
    }.get(mime, "bin")
    try:
        response = httpx.post(
            f"{GRAPH_BASE}/{pid}/media",
            headers={"Authorization": f"Bearer {token}"},
            data={"messaging_product": "whatsapp", "type": mime},
            files={"file": (f"media.{extension}", image, mime)},
            timeout=60.0,
        )
    except httpx.HTTPError as exc:
        logger.warning("whatsapp media upload failed: %s", exc)
        return None
    if response.status_code >= 400:
        logger.warning(
            "whatsapp media upload returned %s: %s",
            response.status_code,
            response.text[:200],
        )
        return None
    media_id = (response.json() or {}).get("id")
    return str(media_id) if media_id else None


def send_whatsapp_voice(
    to: str, audio: bytes, mime: str = "audio/mpeg", account: "MetaAccount | None" = None
) -> dict:
    """Send one voice note through WhatsApp.

    WhatsApp has no "voice message" type in the Cloud API: audio goes as an
    ``audio`` message, and the recipient's app decides whether to draw it as a
    voice note. The accepted types are AAC, MP4, MPEG (MP3), AMR and OGG/OPUS —
    which is why the caller converts to MP3 first. Uploading WebM would be
    accepted by the upload endpoint and then fail here.
    """
    acct = account or account_from_settings()
    media_id = _upload_whatsapp_media(
        audio, mime, acct.access_token, acct.phone_number_id
    )
    if media_id is None:
        raise RuntimeError("whatsapp media upload did not return an id")

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "audio",
        #: WhatsApp's documented audio message is a file with a play icon. The
        #: undocumented ``voice`` flag asks for the voice-note rendering the
        #: phone uses for its own recordings; it is sent first and dropped if
        #: Meta refuses it, so the message still arrives as a file rather than
        #: not arriving at all.
        "audio": {"id": media_id, "voice": True},
    }
    try:
        return _post_graph(
            f"{acct.phone_number_id}/messages", payload, acct.access_token
        )
    except RuntimeError as exc:
        logger.info("audio with voice=true refused (%s); retrying as a file", exc)
    payload["audio"] = {"id": media_id}
    return _post_graph(
        f"{acct.phone_number_id}/messages", payload, acct.access_token
    )


def _upload_messenger_audio(audio: bytes, mime: str, token: str) -> dict | None:
    """Upload audio to the Send API and return the attachment descriptor.

    Messenger has no media-id exchange for messages: the attachment is
    uploaded through the ``message_attachments`` endpoint and the returned
    ``attachment_id`` is what the message references. Returns ``None`` on
    failure so the caller can report it.

    ``payload.is_reusable`` is required here. Without it Meta answers 400 with
    an opaque "(#-1) internal error" (subcode 2018012) that says nothing about
    the missing flag; with it, the upload returns an id immediately.
    """
    extension = {"audio/mpeg": "mp3", "audio/ogg": "ogg", "audio/mp4": "m4a"}.get(
        mime, "mp3"
    )
    try:
        response = httpx.post(
            f"{GRAPH_BASE}/me/message_attachments",
            params={"access_token": token},
            timeout=60.0,
            data={
                "message": json.dumps(
                    {"attachment": {"type": "audio", "payload": {"is_reusable": True}}}
                )
            },
            files={"filedata": (f"voice.{extension}", audio, mime)},
        )
    except httpx.HTTPError as exc:
        logger.warning("messenger audio upload failed: %s", exc)
        return None
    if response.status_code >= 400:
        logger.warning(
            "messenger audio upload returned %s: %s",
            response.status_code,
            response.text[:200],
        )
        return None
    return response.json()


def send_messenger_voice(
    to: str, audio: bytes, mime: str = "audio/mpeg", account: "MetaAccount | None" = None
) -> dict:
    """Send one voice note through Messenger."""
    acct = account or account_from_settings()
    token = acct.page_token
    uploaded = _upload_messenger_audio(audio, mime, token)
    if uploaded is None or not uploaded.get("attachment_id"):
        raise RuntimeError("messenger audio upload did not return an id")

    payload = {
        "recipient": {"id": to},
        "message": {
            "attachment": {
                "type": "audio",
                "payload": {"attachment_id": uploaded["attachment_id"]},
            }
        },
    }
    return _post_graph("me/messages", payload, token)


def send_whatsapp_photo(
    to: str, image: bytes, caption: str = "", account: "MetaAccount | None" = None
) -> dict:
    """Send one image through WhatsApp, with an optional caption.

    Outside the 24-hour window this fails with 131047 exactly like text does;
    the caller sees a RuntimeError and can tell the user why.
    """
    acct = account or account_from_settings()
    media_id = _upload_whatsapp_media(
        image, "image/jpeg", acct.access_token, acct.phone_number_id
    )
    if media_id is None:
        raise RuntimeError("whatsapp media upload did not return an id")

    payload: dict = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "image",
        "image": {"id": media_id},
    }
    if caption:
        payload["image"]["caption"] = caption[:1024]
    return _post_graph(
        f"{acct.phone_number_id}/messages", payload, acct.access_token
    )


def send_messenger_photo(
    to: str, image: bytes, caption: str = "", account: "MetaAccount | None" = None
) -> dict:
    """Send one image through Messenger.

    Unlike WhatsApp there is no media-id exchange: the attachment is uploaded
    as multipart alongside the recipient.
    """
    acct = account or account_from_settings()
    token = acct.page_token
    data = {"recipient": json.dumps({"id": to})}
    if caption:
        data["message"] = json.dumps({"text": caption[:2000]})
    try:
        response = httpx.post(
            f"{GRAPH_BASE}/me/messages",
            params={"access_token": token},
            data=data,
            files={"filedata": ("image.jpg", image, "image/jpeg")},
            timeout=60.0,
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"graph api unreachable: {exc}") from exc
    if response.status_code >= 400:
        logger.warning(
            "graph api send image returned %s: %s",
            response.status_code,
            response.text[:200],
        )
        raise RuntimeError(f"graph api returned {response.status_code}")
    return response.json()


def send_messenger(
    to: str, text: str, account: "MetaAccount | None" = None
) -> dict:
    acct = account or account_from_settings()
    return _post_graph(
        "me/messages",
        {"recipient": {"id": to}, "message": {"text": text}},
        acct.page_token,
    )


#: Anything larger is skipped rather than buffered: a crafted CDN response
#: must not be able to exhaust the worker's memory.
MAX_MEDIA_BYTES = 25 * 1024 * 1024


def _download(url: str, headers: dict[str, str] | None = None) -> bytes | None:
    """Stream ``url`` into bytes, refusing anything above MAX_MEDIA_BYTES."""
    try:
        with httpx.stream(
            "GET", url, headers=headers or {}, timeout=30.0
        ) as response:
            if response.status_code >= 400:
                logger.warning(
                    "media download returned %s", response.status_code
                )
                return None
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > MAX_MEDIA_BYTES:
                    logger.warning(
                        "media exceeds %d bytes; skipped", MAX_MEDIA_BYTES
                    )
                    return None
                chunks.append(chunk)
    except httpx.HTTPError:
        logger.warning("media download failed")
        return None
    return b"".join(chunks)


def fetch_whatsapp_media(media_id: str) -> bytes | None:
    """Download a WhatsApp media object (two hops: metadata, then the file)."""
    token = _settings().whatsapp_access_token or ""
    if not token:
        return None
    headers = {"Authorization": f"Bearer {token}"}
    try:
        meta_response = httpx.get(
            f"{GRAPH_BASE}/{media_id}", headers=headers, timeout=20.0
        )
        if meta_response.status_code >= 400:
            logger.warning("media lookup %s returned %s", media_id, meta_response.status_code)
            return None
        url = meta_response.json().get("url")
        if not url:
            return None
    except (httpx.HTTPError, ValueError):
        logger.warning("media lookup failed for %s", media_id)
        return None
    return _download(url, headers=headers)


def fetch_media_url(url: str) -> bytes | None:
    """Download an attachment URL (Messenger hands out CDN links directly)."""
    return _download(url)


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
