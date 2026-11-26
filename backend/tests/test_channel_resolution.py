"""The three platforms resolve to their own credentials, end to end.

This is the probe that found the real problem during development: a platform
whose webhook only needs its verify token must not be reported as broken just
because the credentials *for sending* are absent. Receive and send are two
different questions, and a channel is "configured" when the one that has to
work does.
"""

import pytest
from types import SimpleNamespace


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


def _settings(**overrides):
    base = dict(
        telegram_bot_token=None,
        telegram_secret_token=None,
        telegram_user_id=None,
        telegram_source_id=None,
        whatsapp_app_secret=None,
        whatsapp_verify_token=None,
        whatsapp_phone_number_id=None,
        whatsapp_access_token=None,
        whatsapp_user_id=None,
        whatsapp_source_id=None,
        facebook_app_secret=None,
        facebook_verify_token=None,
        facebook_page_access_token=None,
        facebook_user_id=None,
        facebook_source_id=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_whatsapp_is_configured_with_only_its_receive_credentials():
    """A WhatsApp webhook works with the app secret and verify token alone;
    sending additionally needs a phone-number id and an access token. A channel
    that can receive must not report itself broken."""
    from app import channels
    from app.db import SessionLocal

    settings = _settings(
        whatsapp_app_secret="app-secret",
        whatsapp_verify_token="verify-me",
        whatsapp_user_id=9,
        whatsapp_source_id=10,
    )

    with SessionLocal() as session:
        channel = channels.effective(session, 9, "whatsapp", settings)

    assert channel.configured is True
    assert channel.source == "env"


def test_whatsapp_without_the_verify_token_is_not_configured():
    from app import channels

    from app.db import SessionLocal

    settings = _settings(whatsapp_app_secret="app-secret", whatsapp_user_id=9)
    with SessionLocal() as session:
        channel = channels.effective(session, 9, "whatsapp", settings)
    assert channel.configured is False


def test_telegram_needs_both_the_bot_token_and_the_webhook_secret():
    from app import channels

    from app.db import SessionLocal

    only_token = _settings(telegram_bot_token="t", telegram_user_id=1)
    both = _settings(
        telegram_bot_token="t", telegram_secret_token="s", telegram_user_id=1
    )
    with SessionLocal() as session:
        assert channels.effective(session, 1, "telegram", only_token).configured is False
        assert channels.effective(session, 1, "telegram", both).configured is True


def test_facebook_needs_its_send_credentials():
    from app import channels

    from app.db import SessionLocal

    partial = _settings(facebook_app_secret="a", facebook_verify_token="v")
    complete = _settings(
        facebook_app_secret="a",
        facebook_verify_token="v",
        facebook_page_access_token="p",
        facebook_user_id=1,
    )
    with SessionLocal() as session:
        assert channels.effective(session, 1, "facebook", partial).configured is False
        assert channels.effective(session, 1, "facebook", complete).configured is True


def test_no_rows_means_no_channel_for_any_platform():
    from app import channels

    from app.db import SessionLocal

    settings = _settings()
    with SessionLocal() as session:
        for platform in ("telegram", "whatsapp", "facebook"):
            channel = channels.effective(session, 1, platform, settings)
            assert channel.configured is False
            assert channel.source == "none"
            assert channel.fields == {}

# --------------------------------------------------------------------------
# which account a webhook belongs to
# --------------------------------------------------------------------------


def _user() -> int:
    import uuid as _uuid

    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"gw-{_uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _configure(monkeypatch, user_id: int, platform: str = "telegram", enabled: bool = True):
    import uuid as _uuid

    from cryptography.fernet import Fernet

    from app import channels
    from app.config import settings
    from app.db import SessionLocal

    if not settings.credential_key:
        monkeypatch.setattr(
            settings, "credential_key", Fernet.generate_key().decode(), raising=False
        )

    with SessionLocal() as session:
        row = channels.store(
            session, user_id, platform,
            {"bot_token": "t", "secret_token": "s"} if platform == "telegram"
            else {"app_secret": "a", "verify_token": "v", "page_access_token": "p"},
        )
        row.enabled = enabled
        session.commit()


def test_one_enabled_account_owns_the_channel(monkeypatch):
    from app import channels
    from app.db import SessionLocal

    owner = _user()
    _configure(monkeypatch, owner)

    with SessionLocal() as session:
        resolved = channels.resolve_webhook_owner(session, "telegram")

    assert resolved.user_id == owner
    assert resolved.error is None


def test_no_account_configured_falls_back_to_env():
    from app import channels
    from app.db import SessionLocal

    settings = _settings(telegram_user_id=42)
    with SessionLocal() as session:
        resolved = channels.resolve_webhook_owner(session, "telegram", settings)

    assert resolved.user_id == 42
    assert resolved.source == "env"


def test_two_enabled_accounts_is_a_refusal_not_a_guess(monkeypatch):
    """Delivering one person's messages into another's account is the worst
    outcome this feature can have; refusing is the safe answer."""
    from app import channels
    from app.db import SessionLocal

    _configure(monkeypatch, _user())
    _configure(monkeypatch, _user())

    with SessionLocal() as session:
        resolved = channels.resolve_webhook_owner(session, "telegram")

    assert resolved.user_id is None
    assert resolved.error is not None
    assert "more than one" in resolved.error.lower()


def test_a_disabled_account_does_not_count(monkeypatch):
    from app import channels
    from app.db import SessionLocal

    enabled_owner = _user()
    _configure(monkeypatch, enabled_owner)
    _configure(monkeypatch, _user(), enabled=False)

    with SessionLocal() as session:
        resolved = channels.resolve_webhook_owner(session, "telegram")

    assert resolved.user_id == enabled_owner
