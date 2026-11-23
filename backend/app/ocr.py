"""Optional local OCR sidecar used to turn image messages into text.

The backend ships in a Linux container; macOS Vision (and most cheap offline
OCR) is not available there. So OCR is a *sidecar*: any process on the host
that answers ``POST {OCR_BASE_URL}/ocr`` with a multipart ``file`` field and
returns ``{"text": "..."}``. ``tools/ocr/ocr_server.py`` is the macOS Vision
implementation; the contract is that small so a different engine can be
dropped in without touching this code.

Off by default. Every failure returns ``None`` and the caller skips the
message — OCR must never fail a webhook delivery, because Meta retries failed
deliveries and a broken OCR would mean the same image arriving for days.
"""

from __future__ import annotations

import logging

import httpx

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 30.0


def is_enabled() -> bool:
    from app.config import settings

    return bool(settings.ocr_base_url)


def recognize(image: bytes, filename: str = "image.jpg") -> str | None:
    """OCR one image; ``None`` when disabled, unreachable, or textless.

    The body is the raw image bytes: multipart would be the only other choice
    and it buys nothing when both sides are code we control.
    """
    from app.config import settings

    if not image or not settings.ocr_base_url:
        return None
    url = settings.ocr_base_url.rstrip("/") + "/ocr"
    try:
        response = httpx.post(
            url,
            content=image,
            headers={"Content-Type": "application/octet-stream"},
            timeout=_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        logger.warning("ocr sidecar unreachable: %s", exc)
        return None
    if response.status_code >= 400:
        logger.warning("ocr sidecar returned %s", response.status_code)
        return None
    try:
        text = str(response.json().get("text") or "").strip()
    except (ValueError, AttributeError):
        logger.warning("ocr sidecar returned a non-JSON body")
        return None
    return text or None
