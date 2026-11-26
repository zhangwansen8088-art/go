"""Thin HTTP clients for the OCR and ASR sidecars, for the video sidecar.

The video sidecar does not import the api's ``app.ocr``/``app.asr``: those
modules read ``app.config``, which would drag the whole application package (and
its database settings) into an image whose only job is ffmpeg. The wire contract
is one POST with the raw bytes, so a twenty-line client is the honest amount of
coupling here.

Every failure returns ``None``, matching the api's clients: a broken OCR engine
must not make a video unreadable *and* an error.
"""

from __future__ import annotations

import os

import httpx

OCR_URL = (os.environ.get("OCR_BASE_URL") or "").rstrip("/")
ASR_URL = (os.environ.get("ASR_BASE_URL") or "").rstrip("/")

_OCR_TIMEOUT = 30.0
_ASR_TIMEOUT = 120.0


class _Client:
    def __init__(self, base_url: str, path: str, timeout: float) -> None:
        self._base = base_url
        self._path = path
        self._timeout = timeout

    def is_enabled(self) -> bool:
        return bool(self._base)

    def _post(self, data: bytes) -> str | None:
        if not data or not self._base:
            return None
        try:
            response = httpx.post(
                self._base + self._path,
                content=data,
                headers={"Content-Type": "application/octet-stream"},
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            print(f"sidecar {self._path} unreachable: {exc}", flush=True)
            return None
        if response.status_code >= 400:
            print(f"sidecar {self._path} returned {response.status_code}", flush=True)
            return None
        try:
            return str(response.json().get("text") or "").strip() or None
        except (ValueError, AttributeError):
            return None


class OcrClient(_Client):
    def __init__(self) -> None:
        super().__init__(OCR_URL, "/ocr", _OCR_TIMEOUT)

    def recognize(self, image: bytes, filename: str = "frame.jpg") -> str | None:
        return self._post(image)


class AsrClient(_Client):
    def __init__(self) -> None:
        super().__init__(ASR_URL, "/asr", _ASR_TIMEOUT)

    def transcribe(self, audio: bytes) -> str | None:
        return self._post(audio)