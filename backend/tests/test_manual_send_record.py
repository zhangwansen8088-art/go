"""A message sent by hand leaves the same record as one sent automatically.

The console's own send path (``POST /api/gateways/{platform}/send``) called
the platform and returned. It never wrote ``outbound_messages``, so a reply an
operator typed disappeared the moment the page reloaded: the thread reads that
table for our half of the conversation, and nothing was ever in it.

That is the bug this file pins. The automatic path and the draft path already
wrote the row; the hand-send path is the one that has to catch up, and it has
to catch up in the same way — including recording a failed attempt, because a
failure that leaves no trace looks to the operator exactly like a message that
was never sent.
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


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"hs-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _configure_telegram(monkeypatch, user_id: int) -> None:
    from app.config import settings

    monkeypatch.setattr(settings, "telegram_bot_token", "t", raising=False)
    monkeypatch.setattr(settings, "telegram_secret_token", "s", raising=False)
    monkeypatch.setattr(settings, "telegram_user_id", user_id, raising=False)


def _stub_send(monkeypatch, *, raises: Exception | None = None):
    from app.gateways import telegram

    calls = []

    def fake(to, text, *args, **kwargs):
        calls.append((to, text))
        if raises is not None:
            raise raises
        return {"ok": True}

    monkeypatch.setattr(telegram, "send_text", fake)
    return calls


def _rows() -> list:
    from app.db import SessionLocal
    from app.models.outbound_message import OutboundMessage

    with SessionLocal() as session:
        return session.query(OutboundMessage).order_by(OutboundMessage.id).all()


def test_a_hand_sent_message_is_recorded(client, monkeypatch):
    """Without this row the thread has no idea the message exists."""
    user_id = _user()
    _configure_telegram(monkeypatch, user_id)
    calls = _stub_send(monkeypatch)

    response = client.post(
        "/api/gateways/telegram/send",
        json={"to": "15551234567", "text": "我手动发的", "user_id": user_id},
    )

    assert response.status_code == 200
    assert calls == [("15551234567", "我手动发的")]

    rows = _rows()
    assert len(rows) == 1
    row = rows[0]
    assert row.user_id == user_id
    assert row.platform == "telegram"
    # The conversation key must match what the thread queries by, or the row
    # is written and still never shown.
    assert row.to_handle == "15551234567"
    assert row.content == "我手动发的"
    assert row.status == "sent"


def test_the_sent_row_is_visible_to_the_thread_endpoint(client, monkeypatch):
    """The two halves of the fix have to meet: what send writes is what the
    thread reads."""
    user_id = _user()
    _configure_telegram(monkeypatch, user_id)
    _stub_send(monkeypatch)

    client.post(
        "/api/gateways/telegram/send",
        json={"to": "15551234567", "text": "发出去就该看得见", "user_id": user_id},
    )

    rows = client.get(
        "/api/conversations/15551234567/outbound", params={"user_id": user_id}
    ).json()

    assert len(rows) == 1
    assert rows[0]["content"] == "发出去就该看得见"
    assert rows[0]["direction"] == "out"


def test_a_failed_hand_send_is_recorded_as_failed(client, monkeypatch):
    """A send that throws must still leave a row. The platform call raised, so
    nothing went out — but "nothing went out" is exactly what the operator
    needs to see."""
    user_id = _user()
    _configure_telegram(monkeypatch, user_id)
    _stub_send(monkeypatch, raises=RuntimeError("telegram sendMessage returned 401"))

    response = client.post(
        "/api/gateways/telegram/send",
        json={"to": "15551234567", "text": "这条会失败", "user_id": user_id},
    )

    assert response.status_code == 502

    rows = _rows()
    assert len(rows) == 1
    assert rows[0].status == "failed"
    assert "401" in (rows[0].error or "")
    # The body must not be lost just because the send failed.
    assert rows[0].content == "这条会失败"


def test_the_recorded_handle_is_what_was_actually_sent_to(client, monkeypatch):
    """A group is addressed by its own id; recording the sender instead would
    put the row in a conversation that does not exist."""
    user_id = _user()
    _configure_telegram(monkeypatch, user_id)
    _stub_send(monkeypatch)

    client.post(
        "/api/gateways/telegram/send",
        json={"to": "-5005", "text": "发到群里", "user_id": user_id},
    )

    rows = _rows()
    assert rows[0].to_handle == "-5005"


def test_a_send_through_another_gateway_is_recorded_with_its_platform(
    client, monkeypatch
):
    user_id = _user()
    _configure_telegram(monkeypatch, user_id)

    from app.config import settings
    from app.gateways import meta

    monkeypatch.setattr(settings, "whatsapp_access_token", "w", raising=False)
    monkeypatch.setattr(settings, "whatsapp_phone_number_id", "p", raising=False)
    monkeypatch.setattr(settings, "whatsapp_verify_token", "v", raising=False)
    monkeypatch.setattr(settings, "whatsapp_app_secret", "a", raising=False)
    monkeypatch.setattr(settings, "whatsapp_user_id", user_id, raising=False)
    monkeypatch.setattr(
        meta, "send_whatsapp", lambda to, text, account=None: {"ok": True}
    )

    response = client.post(
        "/api/gateways/whatsapp/send",
        json={"to": "5511999999999", "text": "via whatsapp", "user_id": user_id},
    )

    assert response.status_code == 200
    rows = _rows()
    assert len(rows) == 1
    assert rows[0].platform == "whatsapp"
    assert rows[0].to_handle == "5511999999999"
