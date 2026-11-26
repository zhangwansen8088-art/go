"""Video messages: a client for the video sidecar, shaped like ocr/asr.

Same contract as :mod:`app.ocr` and :mod:`app.asr` — bytes in, text out, every
failure returns ``None`` — because a webhook must answer 200 no matter what the
sidecar does. A broken video reader cannot be allowed to make Meta retry the
same delivery for days.

Everything expensive (ffmpeg probing, frame extraction, audio demuxing) lives
in the sidecar, not in the api process: the gateway calls this on the webhook
path, and running an ffmpeg decode there would hold the delivery open for tens
of seconds. See ``deploy/sidecars/video_server.py``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

#: Same ceiling as the other media paths (``meta.MAX_MEDIA_BYTES``); the sidecar
#: enforces its own copy, this one just avoids shipping a huge body.
MAX_VIDEO_BYTES = 25 * 1024 * 1024

#: Frame extraction is slow on a 2-core box; the sidecar's own caps bound the
#: work, this bounds how long the webhook waits for it.
_TIMEOUT_SECONDS = 150.0


@dataclass(frozen=True)
class VideoReading:
    """What one video yielded."""

    text: str


def _settings():
    from app.config import settings

    return settings


def is_enabled() -> bool:
    """On when a video sidecar is configured.

    Unset means videos are stored and given a placeholder line, never parsed:
    frame extraction saturates a small box's cores, so this is a switch an
    operator turns on deliberately.
    """
    return bool(_settings().video_base_url)


def read(video: bytes) -> VideoReading | None:
    """Read one video; ``None`` when disabled, unreachable, or textless."""
    settings = _settings()
    if not video or not settings.video_base_url:
        return None
    if len(video) > MAX_VIDEO_BYTES:
        logger.info("video exceeds %d bytes; not read", MAX_VIDEO_BYTES)
        return None

    url = settings.video_base_url.rstrip("/") + "/read"
    try:
        response = httpx.post(
            url,
            content=video,
            headers={"Content-Type": "application/octet-stream"},
            timeout=_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        logger.warning("video sidecar unreachable: %s", exc)
        return None
    if response.status_code >= 400:
        logger.warning("video sidecar returned %s", response.status_code)
        return None
    try:
        text = str(response.json().get("text") or "").strip()
    except (ValueError, AttributeError):
        logger.warning("video sidecar returned a non-JSON body")
        return None
    if not text:
        # Nothing was readable. The caller stores the file and says so; an
        # empty string here would read like a successful blank reading.
        return None
    return VideoReading(text=text)
