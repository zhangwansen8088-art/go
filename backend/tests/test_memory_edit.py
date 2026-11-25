"""Editing and removing an approved memory."""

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


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"mem-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _memory(user_id: int, content: str = "用户住在杭州") -> int:
    from app.db import SessionLocal
    from app.models.memory import Memory

    with SessionLocal() as session:
        memory = Memory(
            user_id=user_id,
            content=content,
            source_event_ids=[],
            approved_at=datetime.now(timezone.utc),
            embedding=[0.1, 0.2],
            embedding_model="old-model",
        )
        session.add(memory)
        session.commit()
        return memory.id


def test_edit_updates_content_and_clears_the_stale_vector(client):
    user_id = _user()
    memory_id = _memory(user_id)

    response = client.patch(
        f"/api/memories/{memory_id}?user_id={user_id}", json={"user_id": user_id, "content": "用户住在上海"}
    )
    assert response.status_code == 200
    assert response.json()["content"] == "用户住在上海"

    listed = client.get(f"/api/memories?user_id={user_id}").json()
    assert [m["content"] for m in listed] == ["用户住在上海"]

    from app.db import SessionLocal
    from app.models.memory import Memory

    with SessionLocal() as session:
        memory = session.get(Memory, memory_id)
        # A vector of the old text must never be reused for the new text.
        assert memory.embedding is None
        assert memory.embedding_model is None


def test_edit_rejects_empty_content(client):
    user_id = _user()
    memory_id = _memory(user_id)

    response = client.patch(
        f"/api/memories/{memory_id}?user_id={user_id}", json={"user_id": user_id, "content": "   "}
    )
    assert response.status_code == 422


def test_edit_cannot_reach_another_accounts_memory(client):
    owner = _user()
    other = _user()
    memory_id = _memory(owner)

    response = client.patch(
        f"/api/memories/{memory_id}?user_id={other}", json={"user_id": other, "content": "改掉它"}
    )
    assert response.status_code == 404

    listed = client.get(f"/api/memories?user_id={owner}").json()
    assert listed[0]["content"] == "用户住在杭州"


def test_delete_archives_the_memory_out_of_use(client):
    user_id = _user()
    memory_id = _memory(user_id)

    response = client.request("DELETE", f"/api/memories/{memory_id}?user_id={user_id}")
    assert response.status_code == 200

    assert client.get(f"/api/memories?user_id={user_id}").json() == []

    from app.db import SessionLocal
    from app.models.memory import Memory

    with SessionLocal() as session:
        memory = session.get(Memory, memory_id)
        # Soft delete: the row (and its audit trail) survives, but it is no
        # longer read for replies.
        assert memory is not None
        assert memory.archived_at is not None


def test_delete_cannot_reach_another_accounts_memory(client):
    owner = _user()
    other = _user()
    memory_id = _memory(owner)

    response = client.request("DELETE", f"/api/memories/{memory_id}?user_id={other}")
    assert response.status_code == 404
    assert len(client.get(f"/api/memories?user_id={owner}").json()) == 1


def test_archived_memories_can_be_listed_and_restored(client):
    user_id = _user()
    memory_id = _memory(user_id)
    assert (
        client.request(
            "DELETE", f"/api/memories/{memory_id}?user_id={user_id}"
        ).status_code
        == 200
    )

    archived = client.get(f"/api/memories/archived?user_id={user_id}").json()
    assert [row["id"] for row in archived] == [memory_id]

    restored = client.post(
        f"/api/memories/{memory_id}/restore?user_id={user_id}",
        json={"user_id": user_id},
    )
    assert restored.status_code == 200

    assert [m["id"] for m in client.get(f"/api/memories?user_id={user_id}").json()] == [
        memory_id
    ]
    assert client.get(f"/api/memories/archived?user_id={user_id}").json() == []


def test_restore_rejects_a_memory_that_is_not_archived_or_not_mine(client):
    owner = _user()
    other = _user()
    memory_id = _memory(owner)

    response = client.post(
        f"/api/memories/{memory_id}/restore?user_id={owner}",
        json={"user_id": owner},
    )
    assert response.status_code == 404

    assert (
        client.post(
            f"/api/memories/{memory_id}/restore?user_id={other}",
            json={"user_id": other},
        ).status_code
        == 404
    )
