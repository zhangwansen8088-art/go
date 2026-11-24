"""Export: everything one account owns, in one JSON document."""

import uuid

import pytest


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _make_user_with_data() -> tuple[int, int]:
    """A user with one source and one event; returns (user_id, event_id)."""
    from datetime import datetime, timezone

    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"export-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind="import", label="导出测试")
        session.add(source)
        session.flush()
        event = Event(
            user_id=user.id,
            source_id=source.id,
            sender="甲",
            content="今天去爬山了",
            external_id=f"ext-{uuid.uuid4().hex}",
            happened_at=datetime.now(timezone.utc),
        )
        session.add(event)
        session.commit()
        return user.id, event.id


def test_export_returns_the_accounts_own_rows(client):
    user_id, event_id = _make_user_with_data()

    response = client.get(f"/api/export?user_id={user_id}")
    assert response.status_code == 200
    body = response.json()

    assert body["user"]["id"] == user_id
    assert [e["id"] for e in body["tables"]["events"]] == [event_id]
    assert body["tables"]["events"][0]["content"] == "今天去爬山了"
    assert len(body["tables"]["data_sources"]) == 1


def test_export_never_contains_another_accounts_rows(client):
    mine, my_event = _make_user_with_data()
    theirs, their_event = _make_user_with_data()

    body = client.get(f"/api/export?user_id={mine}").json()

    event_ids = [e["id"] for e in body["tables"]["events"]]
    assert my_event in event_ids
    assert their_event not in event_ids
    assert body["user"]["id"] == mine


def test_export_leaves_out_the_password_hash(client):
    user_id, _ = _make_user_with_data()

    body = client.get(f"/api/export?user_id={user_id}").json()

    assert "password_hash" not in body["user"]
    assert "session_version" not in body["user"]
