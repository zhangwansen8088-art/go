"""Cross-user isolation on the reply/feedback endpoints (Task 13 review).

Object ids are enumerable autoincrement integers and V1 has no auth, so every
endpoint that accepts an id must also verify the caller's ``user_id`` owns the
object. These tests pin the three paths a stranger could otherwise reach: read
candidates, post feedback, and enqueue generation. A wrong owner is always a
404, indistinguishable from a missing object.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _seed_user(prefix: str) -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"{prefix}-{uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _seed_event(user_id: int, *, content: str = "私有消息") -> int:
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource

    with SessionLocal() as session:
        source = DataSource(user_id=user_id, kind="generic_text", label="test")
        session.add(source)
        session.flush()
        event = Event(
            user_id=user_id,
            source_id=source.id,
            external_id=None,
            happened_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            sender="A",
            content=content,
            status="ready",
        )
        session.add(event)
        session.commit()
        return event.id


def _seed_candidate(event_id: int) -> int:
    from app.db import SessionLocal
    from app.models.reply_candidate import ReplyCandidate

    with SessionLocal() as session:
        candidate = ReplyCandidate(
            event_id=event_id,
            request_id=str(uuid4()),
            content="别人的候选回复",
            provider="p",
            model="m",
        )
        session.add(candidate)
        session.commit()
        return candidate.id


def _counts() -> dict[str, int]:
    from sqlalchemy import func, select

    from app.db import SessionLocal
    from app.models.reply_feedback import ReplyFeedback
    from app.models.task import Task

    with SessionLocal() as session:
        feedback = session.execute(
            select(func.count()).select_from(ReplyFeedback)
        ).scalar_one()
        tasks = session.execute(
            select(func.count()).select_from(Task)
        ).scalar_one()
    return {"feedback": feedback, "tasks": tasks}


def test_other_user_cannot_read_candidates(client):
    owner = _seed_user("owner")
    stranger = _seed_user("stranger")
    event_id = _seed_event(owner)
    _seed_candidate(event_id)

    response = client.get(
        f"/api/events/{event_id}/replies", params={"user_id": stranger}
    )
    assert response.status_code == 404

    # The owner still can, so the 404 is about ownership, not the id.
    assert (
        client.get(
            f"/api/events/{event_id}/replies", params={"user_id": owner}
        ).status_code
        == 200
    )
    # ``user_id`` is required, not optional.
    assert client.get(f"/api/events/{event_id}/replies").status_code == 422


def test_other_user_cannot_post_feedback(client):
    owner = _seed_user("owner")
    stranger = _seed_user("stranger")
    event_id = _seed_event(owner)
    candidate_id = _seed_candidate(event_id)

    response = client.post(
        "/api/feedback",
        json={
            "user_id": stranger,
            "candidate_id": candidate_id,
            "action": "accepted",
        },
    )
    assert response.status_code == 404
    assert _counts()["feedback"] == 0

    # The owner can record the same action.
    ok = client.post(
        "/api/feedback",
        json={
            "user_id": owner,
            "candidate_id": candidate_id,
            "action": "accepted",
        },
    )
    assert ok.status_code == 201
    assert _counts()["feedback"] == 1

    # A feedback body without user_id is invalid, not anonymous.
    assert (
        client.post(
            "/api/feedback",
            json={"candidate_id": candidate_id, "action": "accepted"},
        ).status_code
        == 422
    )


def test_other_user_cannot_enqueue_generation(client):
    owner = _seed_user("owner")
    stranger = _seed_user("stranger")
    event_id = _seed_event(owner)

    response = client.post(
        f"/api/events/{event_id}/replies", params={"user_id": stranger}
    )
    assert response.status_code == 404
    assert _counts()["tasks"] == 0

    # The owner can queue one.
    queued = client.post(
        f"/api/events/{event_id}/replies", params={"user_id": owner}
    )
    assert queued.status_code == 202
    assert _counts()["tasks"] == 1

    # ``user_id`` is required on the POST too.
    assert client.post(f"/api/events/{event_id}/replies").status_code == 422
