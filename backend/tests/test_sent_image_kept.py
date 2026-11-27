"""An image sent by hand keeps its picture.

A picture sent from the console was recorded as the literal text "（图片）" —
enough to say a message went out, not enough to show what went out. The
thread therefore drew a bare label where a photo had been sent.

Copying the bytes at send time is deliberate rather than pointing at the
library row: an image can be removed from the library afterwards, and a
message already delivered should keep showing what was actually sent.

The stored reference is per message, under this user's own prefix, so the
read-back goes through the same owner check as any other media.
"""

import uuid
from datetime import datetime, timezone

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


PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"img-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _asset(user_id: int) -> int:
    from app.db import SessionLocal
    from app.models.image_asset import ImageAsset

    with SessionLocal() as session:
        asset = ImageAsset(
            user_id=user_id,
            description="办公室大门",
            media_bucket="media",
            media_key=f"{user_id}/lib/door.png",
            media_type="image/png",
            enabled=True,
        )
        session.add(asset)
        session.commit()
        return asset.id


def _wire(monkeypatch, user_id: int) -> None:
    from app import media_store
    from app.config import settings
    from app.gateways import telegram

    monkeypatch.setattr(settings, "telegram_bot_token", "t", raising=False)
    monkeypatch.setattr(settings, "telegram_secret_token", "s", raising=False)
    monkeypatch.setattr(settings, "telegram_user_id", user_id, raising=False)
    # The library row's bytes, and where the copy lands.
    monkeypatch.setattr(media_store, "fetch_media", lambda b, k: PNG)
    monkeypatch.setattr(
        media_store,
        "put_media",
        lambda uid, ext, data, ctype: media_store.MediaRef(
            bucket="media", key=f"{uid}/{ext}.png", content_type=ctype, size=len(data)
        ),
    )
    monkeypatch.setattr(
        telegram, "send_photo", lambda to, image, caption="": {"ok": True}
    )


def _send_photo(client, user_id: int, asset_id: int, caption: str = ""):
    return client.post(
        "/api/gateways/telegram/send",
        json={
            "to": "15551234567",
            "text": caption,
            "asset_id": asset_id,
            "user_id": user_id,
        },
    )


def _row():
    from app.db import SessionLocal
    from app.models.outbound_message import OutboundMessage

    with SessionLocal() as session:
        return session.query(OutboundMessage).first()


def test_a_sent_picture_keeps_a_reference_to_its_bytes(client, monkeypatch):
    user_id = _user()
    _wire(monkeypatch, user_id)

    response = _send_photo(client, user_id, _asset(user_id))

    assert response.status_code == 200
    row = _row()
    assert row.media_key, "the picture must be recorded, not just a text label"
    assert row.media_type == "image/png"


def test_the_kept_copy_belongs_to_the_sending_user(client, monkeypatch):
    """The stored key is read back through an owner check; a key outside the
    user's own prefix would be refused later and the picture would disappear
    from the very thread that sent it."""
    user_id = _user()
    _wire(monkeypatch, user_id)

    _send_photo(client, user_id, _asset(user_id))

    assert _row().media_key.startswith(str(user_id) + "/")


def test_the_thread_endpoint_reports_the_picture(client, monkeypatch):
    user_id = _user()
    _wire(monkeypatch, user_id)

    _send_photo(client, user_id, _asset(user_id), caption="看这个门")

    rows = client.get(
        "/api/conversations/15551234567/outbound", params={"user_id": user_id}
    ).json()

    assert len(rows) == 1
    assert rows[0]["has_media"] is True
    assert rows[0]["media_type"] == "image/png"
    # The caption stays the message text; the picture is an attachment.
    assert rows[0]["content"] == "看这个门"


def test_a_picture_with_no_caption_still_records_text_worth_reading(client, monkeypatch):
    user_id = _user()
    _wire(monkeypatch, user_id)

    _send_photo(client, user_id, _asset(user_id))

    row = _row()
    assert row.content, "a row with no text at all reads as an empty message"


def test_without_media_storage_the_send_still_happens(client, monkeypatch):
    """Object storage being unreachable must not stop a message from going
    out; it only means the picture cannot be shown afterwards."""
    user_id = _user()
    _wire(monkeypatch, user_id)

    from app import media_store

    monkeypatch.setattr(media_store, "put_media", lambda *a, **k: None)

    response = _send_photo(client, user_id, _asset(user_id), caption="仍然要发")

    assert response.status_code == 200
    row = _row()
    assert row.media_key is None
    assert row.content == "仍然要发"
