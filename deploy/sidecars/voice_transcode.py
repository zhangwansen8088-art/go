"""Turn a browser recording into the container Telegram plays as a voice bubble.

Telegram's ``sendVoice`` wants OGG/OPUS. A browser records whatever its
MediaRecorder supports — Chrome and Firefox can do Ogg/Opus, Safari and
Chromium-on-Linux produce WebM/Opus. Sending WebM straight through is accepted
by the API, but it lands as an audio *file* (a play button and a duration of
00:00) rather than the waveform bubble a voice note gets.

So the bytes are re-containerised here. Only the container changes when the
codec is already Opus: ``-c:a copy`` into Ogg is cheap and lossless. A browser
that records something else gets a real transcode to Opus.
"""

from __future__ import annotations

import logging
import subprocess
import tempfile

logger = logging.getLogger(__name__)

#: The same ceiling the api enforces before it forwards the bytes.
MAX_AUDIO_BYTES = 5 * 1024 * 1024

#: A voice note longer than this is refused rather than cut: half a sentence
#: is worse than a clear "too long".
MAX_AUDIO_SECONDS = 300

#: Opus in Ogg, mono, 48 kHz — what Telegram renders as a voice message.
_ENCODE_ARGS = [
    "-c:a", "libopus",
    "-b:a", "32k",
    "-ar", "48000",
    "-ac", "1",
    "-application", "voip",
]


def to_ogg_opus(data: bytes) -> bytes | None:
    """Return OGG/OPUS bytes, or ``None`` when the input cannot be converted.

    ``None`` never means the recording is lost: the caller falls back to
    sending what it has. A voice note that arrives as a file is worse than a
    bubble but far better than a send that fails.
    """
    if not data or len(data) > MAX_AUDIO_BYTES:
        return None

    with tempfile.TemporaryDirectory() as work:
        source = f"{work}/in"
        target = f"{work}/out.ogg"
        with open(source, "wb") as handle:
            handle.write(data)

        # The codec is already Opus in every browser that records for voice
        # (Chrome, Firefox, Safari all ship Opus); only the container differs.
        # Copying avoids a generation of quality loss and is near-instant.
        if _remux(source, target):
            return _read(target, b"OggS")
        logger.info("audio remux failed; transcoding to opus")
        if _transcode(source, target):
            return _read(target, b"OggS")
    return None


def to_mp3(data: bytes) -> bytes | None:
    """Return MP3 bytes, for the platforms that want it.

    WhatsApp and Messenger both accept ``audio/mpeg``. Neither plays a WebM
    container, and WhatsApp plays Ogg only when it carries Opus — MP3 is the
    common denominator that both of them open on any phone.
    """
    if not data or len(data) > MAX_AUDIO_BYTES:
        return None
    if data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return data  # already MP3

    with tempfile.TemporaryDirectory() as work:
        source = f"{work}/in"
        target = f"{work}/out.mp3"
        with open(source, "wb") as handle:
            handle.write(data)
        if not _run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", source, "-vn", "-c:a", "libmp3lame", "-b:a", "64k",
            "-ar", "44100", "-ac", "1", "-f", "mp3", target,
        ]):
            return None
        return _read(target, b"ID3") or _read(target, b"\xff")


def _remux(source: str, target: str) -> bool:
    return _run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                 "-i", source, "-vn", "-c:a", "copy", "-f", "ogg", target])


def _transcode(source: str, target: str) -> bool:
    return _run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                 "-i", source, "-vn", *_ENCODE_ARGS, "-f", "ogg", target])


def _run(args: list[str]) -> bool:
    try:
        result = subprocess.run(
            args, capture_output=True, timeout=60, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("ffmpeg did not run: %s", exc)
        return False
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()[:200]
        logger.info("ffmpeg exited %s: %s", result.returncode, detail)
        return False
    return True


def _read(path: str, magic: bytes) -> bytes | None:
    """The file's bytes, if it is non-empty and starts with ``magic``.

    Checking the signature catches the case where ffmpeg exits 0 but writes a
    file in a container the caller did not ask for — sending that on would look
    like success while the recipient cannot play it.
    """
    try:
        with open(path, "rb") as handle:
            blob = handle.read()
    except OSError:
        return None
    if not blob or not blob.startswith(magic):
        return None
    return blob
