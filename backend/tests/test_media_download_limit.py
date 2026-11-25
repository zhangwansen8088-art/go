"""Gateway media downloads must not buffer an unbounded response."""

from types import SimpleNamespace

import pytest


class _Response:
    def __init__(self, status: int, chunks: list[bytes]) -> None:
        self.status_code = status
        self._chunks = chunks

    def iter_bytes(self):
        for chunk in self._chunks:
            yield chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_httpx(chunks: list[bytes], status: int = 200):
    return SimpleNamespace(stream=lambda *a, **k: _Response(status, chunks))


def test_media_over_the_cap_is_dropped(monkeypatch):
    from app.gateways import meta

    half = b"x" * (meta.MAX_MEDIA_BYTES // 2 + 1)
    monkeypatch.setattr(meta, "httpx", _fake_httpx([half, half]))

    assert meta.fetch_media_url("https://cdn.example/file") is None


def test_media_within_the_cap_is_returned(monkeypatch):
    from app.gateways import meta

    monkeypatch.setattr(meta, "httpx", _fake_httpx([b"abc", b"def"]))

    assert meta.fetch_media_url("https://cdn.example/file") == b"abcdef"


def test_error_status_returns_none(monkeypatch):
    from app.gateways import meta

    monkeypatch.setattr(meta, "httpx", _fake_httpx([b"x"], status=403))

    assert meta.fetch_media_url("https://cdn.example/file") is None
