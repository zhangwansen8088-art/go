"""Media originals go to object storage; the DB keeps only a reference."""

import pytest

from app import media_store


@pytest.fixture(autouse=True)
def _database_url_env(alembic_runner):
    """app.config builds settings at import; the schema must exist first."""
    alembic_runner.upgrade("head")
    yield


class _FakeClient:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def put_object(self, *, Bucket, Key, Body, ContentType):
        self.objects[(Bucket, Key)] = Body

    def head_object(self, *, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise RuntimeError("missing")

    def get_object(self, *, Bucket, Key):
        # boto3 returns a dict whose "Body" is the stream, not a Response
        # object with .read() on it.
        class Body:
            def __init__(self, data: bytes) -> None:
                self.data = data

            def read(self) -> bytes:
                return self.data

            def close(self) -> None:
                pass

        return {"Body": Body(self.objects[(Bucket, Key)])}

    def presigned_url(self, *, Bucket, Key, ExpiresIn):  # pragma: no cover
        return ""


@pytest.fixture
def fake(monkeypatch):
    from app.config import settings

    client = _FakeClient()
    monkeypatch.setattr(settings, "media_bucket", "media", raising=False)
    monkeypatch.setattr(settings, "media_endpoint", "http://minio:9000", raising=False)
    monkeypatch.setattr(settings, "media_access_key", "k", raising=False)
    monkeypatch.setattr(settings, "media_secret_key", "s", raising=False)
    monkeypatch.setattr(media_store, "_client", lambda: client)
    return client


def test_disabled_without_configuration(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "media_bucket", None, raising=False)
    assert media_store.is_enabled() is False
    assert media_store.put_media(1, "img-1", b"x", "image/jpeg") is None


def test_put_returns_a_stable_reference(fake):
    ref = media_store.put_media(7, "ext-9", b"jpeg-bytes", "image/jpeg")

    assert ref is not None
    assert ref.key.startswith("u7/")
    assert ref.key.endswith(".jpg")
    assert ref.size == len(b"jpeg-bytes")
    assert ("media", ref.key) in fake.objects


def test_the_same_message_lands_on_the_same_key(fake):
    first = media_store.put_media(7, "ext-9", b"a", "image/jpeg")
    second = media_store.put_media(7, "ext-9", b"a", "image/jpeg")
    assert first.key == second.key


def test_two_accounts_never_share_a_prefix(fake):
    a = media_store.put_media(1, "same-id", b"a", "audio/ogg")
    b = media_store.put_media(2, "same-id", b"a", "audio/ogg")
    assert a.key != b.key


def test_extension_follows_the_content_type(fake):
    png = media_store.put_media(1, "p", b"x", "image/png")
    ogg = media_store.put_media(1, "o", b"x", "audio/ogg")
    unknown = media_store.put_media(1, "u", b"x", "application/octet-stream")
    assert png.key.endswith(".png")
    assert ogg.key.endswith(".ogg")
    assert unknown.key.endswith(".bin")


def test_gateway_ingest_keeps_the_original_reference(fake, monkeypatch):
    """A media message stores the object and records the reference on the row."""
    from datetime import datetime, timezone

    from sqlalchemy import select

    from app.api import gateways
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email="media-ingest@example.com")
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind="whatsapp", label="媒体")
        session.add(source)
        session.commit()
        user_id = user.id
        source_id = source.id

    # Store directly through the same helper the ingest path uses.
    ref = media_store.put_media(user_id, "wa-msg-1", b"jpeg", "image/jpeg")
    assert ref is not None

    with SessionLocal() as session:
        event = Event(
            user_id=user_id,
            source_id=source_id,
            sender="1555",
            content="[图片] 文字内容",
            external_id="wa-msg-1",
            happened_at=datetime.now(timezone.utc),
            media_bucket=ref.bucket,
            media_key=ref.key,
            media_type=ref.content_type,
            media_size=ref.size,
        )
        session.add(event)
        session.commit()

        row = session.execute(select(Event).where(Event.external_id == "wa-msg-1")).scalar_one()
        assert row.media_key == ref.key
        assert row.media_size == 4


def test_webhook_media_message_stores_the_original(fake, monkeypatch):
    """End to end: a WhatsApp image delivery leaves a media reference."""
    import hashlib
    import hmac
    import json

    from fastapi.testclient import TestClient
    from sqlalchemy import select

    from app.api import gateways
    from app.db import SessionLocal
    from app.main import create_app
    from app.models.event import Event
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email="media-hook@example.com")
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind="whatsapp", label="媒体钩子")
        session.add(source)
        session.commit()
        user_id, source_id = user.id, source.id

    secret = "app-secret"
    from types import SimpleNamespace

    monkeypatch.setattr(
        gateways,
        "_settings",
        lambda: SimpleNamespace(
            whatsapp_app_secret=secret,
            whatsapp_verify_token="v",
            whatsapp_user_id=user_id,
            whatsapp_source_id=source_id,
            facebook_app_secret=None,
            facebook_verify_token=None,
            facebook_user_id=None,
            facebook_source_id=None,
            telegram_bot_token=None,
            telegram_secret_token=None,
            telegram_user_id=None,
            telegram_source_id=None,
        ),
    )
    monkeypatch.setattr(gateways, "_download_media", lambda p, m: b"jpeg-bytes")
    from app import ocr

    monkeypatch.setattr(ocr, "is_enabled", lambda: True)
    monkeypatch.setattr(ocr, "recognize", lambda data: "图里写着 123")
    from app.config import settings

    monkeypatch.setattr(settings, "ocr_base_url", "http://ocr:8790", raising=False)

    body = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messaging_product": "whatsapp",
                                "metadata": {"phone_number_id": "1"},
                                "messages": [
                                    {
                                        "from": "15551230000",
                                        "id": "wamid.IMG1",
                                        "timestamp": "1700000000",
                                        "type": "image",
                                        "image": {"id": "media-1", "mime_type": "image/jpeg"},
                                    }
                                ],
                            }
                        }
                    ]
                }
            ],
        }
    ).encode()
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    with TestClient(create_app()) as client:
        response = client.post(
            "/api/gateways/whatsapp/webhook",
            content=body,
            headers={"X-Hub-Signature-256": sig},
        )
    assert response.json()["imported"] == 1

    with SessionLocal() as session:
        row = session.execute(
            select(Event).where(Event.media_key.is_not(None))
        ).scalar_one()
        assert row.content.startswith("[图片]")
        assert row.media_key and row.media_key.endswith(".jpg")
        assert row.media_size == len(b"jpeg-bytes")
        assert row.media_bucket == "media"


def test_bucket_is_created_when_missing(fake, monkeypatch):
    created = []

    class _Client(_FakeClient):
        def list_buckets(self):
            return {"Buckets": []}

        def create_bucket(self, *, Bucket):
            created.append(Bucket)

    monkeypatch.setattr(media_store, "_client", lambda: _Client())
    assert media_store.ensure_bucket() is True
    assert created == ["media"]


def test_fetch_round_trips_the_bytes(fake):
    ref = media_store.put_media(1, "rt", b"hello", "image/jpeg")
    assert media_store.fetch_media(ref.bucket, ref.key) == b"hello"


def test_fetch_returns_none_for_a_missing_key(fake):
    assert media_store.fetch_media("media", "nope") is None
