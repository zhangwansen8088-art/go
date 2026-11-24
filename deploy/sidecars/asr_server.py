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


def transcribe(data: bytes) -> str:
    with tempfile.NamedTemporaryFile(suffix=".audio", delete=True) as src:
        src.write(data)
        src.flush()
        wav_path = src.name + ".wav"
        try:
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                 "-i", src.name, "-ar", "16000", "-ac", "1", wav_path],
                check=True,
                capture_output=True,
            )
            with _LOCK:
                segments, _info = _model().transcribe(
                    wav_path, language=LANGUAGE, beam_size=1
                )
                return "".join(segment.text for segment in segments).strip()
        finally:
            if os.path.exists(wav_path):
                os.unlink(wav_path)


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
            text = transcribe(data)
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
