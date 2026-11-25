"""Contacts: who you are talking to, and which memories belong to them.

Until now a conversation was a bare sender string: no name, no relation, no
way to say "this is the same person on Telegram and WhatsApp". Memories were
one flat list per account, so a fact learned about a client could shape a reply
to your mother.
"""

import uuid
from datetime import datetime, timezone

import pytest


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _user(email: str | None = None) -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=email or f"contact-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _event(user_id: int, sender: str, content: str = "你好") -> int:
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource

    with SessionLocal() as session:
        source = DataSource(user_id=user_id, kind="whatsapp", label="联系人测试")
        session.add(source)
        session.flush()
        event = Event(
            user_id=user_id,
            source_id=source.id,
            sender=sender,
            content=content,
            external_id=f"ext-{uuid.uuid4().hex}",
            happened_at=datetime.now(timezone.utc),
        )
        session.add(event)
        session.commit()
        return event.id


def test_creating_a_contact_records_platform_accounts(client):
    user_id = _user()

    response = client.post(
        f"/api/contacts?user_id={user_id}",
        json={
            "user_id": user_id,
            "display_name": "小王",
            "relation": "friend",
            "accounts": [
                {"platform": "whatsapp", "handle": "15551234567"},
                {"platform": "telegram", "handle": "123456789"},
            ],
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert body["display_name"] == "小王"
    assert body["relation"] == "friend"
    assert {a["platform"] for a in body["accounts"]} == {"whatsapp", "telegram"}


def test_one_person_on_two_platforms_is_one_contact(client):
    user_id = _user()

    first = client.post(
        f"/api/contacts?user_id={user_id}",
        json={
            "user_id": user_id,
            "display_name": "小王",
            "accounts": [{"platform": "whatsapp", "handle": "15551234567"}],
        },
    ).json()
    # Adding the second account to the same contact, not creating a duplicate.
    response = client.post(
        f"/api/contacts/{first['id']}/accounts?user_id={user_id}",
        json={
            "user_id": user_id,
            "platform": "telegram",
            "handle": "123456789",
        },
    )
    assert response.status_code == 200

    listed = client.get(f"/api/contacts?user_id={user_id}").json()
    assert len(listed) == 1
    assert len(listed[0]["accounts"]) == 2


def test_the_same_platform_handle_cannot_belong_to_two_contacts(client):
    user_id = _user()
    email_a = f"a-{uuid.uuid4().hex}@example.com"
    _user(email_a)

    client.post(
        f"/api/contacts?user_id={user_id}",
        json={
            "user_id": user_id,
            "display_name": "小王",
            "accounts": [{"platform": "whatsapp", "handle": "15551234567"}],
        },
    )
    response = client.post(
        f"/api/contacts?user_id={user_id}",
        json={
            "user_id": user_id,
            "display_name": "另一个人",
            "accounts": [{"platform": "whatsapp", "handle": "15551234567"}],
        },
    )
    assert response.status_code == 409


def test_an_incoming_message_is_attached_to_the_matching_contact(client):
    user_id = _user()
    contact = client.post(
        f"/api/contacts?user_id={user_id}",
        json={
            "user_id": user_id,
            "display_name": "小王",
            "accounts": [{"platform": "whatsapp", "handle": "15551234567"}],
        },
    ).json()
    event_id = _event(user_id, "15551234567")

    from app.contacts import contact_for_event

    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        resolved = contact_for_event(session, session.get(Event, event_id))
    assert resolved == contact["id"]


def test_memories_are_scoped_to_a_contact(client):
    user_id = _user()
    contact = client.post(
        f"/api/contacts?user_id={user_id}",
        json={
            "user_id": user_id,
            "display_name": "小王",
            "accounts": [{"platform": "whatsapp", "handle": "15551234567"}],
        },
    ).json()

    from app.db import SessionLocal
    from app.models.memory import Memory

    with SessionLocal() as session:
        session.add(
            Memory(
                user_id=user_id,
                contact_id=contact["id"],
                content="小王欠我 500",
                source_event_ids=[],
                approved_at=datetime.now(timezone.utc),
            )
        )
        session.add(
            Memory(
                user_id=user_id,
                content="我住在杭州",
                source_event_ids=[],
                approved_at=datetime.now(timezone.utc),
            )
        )
        session.commit()

    scoped = client.get(
        f"/api/memories?user_id={user_id}&contact_id={contact['id']}"
    ).json()
    assert [m["content"] for m in scoped] == ["小王欠我 500"]

    everything = client.get(f"/api/memories?user_id={user_id}").json()
    assert len(everything) == 2


def test_a_contact_is_private_to_its_account(client):
    owner = _user()
    other = _user()
    contact = client.post(
        f"/api/contacts?user_id={owner}",
        json={"user_id": owner, "display_name": "小王"},
    ).json()

    assert client.get(f"/api/contacts?user_id={other}").json() == []

    response = client.patch(
        f"/api/contacts/{contact['id']}?user_id={other}",
        json={"user_id": other, "display_name": "改名"},
    )
    assert response.status_code == 404

def test_reply_generation_only_sees_this_contacts_memories(client):
    """A fact about a client must not shape a reply to family, and global facts
    apply everywhere."""
    from datetime import datetime, timezone

    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.memory import Memory
    from app.models.source import DataSource
    from app.super_agent.workflows import generate_reply

    user_id = _user()
    wang = client.post(
        f"/api/contacts?user_id={user_id}",
        json={"user_id": user_id, "display_name": "客户王"},
    ).json()
    mom = client.post(
        f"/api/contacts?user_id={user_id}",
        json={"user_id": user_id, "display_name": "妈妈"},
    ).json()

    with SessionLocal() as session:
        now = datetime.now(timezone.utc)
        session.add_all(
            [
                Memory(
                    user_id=user_id,
                    contact_id=wang["id"],
                    content="客户王要求报价必须含税",
                    source_event_ids=[],
                    approved_at=now,
                ),
                Memory(
                    user_id=user_id,
                    content="我住在杭州",
                    source_event_ids=[],
                    approved_at=now,
                ),
            ]
        )
        source = DataSource(user_id=user_id, kind="whatsapp", label="钩子")
        session.add(source)
        session.flush()
        event = Event(
            user_id=user_id,
            source_id=source.id,
            sender="mom-handle",
            content="周末回家吃饭吗",
            external_id="reply-scope",
            happened_at=now,
            contact_id=mom["id"],
        )
        session.add(event)
        session.commit()

        text, used = generate_reply.build_memory_section(
            session, user_id, query="周末回家吃饭", contact_id=mom["id"]
        )
    assert "我住在杭州" in text
    assert "客户王要求报价必须含税" not in text
    assert len(used) == 1
