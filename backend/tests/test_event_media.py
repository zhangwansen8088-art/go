"""Images and voice notes must be viewable, not just their extracted text.

A message that was a photo arrived, was stored, was OCR'd — and then the console
showed only the extracted text, or a placeholder when there was none. The
original was in object storage and unreachable: ``fetch_media`` existed but
nothing called it.

Two things this endpoint has to get right:

* **It is the same access rule as every other event route.** Someone else's
  event is a 404, indistinguishable from a missing one; a signed-out caller is
  a 401.
* **It streams the stored bytes with their real content type**, because a
  browser will refuse to render an image served as ``application/octet-stream``.
"""

import uuid

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture
def client(alembic_runner):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _event_with_media(media_type: str = "image/jpeg", blob: bytes = b"image-bytes") -> tuple[int, int]:
    from datetime import datetime, timezone

    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"media-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind="telegram", label="媒体测试")
        session.add(source)
        session.flush()
        event = Event(
            user_id=user.id,
            source_id=source.id,
            sender="123",
            content="[图片] 收件码 1234",
            external_id=f"e-{uuid.uuid4().hex}",
            happened_at=datetime.now(timezone.utc),
            status="ready",
            media_bucket="bucket",
            media_key=f"u{user.id}/202611/sample.jpg",
            media_type=media_type,
            media_size=len(blob),
        )
        session.add(event)
        session.commit()
        return user.id, event.id


def _stub_fetch(monkeypatch, blob: bytes):
    from app import media_store

    monkeypatch.setattr(media_store, "fetch_media", lambda bucket, key: blob)


def test_the_original_bytes_come_back_with_their_content_type(client, monkeypatch):
    user_id, event_id = _event_with_media()
    _stub_fetch(monkeypatch, b"\xff\xd8jpeg-bytes")

    response = client.get(f"/api/events/{event_id}/media?user_id={user_id}")

    assert response.status_code == 200
    assert response.content == b"\xff\xd8jpeg-bytes"
    assert response.headers["content-type"] == "image/jpeg"


def test_a_voice_note_keeps_its_audio_type(client, monkeypatch):
    _user_id, event_id = _event_with_media(media_type="audio/ogg")
    _stub_fetch(monkeypatch, b"OggS-audio")

    response = client.get(f"/api/events/{event_id}/media?user_id={_user_id}")

    assert response.headers["content-type"] == "audio/ogg"


def test_someone_elses_media_is_404(client, monkeypatch):
    _owner, event_id = _event_with_media()
    _stub_fetch(monkeypatch, b"secret-image")

    response = client.get(f"/api/events/{event_id}/media?user_id={_owner + 1000}")

    assert response.status_code == 404


def test_an_event_without_media_is_404(client):
    from datetime import datetime, timezone

    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"nomedia-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind="telegram", label="无媒体")
        session.add(source)
        session.flush()
        event = Event(
            user_id=user.id, source_id=source.id, sender="1", content="纯文本",
            external_id=f"e-{uuid.uuid4().hex}",
            happened_at=datetime.now(timezone.utc), status="ready",
        )
        session.add(event)
        session.commit()
        user_id, event_id = user.id, event.id

    response = client.get(f"/api/events/{event_id}/media?user_id={user_id}")
    assert response.status_code == 404


def test_a_storage_failure_is_404_not_a_crash(client, monkeypatch):
    user_id, event_id = _event_with_media()
    _stub_fetch(monkeypatch, None)

    response = client.get(f"/api/events/{event_id}/media?user_id={user_id}")
    assert response.status_code == 404


def test_the_detail_endpoint_says_media_is_available(client):
    """The console needs to know whether to render an <img> at all."""
    user_id, event_id = _event_with_media()

    body = client.get(f"/api/events/{event_id}?user_id={user_id}").json()

    assert body["has_media"] is True
    assert body["media_type"] == "image/jpeg"


def test_a_text_only_event_reports_no_media(client):
    from datetime import datetime, timezone

    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"plain-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind="telegram", label="纯文本")
        session.add(source)
        session.flush()
        event = Event(
            user_id=user.id, source_id=source.id, sender="1", content="你好",
            external_id=f"e-{uuid.uuid4().hex}",
            happened_at=datetime.now(timezone.utc), status="ready",
        )
        session.add(event)
        session.commit()
        user_id, event_id = user.id, event.id

    body = client.get(f"/api/events/{event_id}?user_id={user_id}").json()
    assert body["has_media"] is False
    assert body["media_type"] is None