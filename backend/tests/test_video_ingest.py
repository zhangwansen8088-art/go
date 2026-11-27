"""A video reaches the ingest loop, is read, and is stored — end to end.

The video the reader was built for never actually arrived: ``_transcribe_media``
grew a ``video`` branch, but the ingest loop only called it for ``image`` and
``audio``. A video message therefore fell through both conditions and was
dropped without a stored row and without a log line — the feature looked
finished because its own unit tests called the reader directly.

This file runs the loop's real path: parse a Telegram video update, verify the
signature, and check what landed in the database.
"""

import json

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture
def client(alembic_runner):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as t:
        yield t


def _configure(monkeypatch) -> tuple[int, int]:
    from app.config import settings
    from app.db import SessionLocal
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email="vid-e2e@example.com")
        session.add(user)
        session.flush()
        src = DataSource(user_id=user.id, kind="telegram", label="TG")
        session.add(src)
        session.commit()
        user_id, source_id = user.id, src.id

    monkeypatch.setattr(settings, "telegram_bot_token", "t", raising=False)
    monkeypatch.setattr(settings, "telegram_secret_token", "s", raising=False)
    monkeypatch.setattr(settings, "telegram_user_id", user_id, raising=False)
    monkeypatch.setattr(settings, "telegram_source_id", source_id, raising=False)
    monkeypatch.setattr(settings, "video_base_url", "http://video:8792", raising=False)
    return user_id, source_id


def _video_update(update_id: int = 1) -> bytes:
    payload = {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": 111, "first_name": "阿明"},
            "chat": {"id": 111, "type": "private"},
            "date": 1_790_000_000,
            "video": {"file_id": "VID1", "duration": 4, "mime_type": "video/mp4"},
        },
    }
    return json.dumps(payload).encode()


def test_a_video_message_is_stored_with_its_reading(client, monkeypatch):
    """The ingest loop must call the reader for video, not only image/audio."""
    from app import video
    from app.api import gateways

    _configure(monkeypatch)
    monkeypatch.setattr(gateways, "_download_media", lambda p, m: b"fake-video")

    class _Reading:
        text = "画面：ORDER 12345"

    monkeypatch.setattr(video, "is_enabled", lambda: True)
    monkeypatch.setattr(video, "read", lambda blob: _Reading())

    response = client.post(
        "/api/gateways/telegram/webhook",
        content=_video_update(),
        headers={"X-Telegram-Bot-Api-Secret-Token": "s"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["received"] == 1
    assert body["imported"] == 1, "a video must be stored, not dropped"

    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        event = session.query(Event).one()
    assert event.content == "[视频] 画面：ORDER 12345"


def test_a_video_the_reader_cannot_read_is_still_stored(client, monkeypatch):
    """Nothing readable is not the same as nothing received: the file is kept
    and the placeholder says why there is no text."""
    from app import video
    from app.api import gateways

    _configure(monkeypatch)
    monkeypatch.setattr(gateways, "_download_media", lambda p, m: b"fake-video")
    monkeypatch.setattr(video, "is_enabled", lambda: True)
    monkeypatch.setattr(video, "read", lambda blob: None)

    response = client.post(
        "/api/gateways/telegram/webhook",
        content=_video_update(2),
        headers={"X-Telegram-Bot-Api-Secret-Token": "s"},
    )

    assert response.json()["imported"] == 1

    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        event = session.query(Event).one()
    assert event.content.startswith("[视频] ")
    assert "没能识读出内容" in event.content


def test_dropping_a_media_message_leaves_a_log_line(client, monkeypatch, caplog):
    """A skipped message is a decision; the log has to say it happened, or a
    silently-dropped video looks identical to one that never arrived."""
    import logging

    from app import video
    from app.api import gateways

    _configure(monkeypatch)
    # Video disabled: the message is skipped, and must say so.
    monkeypatch.setattr(video, "is_enabled", lambda: False)
    gateways.logger.disabled = False
    gateways.logger.setLevel(logging.DEBUG)

    with caplog.at_level("INFO", logger=gateways.logger.name):
        client.post(
            "/api/gateways/telegram/webhook",
            content=_video_update(3),
            headers={"X-Telegram-Bot-Api-Secret-Token": "s"},
        )

    assert any(
        "video" in rec.getMessage().lower() for rec in caplog.records
    ), "a skipped video must leave a log line"