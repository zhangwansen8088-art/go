#!/usr/bin/env python3
"""Local OCR sidecar for image messages, using macOS Vision.

Why a sidecar: the backend runs in a Linux container where macOS Vision does
not exist. This process runs on the host, and the backend reaches it through
``OCR_BASE_URL``. The wire contract is deliberately tiny — ``POST /ocr`` with
the raw image bytes returns ``{"text": "..."}`` — so a different engine
(tesseract, PaddleOCR, a cloud API) can replace this file without touching the
backend.

Run::

    ./tools/ocr/run.sh            # creates .venv on first use, listens on 8790

Requires macOS (Vision is a system framework); no network, no API key.
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import Quartz
import Vision
from Foundation import NSData

PORT = 8790


def ocr_image(data: bytes) -> str:
    """Recognise text in one image; empty string when there is none."""
    ns_data = NSData.dataWithBytes_length_(data, len(data))
    source = Quartz.CGImageSourceCreateWithData(ns_data, None)
    if source is None:
        return ""
    image = Quartz.CGImageSourceCreateImageAtIndex(source, 0, None)
    if image is None:
        return ""

    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    # Chinese first: most of this data is Chinese chat screenshots. English
    # stays for mixed content; adding languages costs time per request.
    request.setRecognitionLanguages_(["zh-Hans", "en-US"])
    request.setUsesLanguageCorrection_(True)

    handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(
        image, None
    )
    ok, _error = handler.performRequests_error_([request], None)
    if not ok:
        return ""

    lines: list[str] = []
    for observation in request.results() or []:
        candidates = observation.topCandidates_(1)
        if candidates:
            lines.append(str(candidates[0].string()))
    return "\n".join(lines)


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
            self._send_json(200, {"ok": True})
            return
        self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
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
            self._send_json(400, {"error": "empty body"})
            return
        try:
            text = ocr_image(data)
        except Exception as exc:  # never leak a traceback to the caller
            print(f"ocr failed: {exc}", file=sys.stderr)
            self._send_json(500, {"error": "ocr failed"})
            return
        self._send_json(200, {"text": text})

    def log_message(self, fmt: str, *args) -> None:  # quieter default logging
        sys.stderr.write("ocr: " + fmt % args + "\n")


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"OCR sidecar listening on http://127.0.0.1:{PORT}", file=sys.stderr)
    server.serve_forever()


if __name__ == "__main__":
    main()
