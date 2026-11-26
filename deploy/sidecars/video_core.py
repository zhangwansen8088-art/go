"""ffmpeg work for the video sidecar: probe, six frames, the audio track.

Kept apart from the HTTP wrapper so it can be tested directly with real clips,
and apart from ``backend/app/video.py`` because the api image does not carry
ffmpeg — the api only talks to this service over HTTP.

The limits are what make this safe on a two-core box:

* a clip over ``MAX_VIDEO_SECONDS`` is refused before any decoding;
* exactly ``FRAME_COUNT`` frames, sampled evenly — scene detection would mean
  decoding the whole clip first, which is the expensive half;
* the audio is demuxed once, to 16 kHz mono, which is what the ASR sidecar
  wants anyway.
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: Same ceiling as the other media paths (``meta.MAX_MEDIA_BYTES``).
MAX_VIDEO_BYTES = 25 * 1024 * 1024

#: Longer than this and the file is kept but not read.
MAX_VIDEO_SECONDS = 90

FRAME_COUNT = 6


@dataclass(frozen=True)
class Reading:
    """What one video yielded."""

    text: str
    frames: int
    had_audio: bool


def probe_seconds(path: str) -> float | None:
    """Duration in seconds from ffprobe, or ``None`` when it cannot be read."""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("ffprobe failed: %s", exc)
        return None
    try:
        return float(result.stdout.strip())
    except (TypeError, ValueError):
        return None


def frame_times(duration: float, count: int = FRAME_COUNT) -> list[float]:
    """Evenly spaced sample points, each in the middle of its slice.

    The middle rather than the slice boundary: seeking to exactly the duration
    returns nothing on most containers, and the first frame of some clips is
    black.
    """
    if duration <= 0 or count <= 0:
        return []
    step = duration / count
    return [round(step * index + step / 2, 3) for index in range(count)]


def extract_frames(video: bytes, duration: float, count: int = FRAME_COUNT) -> list[bytes]:
    """JPEG bytes for ``count`` evenly spaced frames; skips frames that fail."""
    frames: list[bytes] = []
    with tempfile.NamedTemporaryFile(suffix=".mp4") as src:
        src.write(video)
        src.flush()
        for when in frame_times(duration, count):
            try:
                result = subprocess.run(
                    [
                        "ffmpeg", "-hide_banner", "-loglevel", "error",
                        "-ss", str(when),
                        "-i", src.name,
                        "-frames:v", "1",
                        "-f", "image2pipe", "-vcodec", "mjpeg",
                        "-q:v", "4", "-",
                    ],
                    capture_output=True,
                    timeout=30,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("frame extraction failed at %ss: %s", when, exc)
                continue
            if result.stdout:
                frames.append(result.stdout)
    return frames


def extract_audio(video: bytes) -> bytes | None:
    """The audio track as OGG/Opus mono 16 kHz, or ``None`` when there is none."""
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp4") as src:
            src.write(video)
            src.flush()
            result = subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-i", src.name,
                    "-vn", "-ac", "1", "-ar", "16000",
                    "-f", "ogg", "-c:a", "libopus", "-",
                ],
                capture_output=True,
                timeout=90,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("audio extraction failed: %s", exc)
        return None
    return result.stdout or None


def compose(frame_texts: list[str], speech: str | None) -> str:
    """One line for the event's content: what was seen, then what was said.

    No ``[视频]`` prefix here: the gateway adds it (``_VIDEO_PREFIX``), and both
    adding it produced "[视频] [视频] 画面：…" on the first real video — a
    duplicate no unit test could see, because each side was mocked.
    """
    parts: list[str] = []
    seen: list[str] = []
    for text in frame_texts:
        cleaned = " ".join(text.split())
        # Six frames of the same whiteboard yield one line, not six.
        if cleaned and cleaned not in seen:
            seen.append(cleaned)
    if seen:
        parts.append("画面：" + "；".join(seen))
    if speech:
        parts.append("音频：" + " ".join(speech.split()))
    return " ".join(parts)


def read(video: bytes, ocr, asr) -> Reading | None:
    """Full reading of one video.

    ``ocr`` and ``asr`` are any object with ``is_enabled()`` and
    ``recognize(bytes)`` / ``transcribe(bytes)``. The server passes thin HTTP
    clients pointed at the other two sidecars; the tests pass stubs. Keeping
    them as parameters is what lets this module stay free of the api package.

    ``None`` when the clip is too big, too long, or yields neither on-screen
    text nor speech — a bare "[视频] " would claim an understanding that does
    not exist.
    """
    if not video or len(video) > MAX_VIDEO_BYTES:
        return None

    with tempfile.NamedTemporaryFile(suffix=".mp4") as src:
        src.write(video)
        src.flush()
        duration = probe_seconds(src.name)

    if duration is None or duration <= 0 or duration > MAX_VIDEO_SECONDS:
        return None

    frames = extract_frames(video, duration)
    frame_texts: list[str] = []
    if frames and ocr.is_enabled():
        for frame in frames:
            text = ocr.recognize(frame, "frame.jpg")
            if text:
                frame_texts.append(text)

    speech = None
    audio = extract_audio(video)
    if audio and asr.is_enabled():
        speech = asr.transcribe(audio)

    if not frame_texts and not speech:
        return None

    return Reading(
        text=compose(frame_texts, speech),
        frames=len(frames),
        had_audio=bool(speech),
    )