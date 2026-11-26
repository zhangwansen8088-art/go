#!/usr/bin/env python3
"""Video sidecar for the Linux deployment.

The api container should not run ffmpeg: frame extraction saturates the box's
cores, and the gateway calls the video reader on the webhook path — decoding
there would hold a delivery open for tens of seconds. So this is a separate
service with its own memory cap and its own one-at-a-time lock.

Its job is deliberately narrow:

POST /read   body: video bytes (mp4/mov/…)  ->  {"text": "…"} | {"text": ""}
GET  /health                                ->  {"ok": true}

``{"text": ""}`` means "nothing usable came out" — a muted clip with no on-screen
text, or a file ffmpeg cannot decode. That is not an error: the caller stores the
file with a placeholder line.

The reading itself is :mod:`video_core` (ffmpeg work, with its own tests); the
OCR/ASR access is :mod:`sidecar_clients`. This file is only the wire.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PORT = int(os.environ.get("PORT", "8792"))

#: One video at a time. The box has two cores and the ASR sidecar shares them;
#: queueing beats thrashing.
_LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _reply(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 (http.server's naming)
        if self.path.rstrip("/") == "/health":
            self._reply(200, {"ok": True})
            return
        self._reply(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") != "/read":
            self._reply(404, {"error": "not found"})
            return

        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            self._reply(400, {"error": "empty body"})
            return
        data = self.rfile.read(length)

        try:
            from sidecar_clients import AsrClient, OcrClient
            from video_core import read
        except Exception as exc:  # an import failure is a deployment problem
            sys.stderr.write("video modules unavailable: %s\n" % exc)
            self._reply(500, {"error": "video module unavailable"})
            return

        with _LOCK:
            try:
                reading = read(data, OcrClient(), AsrClient())
            except Exception as exc:  # a decode failure must not kill the server
                sys.stderr.write("video read failed: %s\n" % exc)
                self._reply(200, {"text": ""})
                return

        self._reply(200, {"text": reading.text if reading else ""})


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    sys.stderr.write("video sidecar listening on %d\n" % PORT)
    server.serve_forever()


if __name__ == "__main__":
    main()