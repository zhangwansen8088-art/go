"""A browser recording must reach Telegram as a voice bubble, not a file.

Telegram's ``sendVoice`` only renders a bubble for Ogg/Opus. Sending WebM —
what a browser on Linux produces — is accepted by the API and lands as an
audio file with a play button and a duration of 00:00, which is not a voice
note to the person receiving it.

The api image has no ffmpeg; the video sidecar does. So the api re-containers
the bytes there, and falls back to sending the original when it cannot. A
voice note that arrives as a file is worse than a bubble, a send that fails is
worse than both.
"""

import uuid
from datetime import datetime, timezone

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture
def http(alembic_runner):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as t:
        yield t


WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 32
OGG = b"OggS" + b"\x00" * 32


def _stub_storage(monkeypatch):
    """Stand in for object storage, which is not configured under test."""
    from app import media_store

    monkeypatch.setattr(
        media_store,
        "put_media",
        lambda uid, ext, data, ctype: media_store.MediaRef(
            bucket="media", key=f"{uid}/{ext}.ogg", content_type=ctype, size=len(data)
        ),
    )


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"vt-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _wire(monkeypatch, user_id: int, sidecar=None):
    from app.config import settings
    from app.gateways import telegram

    monkeypatch.setattr(settings, "telegram_bot_token", "t", raising=False)
    monkeypatch.setattr(settings, "telegram_secret_token", "s", raising=False)
    monkeypatch.setattr(settings, "telegram_user_id", user_id, raising=False)
    monkeypatch.setattr(settings, "video_base_url", "http://video:8792", raising=False)

    sent = []
    monkeypatch.setattr(
        telegram, "send_voice", lambda to, audio, caption="": sent.append(audio) or {"ok": True}
    )
    return sent


def _post(http, user_id: int, data: bytes = WEBM):
    return http.post(
        "/api/gateways/telegram/send-voice",
        data={"to": "15551234567", "user_id": str(user_id)},
        files={"voice": ("note.webm", data, "audio/webm")},
    )


def _row():
    from app.db import SessionLocal
    from app.models.outbound_message import OutboundMessage

    with SessionLocal() as session:
        return session.query(OutboundMessage).first()


class _Response:
    def __init__(self, status=200, content=b""):
        self.status_code = status
        self.content = content


def test_a_webm_recording_is_converted_before_sending(http, monkeypatch):
    user_id = _user()
    sent = _wire(monkeypatch, user_id)
    _stub_storage(monkeypatch)

    import httpx

    calls = []

    def fake_post(url, content=None, **kw):
        calls.append(url)
        return _Response(200, OGG)

    monkeypatch.setattr(httpx, "post", fake_post)

    _post(http, user_id)

    assert "/transcode-voice" in calls[-1]
    assert sent and sent[0].startswith(b"OggS"), "Telegram 收到的必须是 Ogg"
    assert _row().media_type == "audio/ogg"


def test_an_already_ogg_recording_is_sent_untouched(http, monkeypatch):
    """Re-containering Ogg into Ogg is a pointless round trip."""
    user_id = _user()
    sent = _wire(monkeypatch, user_id)
    _stub_storage(monkeypatch)

    import httpx

    def boom(*a, **kw):
        raise AssertionError("sidecar must not be called for Ogg input")

    monkeypatch.setattr(httpx, "post", boom)

    _post(http, user_id, OGG)

    assert sent and sent[0] == OGG
    assert _row().media_type == "audio/ogg"


def test_an_unreachable_sidecar_does_not_stop_the_send(http, monkeypatch):
    user_id = _user()
    sent = _wire(monkeypatch, user_id)

    import httpx

    def refused(*a, **kw):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "post", refused)

    response = _post(http, user_id)

    assert response.status_code == 200
    assert sent and sent[0] == WEBM, "原样发出，而不是不发"
    assert _row().status == "sent"


def test_a_sidecar_refusal_falls_back_to_the_original(http, monkeypatch):
    user_id = _user()
    sent = _wire(monkeypatch, user_id)

    import httpx

    monkeypatch.setattr(
        httpx, "post", lambda *a, **kw: _Response(200, b'{"ok": false}')
    )

    response = _post(http, user_id)

    assert response.status_code == 200
    assert sent and sent[0] == WEBM


def test_the_kept_copy_is_the_converted_one(http, monkeypatch):
    """What the thread plays back should be what was sent."""
    user_id = _user()
    _wire(monkeypatch, user_id)

    import httpx
    from app import media_store

    monkeypatch.setattr(httpx, "post", lambda *a, **kw: _Response(200, OGG))
    kept = []
    monkeypatch.setattr(
        media_store,
        "put_media",
        lambda uid, ext, data, ctype: kept.append((data, ctype)) or media_store.MediaRef(
            bucket="media", key=f"{uid}/{ext}.ogg", content_type=ctype, size=len(data)
        ),
    )

    _post(http, user_id)

    assert kept and kept[0][0] == OGG
    assert kept[0][1] == "audio/ogg"
