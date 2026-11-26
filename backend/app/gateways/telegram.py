"""Telegram Bot API: webhook payloads, media download and sending.

Two deployment shapes, one ingestion path:

* **Webhook** — Telegram POSTs updates to ``/api/gateways/telegram/webhook``,
  authenticated by ``X-Telegram-Bot-Api-Secret-Token`` (Telegram does not sign
  bodies, so a shared secret is the whole authentication).
* **Long polling** — ``tools/telegram/poll.py`` calls ``getUpdates`` and posts
  each update to that same local endpoint. No public URL needed, which is what
  makes the gateway usable on a laptop.

Parsing is pure; download and send are the only network calls.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

import httpx

from app.gateways.meta import InboundMessage

logger = logging.getLogger(__name__)

_API = "https://api.telegram.org"
_TIMEOUT_SECONDS = 30.0

#: ``/start``, ``/new@my_bot``, ``/compact`` — Telegram control messages, not
#: conversation. A live run stored ``/compact`` and analysed it, wasting a
#: model call on something with nothing to distil.
_COMMAND = re.compile(r"^/[A-Za-z0-9_]+(@[A-Za-z0-9_]+)?$")


def _settings():
    from app.config import settings

    return settings


def _api_url(method: str) -> str:
    token = _settings().telegram_bot_token or ""
    return f"{_API}/bot{token}/{method}"


def verify_secret(header_value: str | None, expected: str | None) -> bool:
    """Telegram sends the configured secret in a header on every delivery.

    ``expected`` is passed in rather than read from settings: the caller
    already resolved the platform config, and a second read here would be a
    second source of truth (and untestable without the env).
    """
    if not expected or not header_value:
        return False
    return header_value == expected


def parse_update(payload: dict) -> list[InboundMessage]:
    """One Telegram update → zero or one message.

    Telegram wraps a single message per update, so the list is either empty
    (edited messages, channel posts, join events) or has exactly one entry.
    """
    message = payload.get("message") or payload.get("channel_post") or {}
    if not isinstance(message, dict) or not message:
        return []

    chat_obj = message.get("chat") or {}
    chat_type = chat_obj.get("type")
    chat_id = chat_obj.get("id")
    sender = (message.get("from") or {}).get("id")
    # Group messages carry the sender; channel posts only carry the chat.
    sender_id = str(sender or chat_id or "").strip()
    if not sender_id:
        return []
    # In a group the conversation is the group, not the person who typed: a
    # reply must land there, and two groups must not merge into one thread.
    is_group = chat_type in ("group", "supergroup", "channel")
    name = " ".join(
        part
        for part in (
            (message.get("from") or {}).get("first_name"),
            (message.get("from") or {}).get("last_name"),
        )
        if part
    ) or None
    common = dict(
        sender_id=sender_id,
        happened_at=datetime.fromtimestamp(
            int(message.get("date") or 0) or 0, tz=timezone.utc
        ),
        platform_message_id=str(message.get("message_id") or ""),
        sender_name=name,
        chat_id=str(chat_id) if is_group and chat_id is not None else None,
        chat_title=(chat_obj.get("title") if is_group else None),
    )

    text = (message.get("text") or "").strip()
    if text:
        if _COMMAND.match(text):
            return []
        return [InboundMessage(text=text, **common)]

    voice = message.get("voice") or message.get("audio") or {}
    if voice.get("file_id"):
        return [
            InboundMessage(text="", kind="audio", media_id=voice["file_id"], **common)
        ]

    video = message.get("video") or {}
    if video.get("file_id"):
        return [
            InboundMessage(text="", kind="video", media_id=video["file_id"], **common)
        ]

    photos = message.get("photo") or []
    if isinstance(photos, list) and photos:
        # Telegram sends several sizes; the last one is the largest.
        largest = photos[-1]
        if isinstance(largest, dict) and largest.get("file_id"):
            return [
                InboundMessage(
                    text="", kind="image", media_id=largest["file_id"], **common
                )
            ]
    return []


def fetch_file(file_id: str) -> bytes | None:
    """Resolve ``file_id`` to a path, then download the bytes."""
    try:
        info = httpx.get(
            _api_url("getFile"), params={"file_id": file_id}, timeout=20.0
        )
        if info.status_code >= 400:
            logger.warning("telegram getFile returned %s", info.status_code)
            return None
        path = (info.json().get("result") or {}).get("file_path")
        if not path:
            return None
        token = _settings().telegram_bot_token or ""
        blob = httpx.get(f"{_API}/file/bot{token}/{path}", timeout=60.0)
    except (httpx.HTTPError, ValueError):
        logger.warning("telegram file download failed")
        return None
    if blob.status_code >= 400:
        logger.warning("telegram file download returned %s", blob.status_code)
        return None
    return blob.content


def send_photo(chat_id: str, image: bytes, caption: str = "") -> dict:
    """Send one image, optionally with a caption.

    ``multipart/form-data`` rather than a URL: the bytes are already in object
    storage on this machine, and uploading them to Telegram is one request
    instead of "make the file publicly reachable, then hope".
    """
    files = {"photo": ("image.jpg", image, "image/jpeg")}
    data = {"chat_id": chat_id}
    if caption:
        data["caption"] = caption[:1024]
    response = httpx.post(
        _api_url("sendPhoto"), data=data, files=files, timeout=60.0
    )
    if response.status_code >= 400:
        logger.warning(
            "telegram sendPhoto returned %s: %s",
            response.status_code,
            response.text[:200],
        )
        raise RuntimeError(f"telegram sendPhoto returned {response.status_code}")
    return response.json()


def send_voice(chat_id: str, audio: bytes, caption: str = "") -> dict:
    """Send one voice note. Telegram requires OGG/OPUS for the voice bubble."""
    files = {"voice": ("voice.ogg", audio, "audio/ogg")}
    data = {"chat_id": chat_id}
    if caption:
        data["caption"] = caption[:1024]
    response = httpx.post(
        _api_url("sendVoice"), data=data, files=files, timeout=60.0
    )
    if response.status_code >= 400:
        logger.warning(
            "telegram sendVoice returned %s: %s",
            response.status_code,
            response.text[:200],
        )
        raise RuntimeError(f"telegram sendVoice returned {response.status_code}")
    return response.json()


def send_text(chat_id: str, text: str) -> dict:
    response = httpx.post(
        _api_url("sendMessage"),
        json={"chat_id": chat_id, "text": text},
        timeout=_TIMEOUT_SECONDS,
    )
    if response.status_code >= 400:
        logger.warning(
            "telegram sendMessage returned %s: %s",
            response.status_code,
            response.text[:200],
        )
        raise RuntimeError(f"telegram sendMessage returned {response.status_code}")
    return response.json()
