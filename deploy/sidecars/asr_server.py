#!/usr/bin/env python3
"""Speech-to-text sidecar for the Linux deployment: audio bytes in, {"text": ...}.

Same wire contract as tools/asr/asr_server.py (the whisper.cpp one used
locally). Runs faster-whisper on CPU: the small model is ~250 MB in RAM and
transcribes a chat voice note in a few seconds on two cores, which fits this
box. The model is baked into the image at build time so a restart never has
to reach the network.

POST /asr   body: audio bytes (ogg/m4a/mp3/…)  ->  {"text": "…"}
GET  /health                                   ->  {"ok": true, "model": "…"}
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8791"))
MODEL_NAME = os.environ.get("ASR_MODEL", "small")
LANGUAGE = os.environ.get("ASR_LANG", "zh")

#: One transcription at a time: the box has two cores and the model is the
#: only heavy thing on them; queueing beats thrashing.
_LOCK = threading.Lock()
_MODEL = None


def _model():
    global _MODEL
    if _MODEL is None:
        from faster_whisper import WhisperModel

        _MODEL = WhisperModel(
            MODEL_NAME, device="cpu", compute_type="int8", cpu_threads=2
        )
    return _MODEL


def transcribe(data: bytes) -> tuple[str, float | None]:
    """Decode with ffmpeg straight to float32, then run the model on the array.

    faster-whisper decodes with PyAV when given a path, and current PyAV no
    longer accepts the ``metadata_errors`` argument faster-whisper passes — a
    version mismatch that fails at request time. Handing it a numpy array
    skips PyAV entirely; ffmpeg is already here and is more forgiving with
    chat-app audio containers anyway.
    """
    import numpy as np

    with tempfile.NamedTemporaryFile(suffix=".audio", delete=True) as src:
        src.write(data)
        src.flush()
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error",
             "-i", src.name, "-f", "f32le", "-acodec", "pcm_f32le",
             "-ar", "16000", "-ac", "1", "-"],
            check=True,
            capture_output=True,
        )
    audio = np.frombuffer(result.stdout, dtype=np.float32)
    with _LOCK:
        # Whisper defaults to Traditional Chinese for zh audio; the prompt
        # biases it to Simplified, which is what the chat data uses.
        #
        # ``vad_filter`` is the guard against the model inventing speech over
        # silence: without it a sine wave transcribes to "请点赞 订阅 转发 打赏".
        # The highest ``no_speech_prob`` seen is reported alongside the text so
        # the caller can refuse a segment the model itself doubts.
        segments, _info = _model().transcribe(
            audio,
            language=LANGUAGE,
            beam_size=1,
            initial_prompt="以下是一段普通话对话，使用简体中文。",
            vad_filter=True,
            no_speech_threshold=0.6,
        )
        parts: list[str] = []
        worst_no_speech: float | None = None
        for segment in segments:
            parts.append(segment.text)
            prob = getattr(segment, "no_speech_prob", None)
            if isinstance(prob, (int, float)):
                worst_no_speech = max(worst_no_speech or 0.0, float(prob))
        text = "".join(parts).strip()
    print(
        f"asr: {len(text)} chars, no_speech={worst_no_speech}",
        file=sys.stderr,
    )
    return text, worst_no_speech


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._json(200, {"ok": True, "model": MODEL_NAME})
            return
        self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/asr":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.send_error(400)
            return
        data = self.rfile.read(length) if length else b""
        if not data:
            self._json(400, {"error": "empty body"})
            return
        try:
            text, no_speech = transcribe(data)
        except Exception as exc:
            print(f"asr failed: {exc}", file=sys.stderr)
            self._json(500, {"error": "transcription failed"})
            return
        self._json(200, {"text": text})

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("asr: " + fmt % args + "\n")


if __name__ == "__main__":
    # Warm the model at boot: the first real message should not pay for it.
    _model()
    print(f"ASR sidecar on :{PORT} (faster-whisper {MODEL_NAME})", file=sys.stderr)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
