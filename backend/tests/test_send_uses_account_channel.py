"""A send goes out through the number the account configured, not `.env`.

Channels in this system are per account: the console stores a number id and
token per user, and receiving already honours them. Sending did not — it read
`.env` directly, so after an operator pointed their account at a different
WhatsApp number, incoming messages arrived on the new number while replies
went out through the old one. Meta answered 131030 ("recipient not in allowed
list"), which reads like a whitelist problem rather than a routing one.

The rule: if the account has a stored channel, sending uses it. If it has
none, `.env` still applies — that is what keeps an unconfigured deployment
working.
"""

import uuid

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture(autouse=True)
def _credential_key(monkeypatch):
    """Stored credentials are encrypted; without a key the store refuses."""
    from cryptography.fernet import Fernet

    from app.config import settings

    monkeypatch.setattr(
        settings, "credential_key", Fernet.generate_key().decode(), raising=False
    )


@pytest.fixture
def http(alembic_runner):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as t:
        yield t


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as s:
        u = User(email=f"acct-{uuid.uuid4().hex}@example.com")
        s.add(u)
        s.commit()
        return u.id


def _store_channel(user_id: int, phone_id: str = "999", token: str = "acct-token"):
    from app import channels
    from app.db import SessionLocal

    with SessionLocal() as s:
        channels.store(
            s,
            user_id,
            "whatsapp",
            {
                "phone_number_id": phone_id,
                "access_token": token,
                "app_secret": "sec",
                "verify_token": "vt",
            },
        )
        row = channels.load(s, user_id, "whatsapp")
        row.enabled = True
        s.commit()


def _env_only(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "whatsapp_phone_number_id", "111ENV", raising=False)
    monkeypatch.setattr(settings, "whatsapp_access_token", "env-token", raising=False)
    monkeypatch.setattr(settings, "whatsapp_verify_token", "env-verify", raising=False)
    monkeypatch.setattr(settings, "whatsapp_app_secret", "env-secret", raising=False)
    monkeypatch.setattr(settings, "whatsapp_user_id", None, raising=False)
    monkeypatch.setattr(settings, "whatsapp_source_id", None, raising=False)


def test_a_configured_accounts_number_is_used_for_sending(http, monkeypatch):
    """The bug: sending used the .env number even though the account had one."""
    user_id = _user()
    _env_only(monkeypatch)
    _store_channel(user_id, phone_id="999ACCOUNT", token="acct-token")

    from app.gateways import meta

    seen = {}

    def fake_send(to, text, account=None):
        seen["acct"] = account
        return {"ok": True}

    monkeypatch.setattr(meta, "send_whatsapp", fake_send)

    http.post(
        "/api/gateways/whatsapp/send",
        json={"to": "15551234567", "text": "hello", "user_id": user_id},
    )

    assert seen["acct"] is not None, "发送必须带账号配置"
    assert seen["acct"].phone_number_id == "999ACCOUNT"
    assert seen["acct"].access_token == "acct-token"


def test_an_account_without_a_channel_falls_back_to_env(http, monkeypatch):
    """A deployment that never configured channels must keep working."""
    user_id = _user()
    _env_only(monkeypatch)

    from app.gateways import meta

    seen = {}

    monkeypatch.setattr(
        meta, "send_whatsapp", lambda to, text, account=None: seen.update(acct=account) or {"ok": True}
    )

    http.post(
        "/api/gateways/whatsapp/send",
        json={"to": "15551234567", "text": "hello", "user_id": user_id},
    )

    assert seen["acct"].phone_number_id == "111ENV"


def test_account_for_reads_what_the_console_stored(monkeypatch):
    """The resolution itself, without going through HTTP."""
    from app import channels
    from app.db import SessionLocal
    from app.gateways import meta

    _env_only(monkeypatch)
    user_id = _user()
    _store_channel(user_id, phone_id="555", token="tok555")

    with SessionLocal() as s:
        acct = meta.account_for(s, user_id, "whatsapp")

    assert acct.phone_number_id == "555"
    assert acct.access_token == "tok555"


def test_messenger_uses_the_stored_page_token(monkeypatch):
    from app.db import SessionLocal
    from app.gateways import meta

    _env_only(monkeypatch)
    user_id = _user()

    from app import channels

    with SessionLocal() as s:
        channels.store(
            s,
            user_id,
            "facebook",
            {"page_access_token": "page-tok", "app_secret": "s", "verify_token": "v"},
        )
        row = channels.load(s, user_id, "facebook")
        row.enabled = True
        s.commit()

    with SessionLocal() as s:
        acct = meta.account_for(s, user_id, "facebook")

    assert acct.page_token == "page-tok"
