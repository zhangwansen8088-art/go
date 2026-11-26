"""Verifying a channel: a real call to the platform, and an honest answer.

"Saved" is not "working". The console's verify button must reach the platform
and report what it actually said, because the failure an operator cares about
(a revoked token, a wrong phone-number id, a page that lost its permission) is
invisible until the next real message fails to deliver.

Every test here stubs the network. What they pin is the reporting contract:

* success says which identity the platform confirmed, because "Telegram bot
  @my_assistant" is far more useful than "OK";
* a platform rejection is reported with its own message, not swallowed;
* a channel with no credentials is a clear refusal, not a timeout;
* verification reads the *effective* credentials — a database row when there is
  one, `.env` otherwise — so testing an un-migrated channel is meaningful.
"""

import uuid

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture(autouse=True)
def _credential_key(monkeypatch):
    from cryptography.fernet import Fernet

    from app.config import settings

    monkeypatch.setattr(
        settings, "credential_key", Fernet.generate_key().decode(), raising=False
    )


@pytest.fixture
def client(alembic_runner):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"verify-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


class _Response:
    def __init__(self, status: int, payload: dict) -> None:
        self.status_code = status
        self._payload = payload

    def json(self) -> dict:
        return self._payload


def test_telegram_verification_reports_the_bot_identity(client, monkeypatch):
    from app.gateways import telegram

    monkeypatch.setattr(
        telegram.httpx,
        "get",
        lambda url, **kw: _Response(
            200, {"ok": True, "result": {"username": "my_assistant", "id": 123}}
        ),
    )
    user_id = _user()
    client.post(
        f"/api/channels?user_id={user_id}",
        json={"user_id": user_id, "platform": "telegram", "bot_token": "t",
              "secret_token": "s", "enabled": True},
    )

    response = client.post(f"/api/channels/telegram/verify?user_id={user_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert "@my_assistant" in body["detail"]


def test_telegram_rejection_is_reported_not_swallowed(client, monkeypatch):
    from app.gateways import telegram

    monkeypatch.setattr(
        telegram.httpx,
        "get",
        lambda url, **kw: _Response(401, {"ok": False, "description": "Unauthorized"}),
    )
    user_id = _user()
    client.post(
        f"/api/channels?user_id={user_id}",
        json={"user_id": user_id, "platform": "telegram", "bot_token": "bad",
              "secret_token": "s", "enabled": True},
    )

    body = client.post(f"/api/channels/telegram/verify?user_id={user_id}").json()

    assert body["ok"] is False
    assert "Unauthorized" in body["detail"]


def test_whatsapp_verification_reports_the_number(client, monkeypatch):
    from app.gateways import meta

    monkeypatch.setattr(
        meta.httpx,
        "get",
        lambda url, **kw: _Response(
            200, {"id": "1234567890", "display_phone_number": "+86 138 0000 0000"}
        ),
    )
    user_id = _user()
    client.post(
        f"/api/channels?user_id={user_id}",
        json={"user_id": user_id, "platform": "whatsapp",
              "phone_number_id": "1234567890", "wa_credential": "at",
              "app_secret": "as", "verify_token": "vt", "enabled": True},
    )

    body = client.post(f"/api/channels/whatsapp/verify?user_id={user_id}").json()

    assert body["ok"] is True
    assert "138 0000 0000" in body["detail"]


def test_messenger_verification_reports_the_page(client, monkeypatch):
    from app.gateways import meta

    monkeypatch.setattr(
        meta.httpx,
        "get",
        lambda url, **kw: _Response(200, {"name": "My Shop Page", "id": "987"}),
    )
    user_id = _user()
    client.post(
        f"/api/channels?user_id={user_id}",
        json={"user_id": user_id, "platform": "facebook",
              "page_credential": "pat", "app_secret": "as",
              "verify_token": "vt", "enabled": True},
    )

    body = client.post(f"/api/channels/facebook/verify?user_id={user_id}").json()

    assert body["ok"] is True
    assert "My Shop Page" in body["detail"]


def test_an_unconfigured_channel_refuses_clearly(client):
    user_id = _user()
    body = client.post(f"/api/channels/telegram/verify?user_id={user_id}").json()
    assert body["ok"] is False
    assert "not configured" in body["detail"].lower()


def test_verification_uses_env_credentials_when_there_is_no_row(client, monkeypatch):
    from app.config import settings
    from app.gateways import telegram

    monkeypatch.setattr(settings, "telegram_bot_token", "env-token", raising=False)
    monkeypatch.setattr(settings, "telegram_secret_token", "env-secret", raising=False)
    seen = []

    def fake_get(url, **kwargs):
        seen.append(url)
        return _Response(200, {"ok": True, "result": {"username": "env_bot"}})

    monkeypatch.setattr(telegram.httpx, "get", fake_get)

    body = client.post(f"/api/channels/telegram/verify?user_id={_user()}").json()

    assert body["ok"] is True
    assert "env-token" in seen[0]


def test_a_network_failure_is_a_clear_answer(client, monkeypatch):
    from app.gateways import telegram

    def boom(url, **kwargs):
        raise telegram.httpx.ConnectError("network down")

    monkeypatch.setattr(telegram.httpx, "get", boom)
    user_id = _user()
    client.post(
        f"/api/channels?user_id={user_id}",
        json={"user_id": user_id, "platform": "telegram", "bot_token": "t",
              "secret_token": "s", "enabled": True},
    )

    body = client.post(f"/api/channels/telegram/verify?user_id={user_id}").json()

    assert body["ok"] is False
    # The answer names the problem without echoing a token.
    assert "unreachable" in body["detail"].lower() or "network" in body["detail"].lower()
    assert "t" != body["detail"]


def test_verification_records_the_time_and_result(client):
    from app.db import SessionLocal
    from app.gateways import telegram
    from app.models.channel_config import ChannelConfig

    monkeypatch_target = telegram.httpx
    original = monkeypatch_target.get
    monkeypatch_target.get = lambda url, **kw: _Response(
        200, {"ok": True, "result": {"username": "b"}}
    )
    try:
        user_id = _user()
        client.post(
            f"/api/channels?user_id={user_id}",
            json={"user_id": user_id, "platform": "telegram", "bot_token": "t",
                  "secret_token": "s", "enabled": True},
        )
        client.post(f"/api/channels/telegram/verify?user_id={user_id}")
    finally:
        monkeypatch_target.get = original

    with SessionLocal() as session:
        row = session.query(ChannelConfig).one()
    assert row.verified_at is not None
    assert row.last_verify_ok is True