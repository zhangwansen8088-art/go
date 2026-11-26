"""The video client, in the same shape as ocr/asr.

What is worth testing here is the contract the gateway depends on: a video
either yields text or yields nothing, and no sidecar failure is ever allowed to
propagate. A webhook that raises makes Meta retry the same delivery for days.

The reading itself lives in the sidecar (``deploy/sidecars/video_server.py``);
its ffmpeg behaviour is covered there, because the api image does not carry
ffmpeg.
"""

import pytest


@pytest.fixture(autouse=True)
def _database_url_env(database_url):
    """app.config builds settings at import; the URL must exist first."""
    yield


def _settings(monkeypatch, url: str | None):
    from app.config import settings

    monkeypatch.setattr(settings, "video_base_url", url, raising=False)
    return settings


def test_disabled_without_a_base_url(monkeypatch):
    from app import video

    _settings(monkeypatch, None)
    assert video.is_enabled() is False
    assert video.read(b"bytes") is None


def test_enabled_with_a_base_url(monkeypatch):
    from app import video

    _settings(monkeypatch, "http://video:8792")
    assert video.is_enabled() is True


def test_text_comes_back_as_a_reading(monkeypatch):
    from app import video

    _settings(monkeypatch, "http://video:8792")
    calls = []

    class _Response:
        status_code = 200

        def json(self):
            return {"text": "[视频] 画面：门口有个快递"}

    def fake_post(url, **kwargs):
        calls.append((url, kwargs.get("content")))
        return _Response()

    monkeypatch.setattr(video.httpx, "post", fake_post)

    reading = video.read(b"video-bytes")

    assert reading is not None
    assert reading.text == "[视频] 画面：门口有个快递"
    assert calls == [("http://video:8792/read", b"video-bytes")]


def test_an_empty_reading_is_none(monkeypatch):
    """Nothing readable is not an error, but it is not a text either."""
    from app import video

    _settings(monkeypatch, "http://video:8792")

    class _Response:
        status_code = 200

        def json(self):
            return {"text": "   "}

    monkeypatch.setattr(video.httpx, "post", lambda url, **kw: _Response())
    assert video.read(b"bytes") is None


def test_an_unreachable_sidecar_is_none(monkeypatch):
    from app import video

    _settings(monkeypatch, "http://video:8792")

    def boom(url, **kwargs):
        raise video.httpx.ConnectError("refused")

    monkeypatch.setattr(video.httpx, "post", boom)
    assert video.read(b"bytes") is None


def test_an_error_status_is_none(monkeypatch):
    from app import video

    _settings(monkeypatch, "http://video:8792")

    class _Response:
        status_code = 500

        def json(self):
            return {"error": "decoder exploded"}

    monkeypatch.setattr(video.httpx, "post", lambda url, **kw: _Response())
    assert video.read(b"bytes") is None


def test_a_non_json_body_is_none(monkeypatch):
    from app import video

    _settings(monkeypatch, "http://video:8792")

    class _Response:
        status_code = 200

        def json(self):
            raise ValueError("not json")

    monkeypatch.setattr(video.httpx, "post", lambda url, **kw: _Response())
    assert video.read(b"bytes") is None


def test_an_oversized_video_is_not_sent(monkeypatch):
    from app import video

    _settings(monkeypatch, "http://video:8792")
    calls = []
    monkeypatch.setattr(video.httpx, "post", lambda url, **kw: calls.append(url))

    assert video.read(b"x" * (video.MAX_VIDEO_BYTES + 1)) is None
    assert calls == []


def test_the_trailing_slash_on_the_url_does_not_double(monkeypatch):
    from app import video

    _settings(monkeypatch, "http://video:8792/")
    urls = []

    class _Response:
        status_code = 200

        def json(self):
            return {"text": "ok"}

    monkeypatch.setattr(
        video.httpx, "post", lambda url, **kw: urls.append(url) or _Response()
    )

    video.read(b"bytes")
    assert urls == ["http://video:8792/read"]


def test_the_video_client_returns_text_without_a_prefix(monkeypatch):
    """The gateway adds ``[视频] ``; if the sidecar also does, a real message
    reads "[视频] [视频] 画面：…". Caught only by running a real video through
    the gateway — in unit tests each side was mocked, so both believed they
    were right.
    """
    from app import video

    _settings(monkeypatch, "http://video:8792")

    class _Response:
        status_code = 200

        def json(self):
            return {"text": "画面：ORDER 123"}

    monkeypatch.setattr(video.httpx, "post", lambda url, **kw: _Response())

    reading = video.read(b"bytes")

    assert reading is not None
    assert reading.text == "画面：ORDER 123"
