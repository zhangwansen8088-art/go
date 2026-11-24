#!/usr/bin/env python3
"""OCR sidecar for the Linux deployment: raw image bytes in, {"text": ...} out.

Same wire contract as tools/ocr/ocr_server.py (the macOS Vision one the
backend talks to locally), so the backend cannot tell which engine answered.
Tesseract is chosen for the server because it is a distro package with a
Chinese model — no CUDA, no model download, and it fits the 2-core box.

POST /ocr   body: image bytes (png/jpeg/…)  ->  {"text": "…"}
GET  /health                                ->  {"ok": true, "langs": "…"}
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8790"))
LANGS = os.environ.get("OCR_LANGS", "chi_sim+eng")
#: Chat screenshots are sparse: one line per bubble. The default page
#: segmentation assumes a document and turns short lines into noise; 6 treats
#: the image as one uniform block, which is what this data actually is.
PSM = os.environ.get("OCR_PSM", "6")


def ocr_image(data: bytes) -> str:
    with tempfile.NamedTemporaryFile(suffix=".img", delete=True) as handle:
        handle.write(data)
        handle.flush()
        result = subprocess.run(
            ["tesseract", handle.name, "stdout", "-l", LANGS, "--psm", PSM],
            capture_output=True,
            timeout=60,
        )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode("utf-8", "ignore")[:200])
    return result.stdout.decode("utf-8", "ignore").strip()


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
            self._json(200, {"ok": True, "langs": LANGS})
            return
        self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/ocr":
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
            text = ocr_image(data)
        except Exception as exc:  # never leak a traceback to the caller
            print(f"ocr failed: {exc}", file=sys.stderr)
            self._json(500, {"error": "ocr failed"})
            return
        self._json(200, {"text": text})

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("ocr: " + fmt % args + "\n")


if __name__ == "__main__":
    print(f"OCR sidecar on :{PORT} ({LANGS})", file=sys.stderr)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
