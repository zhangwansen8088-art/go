"""Optional local speech-to-text sidecar for voice messages.

Same shape as :mod:`app.ocr`: the backend runs in a Linux container, the
engine (whisper.cpp) runs on the host, and the contract is one endpoint —
``POST {ASR_BASE_URL}/asr`` with the raw audio bytes returns
``{"text": "..."}``. ``tools/asr/asr_server.py`` implements it with ffmpeg +
whisper.cpp; another engine can replace it without touching this file.

Off by default. Every failure returns ``None`` and the caller skips the
message: a webhook must answer 200 or Meta retries the same delivery forever.
"""

from __future__ import annotations

import logging

import httpx

logger = logging.getLogger(__name__)

#: Voice notes are short but whisper on a cold model can take a while.
_TIMEOUT_SECONDS = 120.0


def is_enabled() -> bool:
    from app.config import settings

    return bool(settings.asr_base_url)


def transcribe(audio: bytes) -> str | None:
    """Transcribe one voice message; ``None`` when disabled or on failure."""
    from app.config import settings

    if not audio or not settings.asr_base_url:
        return None
    url = settings.asr_base_url.rstrip("/") + "/asr"
    try:
        response = httpx.post(
            url,
            content=audio,
            headers={"Content-Type": "application/octet-stream"},
            timeout=_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        logger.warning("asr sidecar unreachable: %s", exc)
        return None
    if response.status_code >= 400:
        logger.warning("asr sidecar returned %s", response.status_code)
        return None
    try:
        text = str(response.json().get("text") or "").strip()
    except (ValueError, AttributeError):
        logger.warning("asr sidecar returned a non-JSON body")
        return None
    return text or None
