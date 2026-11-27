"""A voice note recorded in the console goes out as a voice note.

Telegram has a real voice type (``sendVoice``, OGG/OPUS in a bubble) — the
backend already had a client for it, and nothing ever called it. WhatsApp and
Messenger have no such type: audio is uploaded first and referenced by id,
the same way an image already is.

The two things that must hold everywhere:

* **The record exists afterwards.** A sent voice note joins the thread the
  same way a sent text or picture does; otherwise it vanishes on reload, which
  is the bug this whole outbound path was built to end.
* **A platform that cannot carry it says so.** Silently dropping the audio and
  sending nothing would look like a successful send.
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


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"vn-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _wire(monkeypatch, user_id: int, **platforms):
    """Make each named platform look configured."""
    from app.config import settings

    monkeypatch.setattr(settings, "telegram_bot_token", "t", raising=False)
    monkeypatch.setattr(settings, "telegram_secret_token", "s", raising=False)
    monkeypatch.setattr(settings, "telegram_user_id", user_id, raising=False)
    if "whatsapp" in platforms:
        monkeypatch.setattr(settings, "whatsapp_access_token", "w", raising=False)
        monkeypatch.setattr(settings, "whatsapp_phone_number_id", "p", raising=False)
        monkeypatch.setattr(settings, "whatsapp_verify_token", "v", raising=False)
        monkeypatch.setattr(settings, "whatsapp_app_secret", "a", raising=False)
        monkeypatch.setattr(settings, "whatsapp_user_id", user_id, raising=False)


def _rows() -> list:
    from app.db import SessionLocal
    from app.models.outbound_message import OutboundMessage

    with SessionLocal() as session:
        return session.query(OutboundMessage).all()


OGG = b"OggS" + b"\x00" * 32


def test_a_recorded_note_is_sent_and_recorded(http, monkeypatch):
    user_id = _user()
    _wire(monkeypatch, user_id)

    from app.gateways import telegram

    calls = []
    monkeypatch.setattr(
        telegram, "send_voice", lambda to, audio, caption="": calls.append((to, audio, caption)) or {"ok": True}
    )

    response = http.post(
        "/api/gateways/telegram/send-voice",
        data={"to": "15551234567", "user_id": str(user_id)},
        files={"voice": ("note.ogg", OGG, "audio/ogg")},
    )

    assert response.status_code == 200
    assert calls and calls[0][0] == "15551234567"
    assert calls[0][1] == OGG

    rows = _rows()
    assert len(rows) == 1
    assert rows[0].status == "sent"
    assert rows[0].to_handle == "15551234567"


def test_the_voice_note_media_is_kept_so_the_thread_can_play_it(http, monkeypatch):
    user_id = _user()
    _wire(monkeypatch, user_id)

    from app import media_store
    from app.gateways import telegram

    monkeypatch.setattr(telegram, "send_voice", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(
        media_store,
        "put_media",
        lambda uid, ext, data, ctype: media_store.MediaRef(
            bucket="media", key=f"{uid}/{ext}.ogg", content_type=ctype, size=len(data)
        ),
    )

    http.post(
        "/api/gateways/telegram/send-voice",
        data={"to": "15551234567", "user_id": str(user_id)},
        files={"voice": ("note.ogg", OGG, "audio/ogg")},
    )

    row = _rows()[0]
    assert row.media_key, "语音必须留一份，否则对话页放不了"
    assert row.media_type == "audio/ogg"


def test_a_failed_voice_send_is_recorded_as_failed(http, monkeypatch):
    user_id = _user()
    _wire(monkeypatch, user_id)

    from app.gateways import telegram

    def boom(*a, **k):
        raise RuntimeError("telegram sendVoice returned 400")

    monkeypatch.setattr(telegram, "send_voice", boom)

    response = http.post(
        "/api/gateways/telegram/send-voice",
        data={"to": "15551234567", "user_id": str(user_id)},
        files={"voice": ("note.ogg", OGG, "audio/ogg")},
    )

    assert response.status_code == 502
    row = _rows()[0]
    assert row.status == "failed"
    assert "400" in (row.error or "")
    # A failed voice note recorded as the image placeholder would tell the
    # reader they tried to send a picture.
    assert row.content == "（语音）", row.content


def test_an_empty_upload_is_refused(http, monkeypatch):
    user_id = _user()
    _wire(monkeypatch, user_id)

    response = http.post(
        "/api/gateways/telegram/send-voice",
        data={"to": "15551234567", "user_id": str(user_id)},
        files={"voice": ("note.ogg", b"", "audio/ogg")},
    )

    assert response.status_code == 422
    assert _rows() == []


def test_an_oversized_upload_is_refused(http, monkeypatch):
    user_id = _user()
    _wire(monkeypatch, user_id)

    big = b"OggS" + b"\x00" * (5 * 1024 * 1024 + 1)

    response = http.post(
        "/api/gateways/telegram/send-voice",
        data={"to": "15551234567", "user_id": str(user_id)},
        files={"voice": ("note.ogg", big, "audio/ogg")},
    )

    assert response.status_code == 413
    assert _rows() == []


def test_a_platform_with_no_audio_path_still_refuses_clearly(http, monkeypatch):
    """Every sendable platform now carries a voice note (Telegram as a bubble,
    WhatsApp and Messenger as audio). What remains is a platform the console
    cannot send to at all — that must say so rather than answer 200."""
    user_id = _user()
    _wire(monkeypatch, user_id)

    response = http.post(
        "/api/gateways/signal/send-voice",
        data={"to": "15551234567", "user_id": str(user_id)},
        files={"voice": ("note.ogg", OGG, "audio/ogg")},
    )

    assert response.status_code == 404  # unknown gateway
    assert _rows() == []
