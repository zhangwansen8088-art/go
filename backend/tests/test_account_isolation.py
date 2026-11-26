"""One account must never see another's data, on any route.

Every list endpoint takes ``user_id`` as a query parameter and every item route
takes it too. The rule is uniform: an id that belongs to somebody else is a
``404``, indistinguishable from an id that does not exist. Returning ``403``
would confirm the row exists, which lets a caller enumerate what other accounts
have.

The read endpoints are tested together because they share the shape, and the
failure they guard against is the same one: a missing ``user_id`` filter on a
single route leaks a whole account's conversations.
"""

import uuid

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture
def client(alembic_runner):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _two_accounts():
    from datetime import datetime, timezone

    from app.db import SessionLocal
    from app.models.contact import Contact
    from app.models.event import Event
    from app.models.memory import Memory
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        users = []
        for _ in range(2):
            user = User(email=f"iso-{uuid.uuid4().hex}@example.com")
            session.add(user)
            users.append(user)
        session.flush()

        for user in users:
            source = DataSource(user_id=user.id, kind="telegram", label="S")
            session.add(source)
            session.flush()
            session.add(
                Event(
                    user_id=user.id,
                    source_id=source.id,
                    sender=f"1555000{user.id}",
                    content=f"消息属于 {user.email}",
                    external_id=f"e-{uuid.uuid4().hex}",
                    happened_at=datetime.now(timezone.utc),
                    status="ready",
                )
            )
            session.add(
                Contact(user_id=user.id, display_name=f"联系{user.id}")
            )
            session.add(
                Memory(
                    user_id=user.id,
                    content=f"记忆属于 {user.email}",
                    source_event_ids=[],
                    approved_at=datetime.now(timezone.utc),
                )
            )
        session.commit()
        return [u.id for u in users], [u.email for u in users]


def _ids_for(user_id: int) -> dict[str, int]:
    from app.db import SessionLocal
    from app.models.contact import Contact
    from app.models.event import Event
    from app.models.memory import Memory

    with SessionLocal() as session:
        return {
            "event": session.query(Event).filter(Event.user_id == user_id).one().id,
            "contact": session.query(Contact).filter(Contact.user_id == user_id).one().id,
            "memory": session.query(Memory).filter(Memory.user_id == user_id).one().id,
        }


def test_the_event_list_shows_only_my_messages(client):
    ids, emails = _two_accounts()

    body = client.get(f"/api/events?user_id={ids[0]}").json()

    contents = " ".join(row["content"] for row in body)
    assert emails[1] not in contents
    assert emails[0] in contents


def test_another_accounts_event_is_404(client):
    ids, _ = _two_accounts()
    theirs = _ids_for(ids[1])["event"]

    response = client.get(f"/api/events/{theirs}?user_id={ids[0]}")
    assert response.status_code == 404


def test_another_accounts_memory_is_invisible(client):
    ids, emails = _two_accounts()

    body = client.get(f"/api/memories?user_id={ids[0]}").json()
    text = " ".join(row["content"] for row in body)
    assert emails[1] not in text


def test_another_accounts_contact_is_404(client):
    ids, _ = _two_accounts()
    theirs = _ids_for(ids[1])["contact"]

    response = client.get(f"/api/contacts/{theirs}?user_id={ids[0]}")
    assert response.status_code == 404


def test_the_contact_list_shows_only_mine(client):
    ids, _ = _two_accounts()

    body = client.get(f"/api/contacts?user_id={ids[0]}").json()
    names = [row["display_name"] for row in body]
    assert names == [f"联系{ids[0]}"]


def test_deleting_another_accounts_event_is_404(client):
    ids, _ = _two_accounts()
    theirs = _ids_for(ids[1])["event"]

    response = client.delete(f"/api/events/{theirs}?user_id={ids[0]}")
    assert response.status_code == 404

    # And it is still there for its owner.
    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        event = session.get(Event, theirs)
    assert event is not None and event.deleted_at is None


def test_the_conversation_list_shows_only_mine(client):
    ids, emails = _two_accounts()

    body = client.get(f"/api/conversations?user_id={ids[0]}").json()
    previews = " ".join(row.get("last_preview") or "" for row in body)
    assert emails[1] not in previews


def test_another_accounts_channel_config_is_not_visible(client):
    ids, _ = _two_accounts()

    rows = client.get(f"/api/channels?user_id={ids[0]}").json()
    # The list always names the platforms, but every row is about *my* account;
    # nothing in the payload may carry the other account's id.
    text = str(rows)
    assert f"'user_id': {ids[1]}" not in text


def test_another_accounts_model_config_is_not_visible(client):
    ids, _ = _two_accounts()

    body = client.get(f"/api/models?user_id={ids[0]}").json()
    assert body["configs"] == []