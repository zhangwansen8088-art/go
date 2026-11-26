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


def ocr_image(data: bytes) -> tuple[str, list[float]]:
    """``(text, block_confidences)`` for one image.

    The confidences come from Tesseract's TSV output and are what lets the
    caller tell a real reading from debris: on measured samples a text
    screenshot sits at median 96, an illustration's fragments at 31. Plain text
    alone cannot make that distinction — the fragments are real words.
    """
    """OCR with a light preprocessing pass.

    Phone screenshots arrive at whatever size the device made them; Tesseract
    is tuned for ~300 DPI print, so a 2× grayscale upscale measurably beats
    feeding the raw bytes (it was the difference between noise and a readable
    line on a real screenshot). ffmpeg is in the image for this one step.
    """
    with tempfile.TemporaryDirectory() as tmp:
        raw_path = os.path.join(tmp, "in.img")
        big_path = os.path.join(tmp, "big.png")
        with open(raw_path, "wb") as handle:
            handle.write(data)
        prepared = raw_path
        try:
            subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                 "-i", raw_path, "-vf", "scale=iw*2:ih*2,format=gray", big_path],
                check=True,
                capture_output=True,
                timeout=30,
            )
            prepared = big_path
        except (subprocess.SubprocessError, OSError):
            # Preprocessing is best-effort; raw bytes still go to tesseract.
            pass
        result = subprocess.run(
            ["tesseract", prepared, "stdout", "-l", LANGS, "--psm", PSM, "tsv"],
            capture_output=True,
            timeout=60,
        )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.decode("utf-8", "ignore")[:200])

    # TSV: level, page, block, par, line, word, left, top, width, height,
    # conf, text. A word row has level 5 and a numeric confidence.
    text_lines: dict[tuple[str, str, str, str], list[str]] = {}
    confidences: list[float] = []
    for row in result.stdout.decode("utf-8", "ignore").splitlines()[1:]:
        cells = row.split("\t")
        if len(cells) < 12:
            continue
        word = cells[11].strip()
        if not word:
            continue
        try:
            conf = float(cells[10])
        except ValueError:
            continue
        if conf < 0:
            continue
        confidences.append(conf)
        key = (cells[1], cells[2], cells[3], cells[4])
        text_lines.setdefault(key, []).append(word)

    text = "\n".join(" ".join(words) for words in text_lines.values()).strip()
    print(
        f"ocr: {len(text)} chars, {len(confidences)} blocks",
        file=sys.stderr,
    )
    return text, confidences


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
            text, confidences = ocr_image(data)
        except Exception as exc:  # never leak a traceback to the caller
            print(f"ocr failed: {exc}", file=sys.stderr)
            self._json(500, {"error": "ocr failed"})
            return
        self._json(200, {"text": text, "confidences": confidences})

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("ocr: " + fmt % args + "\n")


if __name__ == "__main__":
    print(f"OCR sidecar on :{PORT} ({LANGS})", file=sys.stderr)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
