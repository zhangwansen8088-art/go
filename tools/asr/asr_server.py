#!/usr/bin/env python3
"""Local speech-to-text sidecar: ffmpeg + whisper.cpp.

Same shape as the OCR sidecar — ``POST /asr`` with the raw audio bytes returns
``{"text": "..."}`` — so the backend needs no knowledge of whisper.

Why a sidecar: whisper.cpp and its Metal acceleration live on the host, not in
the Linux backend container. Chat voice notes arrive as ogg/opus (WhatsApp) or
m4a (Messenger), both of which whisper.cpp will not read directly, so every
request goes through ffmpeg to 16 kHz mono WAV first.

Run::

    ./tools/asr/run.sh          # listens on 127.0.0.1:8791

Requires: ``brew install whisper-cpp ffmpeg`` and the model file in
``models/`` (see README).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = 8791
HERE = Path(__file__).resolve().parent
MODEL = HERE / "models" / "ggml-large-v3-turbo-q5_0.bin"

#: whisper-cli is heavy; one transcription at a time keeps latency predictable
#: and stop the machine thrashing when several voice notes arrive together.
_LOCK = threading.Lock()


def transcribe(data: bytes) -> str:
    """Decode ``data`` to 16 kHz mono WAV, then run whisper.cpp on it."""
    if not MODEL.exists():
        raise RuntimeError(f"model missing: {MODEL}")
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "in.audio"
        wav = Path(tmp) / "in.wav"
        out_prefix = Path(tmp) / "out"
        src.write_bytes(data)

        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(src), "-ar", "16000", "-ac", "1", str(wav)],
            check=True,
            capture_output=True,
        )

        with _LOCK:
            subprocess.run(
                ["whisper-cli", "-m", str(MODEL), "-f", str(wav),
                 "-l", "zh", "-np", "-otxt", "-of", str(out_prefix)],
                check=True,
                capture_output=True,
            )

        text_path = Path(str(out_prefix) + ".txt")
        if not text_path.exists():
            return ""
        text = text_path.read_text(encoding="utf-8").strip()
    # whisper.cpp writes one paragraph per line with leading spaces.
    return " ".join(line.strip() for line in text.splitlines() if line.strip())


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path == "/health":
            self._send_json(200, {"ok": MODEL.exists()})
            return
        self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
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
            self._send_json(400, {"error": "empty body"})
            return
        try:
            text = transcribe(data)
        except Exception as exc:
            print(f"asr failed: {exc}", file=sys.stderr)
            self._send_json(500, {"error": "transcription failed"})
            return
        self._send_json(200, {"text": text})

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("asr: " + fmt % args + "\n")


def main() -> None:
    if not MODEL.exists():
        sys.exit(
            f"缺模型文件：{MODEL}\n"
            "请下载 ggml-large-v3-turbo-q5_0.bin 放到 models/（见 README）"
        )
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"ASR sidecar listening on http://127.0.0.1:{PORT}", file=sys.stderr)
    server.serve_forever()


if __name__ == "__main__":
    main()
