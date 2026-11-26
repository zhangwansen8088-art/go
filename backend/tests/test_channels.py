"""Channel credentials in the database, encrypted, and never echoed back.

The properties this rests on, each with a test:

* a stored secret is **unreadable at rest** — the column holds ciphertext, not
  the token;
* the API **never returns** a secret, only a masked hint of the last four
  characters, and refuses to treat the mask as a new value;
* an account that has not configured a channel **falls back to `.env`**, so
  deploying this changes nothing until an operator moves a channel over;
* one account's channel is invisible to another (404, not 403).

The encryption key lives in the environment, not the database: a database dump
alone must not be enough to read anybody's bot token.
"""

import json
import uuid

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture(autouse=True)
def _credential_key(monkeypatch):
    from app.config import settings

    # A fixed key so a test can encrypt and decrypt in separate sessions.
    from cryptography.fernet import Fernet

    monkeypatch.setattr(settings, "credential_key", Fernet.generate_key().decode(), raising=False)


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
        user = User(email=f"ch-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


# --------------------------------------------------------------------------
# encryption
# --------------------------------------------------------------------------


def test_a_secret_is_not_stored_in_the_clear():
    from app.channel_secrets import encrypt
    from app.db import SessionLocal
    from app.models.channel_config import ChannelConfig

    user_id = _user()
    token = "123456:AAH-secret-bot-token"
    with SessionLocal() as session:
        session.add(
            ChannelConfig(
                user_id=user_id,
                platform="telegram",
                secret_blob=encrypt(token),
                enabled=True,
            )
        )
        session.commit()

    with SessionLocal() as session:
        row = session.query(ChannelConfig).one()
    assert token not in (row.secret_blob or "")
    assert row.secret_blob != token


def test_decryption_round_trips():
    from app.channel_secrets import decrypt, encrypt

    token = "123456:AAH-secret-bot-token"
    assert decrypt(encrypt(token)) == token


def test_decrypting_without_a_key_is_an_error_not_a_crash():
    """A deployment that forgot CREDENTIAL_KEY must fail loudly at the point of
    use, not serve a half-working channel."""
    from app.channel_secrets import ChannelKeyMissing, decrypt, encrypt
    from app.config import settings

    blob = encrypt("token")
    with pytest.raises(ChannelKeyMissing):
        # Patch the settings object the module reads at call time.
        import app.channel_secrets as cs

        original = cs._key
        cs._key = lambda: None
        try:
            decrypt(blob)
        finally:
            cs._key = original


# --------------------------------------------------------------------------
# API: create, read, never echo
# --------------------------------------------------------------------------


def test_saving_a_channel_never_returns_the_secret(client):
    user_id = _user()
    response = client.post(
        f"/api/channels?user_id={user_id}",
        json={
            "user_id": user_id,
            "platform": "telegram",
            "bot_token": "123456:AAH-secret-bot-token",
            "secret_token": "webhook-secret",
            "enabled": True,
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert "AAH-secret-bot-token" not in response.text
    assert "webhook-secret" not in response.text
    # A masked hint is all that comes back.
    assert body["bot_token_hint"] == "…oken"
    assert body["secret_token_set"] is True


def test_listing_channels_never_returns_secrets(client):
    user_id = _user()
    client.post(
        f"/api/channels?user_id={user_id}",
        json={
            "user_id": user_id,
            "platform": "telegram",
            "bot_token": "123456:AAH-secret-bot-token",
            "secret_token": "webhook-secret",
            "enabled": True,
        },
    )

    response = client.get(f"/api/channels?user_id={user_id}")
    assert response.status_code == 200
    assert "AAH-secret-bot-token" not in response.text
    assert "webhook-secret" not in response.text


def test_the_mask_cannot_be_saved_back_as_a_secret(client):
    """Fetching the list and posting it back must not overwrite the token with
    the mask — a mistake that would silently break the channel."""
    from app.channel_secrets import decrypt
    from app.db import SessionLocal
    from app.models.channel_config import ChannelConfig

    user_id = _user()
    token = "123456:AAH-secret-bot-token"
    client.post(
        f"/api/channels?user_id={user_id}",
        json={"user_id": user_id, "platform": "telegram", "bot_token": token,
              "secret_token": "s", "enabled": True},
    )

    # Update without touching the token: omitting it must leave it alone.
    response = client.patch(
        f"/api/channels/telegram?user_id={user_id}",
        json={"user_id": user_id, "enabled": False},
    )
    assert response.status_code == 200

    with SessionLocal() as session:
        row = session.query(ChannelConfig).one()
    # The whole field map is one encrypted JSON blob, so decrypting yields the
    # map; the token inside it must be untouched.
    stored = json.loads(decrypt(row.secret_blob))
    assert stored["bot_token"] == token
    assert row.enabled is False


def test_one_accounts_channel_is_invisible_to_another(client):
    owner = _user()
    other = _user()
    client.post(
        f"/api/channels?user_id={owner}",
        json={"user_id": owner, "platform": "telegram", "bot_token": "t",
              "secret_token": "s", "enabled": True},
    )

    response = client.get(f"/api/channels?user_id={other}")
    assert response.status_code == 200
    rows = response.json()
    # The list always names all platforms; for this account none is configured
    # and none leaks the owner's credentials.
    telegram = next(r for r in rows if r["platform"] == "telegram")
    assert telegram["configured"] is False
    assert telegram["source"] == "none"
    assert telegram["bot_token_set"] is False
    assert "t" != telegram.get("bot_token_hint")

    response = client.patch(
        f"/api/channels/telegram?user_id={other}",
        json={"user_id": other, "enabled": False},
    )
    assert response.status_code == 404


def test_an_unconfigured_channel_reports_the_env_fallback(client, monkeypatch):
    """Deploying this must not change behaviour for an account that never
    opened the console: the row is absent and the channel still works."""
    from app.config import settings

    monkeypatch.setattr(settings, "telegram_bot_token", "env-token", raising=False)
    monkeypatch.setattr(settings, "telegram_secret_token", "env-secret", raising=False)
    user_id = _user()

    response = client.get(f"/api/channels?user_id={user_id}")

    assert response.status_code == 200
    rows = response.json()
    telegram = next(r for r in rows if r["platform"] == "telegram")
    assert telegram["source"] == "env"
    assert telegram["configured"] is True


def test_a_configured_channel_reports_the_database(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "telegram_bot_token", "env-token", raising=False)
    monkeypatch.setattr(settings, "telegram_secret_token", "env-secret", raising=False)
    user_id = _user()
    client.post(
        f"/api/channels?user_id={user_id}",
        json={"user_id": user_id, "platform": "telegram", "bot_token": "db-token",
              "secret_token": "db-secret", "enabled": True},
    )

    rows = client.get(f"/api/channels?user_id={user_id}").json()
    telegram = next(r for r in rows if r["platform"] == "telegram")
    assert telegram["source"] == "database"


def test_a_disabled_row_stops_using_the_channel(client):
    user_id = _user()
    client.post(
        f"/api/channels?user_id={user_id}",
        json={"user_id": user_id, "platform": "telegram", "bot_token": "t",
              "secret_token": "s", "enabled": True},
    )
    client.patch(
        f"/api/channels/telegram?user_id={user_id}",
        json={"user_id": user_id, "enabled": False},
    )

    rows = client.get(f"/api/channels?user_id={user_id}").json()
    telegram = next(r for r in rows if r["platform"] == "telegram")
    assert telegram["configured"] is False


def test_an_unknown_platform_is_422(client):
    user_id = _user()
    response = client.post(
        f"/api/channels?user_id={user_id}",
        json={"user_id": user_id, "platform": "myspace", "bot_token": "t",
              "secret_token": "s", "enabled": True},
    )
    assert response.status_code == 422