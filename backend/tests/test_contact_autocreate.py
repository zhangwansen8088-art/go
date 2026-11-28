"""A stranger's first message creates their contact.

Before this, ``contacts`` stayed empty in production: nothing ever wrote a
row, so every automatic reply short-circuited on "no contact" and no memory
could belong to a person. Ingest now creates the contact on the first message
from a private sender and reuses it afterwards.

The rules pinned here:

* a first message from an unknown sender creates ``Contact`` + one
  ``ContactAccount`` and links ``event.contact_id``;
* the second message reuses that contact and does not create a second row;
* two *different* accounts that happen to share a display name get two
  contacts — the platform handle decides the identity, not the name;
* a group message creates no contact at all (a room is not a person).
"""

import hashlib
import hmac
import json
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _secret() -> str:
    return "app-secret"


def _sign(body: bytes) -> str:
    return "sha256=" + hmac.new(_secret().encode(), body, hashlib.sha256).hexdigest()


def _seed(client, monkeypatch):
    email = f"autocontact-{uuid.uuid4().hex}@example.com"
    user = client.post("/api/users", json={"email": email}).json()
    source = client.post(
        "/api/data-sources",
        json={"user_id": user["id"], "kind": "whatsapp", "label": "WhatsApp"},
    ).json()
    telegram_source = client.post(
        "/api/data-sources",
        json={"user_id": user["id"], "kind": "telegram", "label": "Telegram"},
    ).json()

    from app.api import gateways

    monkeypatch.setattr(
        gateways,
        "_settings",
        lambda: SimpleNamespace(
            whatsapp_app_secret=_secret(),
            whatsapp_verify_token="verify-me",
            whatsapp_user_id=user["id"],
            whatsapp_source_id=source["id"],
            facebook_app_secret=None,
            facebook_verify_token=None,
            facebook_user_id=None,
            facebook_source_id=None,
            telegram_bot_token="bot-token",
            telegram_secret_token="tg-secret",
            telegram_user_id=user["id"],
            telegram_source_id=telegram_source["id"],
            ingest_group_messages=False,
        ),
    )
    return user, source, telegram_source


def _whatsapp_body(sender: str, profile_name: str | None, text: str, message_id: str) -> bytes:
    value: dict[str, object] = {
        "messages": [
            {
                "id": message_id,
                "from": sender,
                "timestamp": "1700000000",
                "type": "text",
                "text": {"body": text},
            }
        ]
    }
    if profile_name is not None:
        value["contacts"] = [{"wa_id": sender, "profile": {"name": profile_name}}]
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"value": value}]}],
    }
    return json.dumps(payload).encode()


def _deliver(client, body: bytes):
    response = client.post(
        "/api/gateways/whatsapp/webhook",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body)},
    )
    assert response.status_code == 200
    return response.json()


def _events(source_id: int):
    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        return list(
            session.execute(
                select(Event)
                .where(Event.source_id == source_id)
                .order_by(Event.id)
            ).scalars()
        )


def test_first_message_creates_a_contact_and_links_the_event(client, monkeypatch):
    user, source, telegram_source = _seed(client, monkeypatch)
    from app.models.contact import Contact, ContactAccount

    _deliver(client, _whatsapp_body("8521", "阿明", "第一次打招呼", "wamid.first"))

    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        events = list(
            session.execute(
                select(Event).where(Event.source_id == source["id"])
            ).scalars()
        )
        assert len(events) == 1
        assert events[0].contact_id is not None

        contact = session.get(Contact, events[0].contact_id)
        assert contact is not None
        assert contact.user_id == user["id"]
        assert contact.display_name == "阿明"
        # A brand-new stranger is not replied to automatically.
        assert contact.auto_reply_level == 0

        accounts = list(
            session.execute(
                select(ContactAccount).where(ContactAccount.contact_id == contact.id)
            ).scalars()
        )
        assert len(accounts) == 1
        assert accounts[0].platform == "whatsapp"
        assert accounts[0].handle == "8521"
        assert accounts[0].user_id == user["id"]

        count = session.execute(
            select(func.count()).select_from(Contact)
        ).scalar_one()
        assert count == 1


def test_the_second_message_reuses_the_same_contact(client, monkeypatch):
    user, source, telegram_source = _seed(client, monkeypatch)
    from app.models.contact import Contact

    _deliver(client, _whatsapp_body("8521", "阿明", "第一条", "wamid.one"))
    _deliver(client, _whatsapp_body("8521", "阿明", "第二条", "wamid.two"))

    events = _events(source["id"])
    assert len(events) == 2
    assert events[0].contact_id is not None
    assert events[0].contact_id == events[1].contact_id

    from app.db import SessionLocal

    with SessionLocal() as session:
        assert session.execute(select(func.count()).select_from(Contact)).scalar_one() == 1


def test_two_senders_with_the_same_name_get_two_contacts(client, monkeypatch):
    user, source, telegram_source = _seed(client, monkeypatch)
    from app.models.contact import Contact

    _deliver(client, _whatsapp_body("8521", "阿明", "我是阿明一", "wamid.a"))
    _deliver(client, _whatsapp_body("9999", "阿明", "我是阿明二", "wamid.b"))

    events = _events(source["id"])
    assert len(events) == 2
    assert events[0].contact_id != events[1].contact_id

    from app.db import SessionLocal

    with SessionLocal() as session:
        names = sorted(
            n for n in session.execute(select(Contact.display_name)).scalars()
        )
        assert len(names) == 2
        # Both are called 阿明; neither row had to be renamed or merged.
        assert all(n.startswith("阿明") for n in names)


def test_a_group_message_creates_no_contact(client, monkeypatch):
    user, source, telegram_source = _seed(client, monkeypatch)
    from app.models.contact import Contact

    body = json.dumps(
        {
            "update_id": 55,
            "message": {
                "message_id": 500,
                "date": 1700000000,
                "from": {"id": 42, "first_name": "小明"},
                "chat": {"id": -1001234, "type": "supergroup", "title": "家庭群"},
                "text": "晚上吃什么",
            },
        }
    ).encode()

    response = client.post(
        "/api/gateways/telegram/webhook",
        content=body,
        headers={"X-Telegram-Bot-Api-Secret-Token": "tg-secret"},
    )
    assert response.status_code == 200
    assert response.json()["imported"] == 1

    events = _events(telegram_source["id"])
    assert len(events) == 1
    assert events[0].chat_id == "-1001234"
    assert events[0].contact_id is None

    from app.db import SessionLocal

    with SessionLocal() as session:
        assert session.execute(
            select(func.count()).select_from(Contact)
        ).scalar_one() == 0
