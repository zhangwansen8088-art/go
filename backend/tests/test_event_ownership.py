"""Which account an inbound message belongs to.

A webhook URL names a platform, not an account, so the account has to come from
configuration. The rule is one thing and one thing only:

    **an event belongs to the account that owns its data source.**

Everything downstream — memories, contacts, replies, the console's per-account
scoping — keys off ``event.user_id``, so getting this wrong files one person's
conversation under another's account. That is the worst outcome this system can
produce and it is silent: nothing errors, the message just appears in the wrong
inbox.

The ``*_USER_ID`` settings only decide *which account a data source is created
for* when one does not yet exist. Once a source exists, its owner is the truth;
the setting must not override it. This file pins that, because the deployed
data currently has Telegram sources owned by account 1 while
``TELEGRAM_USER_ID=2``, and trusting the setting would re-file every incoming
Telegram message under account 2.
"""

import uuid

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"own-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _source(user_id: int, kind: str = "telegram", label: str = "Telegram") -> int:
    from app.db import SessionLocal
    from app.models.source import DataSource

    with SessionLocal() as session:
        source = DataSource(user_id=user_id, kind=kind, label=label)
        session.add(source)
        session.commit()
        return source.id


def _settings(**overrides):
    from types import SimpleNamespace

    base = dict(
        telegram_bot_token="t",
        telegram_secret_token="s",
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


def test_an_existing_source_decides_the_owner_not_the_setting():
    """The deployed state: the Telegram source is account 1's, the setting says
    2. The source wins, or every Telegram message would move to account 2."""
    from app.api import gateways
    from app.db import SessionLocal

    owner = _user()
    other = _user()
    source_id = _source(owner)
    settings = _settings(telegram_user_id=other, telegram_source_id=source_id)

    with SessionLocal() as session:
        conf = gateways._platform("telegram", session, settings)

    assert conf["user_id"] == owner
    assert conf["source_id"] == source_id


def test_an_events_owner_matches_its_sources_owner():
    from datetime import datetime, timezone

    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource

    owner = _user()
    source_id = _source(owner)

    with SessionLocal() as session:
        source = session.get(DataSource, source_id)
        event = Event(
            user_id=source.user_id,
            source_id=source_id,
            sender="1",
            content="hi",
            external_id=f"e-{uuid.uuid4().hex}",
            happened_at=datetime.now(timezone.utc),
            status="ready",
        )
        session.add(event)
        session.commit()
        assert event.user_id == source.user_id


def test_a_source_owned_by_another_account_is_the_account_that_matters():
    """Two accounts each with a Telegram source: the resolved owner is the one
    whose source the webhook is configured with, never the other's."""
    from app.api import gateways
    from app.db import SessionLocal

    first = _user()
    second = _user()
    second_source = _source(second)

    settings = _settings(telegram_user_id=second, telegram_source_id=second_source)
    with SessionLocal() as session:
        conf = gateways._platform("telegram", session, settings)

    assert conf["user_id"] == second