"""The gateway and the channel table agree on what "configured" means.

The regression this exists for: an un-migrated deployment keeps its tokens in
``.env``, and the gateway must resolve them through the channel layer exactly
as it used to. A first implementation required the WhatsApp *send* credentials
to consider the channel configured, which turned a working receive-only
gateway into a 404.

The test below is written against the real settings object rather than a
hand-made namespace, so a field this module needs but forgot to declare shows
up here rather than in production.
"""

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


def test_env_only_channels_still_resolve_through_the_channel_layer(monkeypatch):
    from app import channels
    from app.config import settings
    from app.db import SessionLocal

    monkeypatch.setattr(settings, "whatsapp_app_secret", "app-secret", raising=False)
    monkeypatch.setattr(settings, "whatsapp_verify_token", "verify-me", raising=False)
    monkeypatch.setattr(settings, "whatsapp_user_id", 9, raising=False)
    monkeypatch.setattr(settings, "whatsapp_source_id", 10, raising=False)
    monkeypatch.setattr(settings, "whatsapp_phone_number_id", None, raising=False)
    monkeypatch.setattr(settings, "whatsapp_access_token", None, raising=False)

    with SessionLocal() as session:
        owner = channels.resolve_webhook_owner(session, "whatsapp")
        channel = channels.effective_for_webhook(session, "whatsapp")

    assert owner.user_id == 9
    assert channel.source == "env"
    # Receive works with the app secret and verify token alone.
    assert channel.configured is True
    assert channel.fields["app_secret"] == "app-secret"
    assert channel.fields["verify_token"] == "verify-me"


def test_the_gateway_accepts_a_configured_env_channel(monkeypatch):
    """``_platform`` is what every webhook handler calls first."""
    from app.api import gateways
    from app.config import settings

    monkeypatch.setattr(settings, "telegram_bot_token", "bot-token", raising=False)
    monkeypatch.setattr(settings, "telegram_secret_token", "tg-secret", raising=False)
    monkeypatch.setattr(settings, "telegram_user_id", 7, raising=False)
    monkeypatch.setattr(settings, "telegram_source_id", 8, raising=False)

    from app.db import SessionLocal

    with SessionLocal() as session:
        conf = gateways._platform("telegram", session)

    assert conf["kind"] == "telegram"
    assert conf["verify_token"] == "tg-secret"
    assert conf["user_id"] == 7
    assert conf["source_id"] == 8


def test_the_gateway_refuses_a_platform_with_no_credentials(monkeypatch):
    from fastapi import HTTPException

    from app.api import gateways
    from app.config import settings
    from app.db import SessionLocal

    for name in (
        "telegram_bot_token", "telegram_secret_token", "telegram_user_id",
        "telegram_source_id",
    ):
        monkeypatch.setattr(settings, name, None, raising=False)

    with SessionLocal() as session:
        with pytest.raises(HTTPException) as caught:
            gateways._platform("telegram", session)

    assert caught.value.status_code == 404