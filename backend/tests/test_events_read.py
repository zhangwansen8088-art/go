"""Event read endpoints: list and detail (design §8).

These back the minimal frontend: the list is what the user watches change
from ``received`` to ``ready``, and the detail explains why no reply has been
generated yet. Both are user-scoped even though V1 has no auth header.
"""

from datetime import datetime, timedelta, timezone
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


def _email(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}@example.com"


def _make_user_source(prefix: str) -> SimpleNamespace:
    from app.db import SessionLocal
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=_email(prefix))
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind="generic_text", label="test")
        session.add(source)
        session.commit()
        return SimpleNamespace(user_id=user.id, source_id=source.id)


def _make_event(
    user_id: int,
    source_id: int,
    *,
    sender: str,
    content: str,
    status: str,
    happened_at: datetime,
    deleted: bool = False,
) -> int:
    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        event = Event(
            user_id=user_id,
            source_id=source_id,
            external_id=f"ext-{uuid4().hex}",
            happened_at=happened_at,
            sender=sender,
            content=content,
            status=status,
            deleted_at=(
                datetime.now(timezone.utc) if deleted else None
            ),
        )
        session.add(event)
        session.commit()
        return event.id


def _make_analysis(event_id: int, *, summary: str) -> None:
    from app.db import SessionLocal
    from app.models.event_analysis import EventAnalysis
    from app.models.task import Task

    with SessionLocal() as session:
        task = Task(
            task_type="event_analysis",
            idempotency_key=f"evt-read-{uuid4().hex}",
            payload={"event_id": event_id},
        )
        session.add(task)
        session.flush()
        session.add(
            EventAnalysis(
                event_id=event_id,
                task_id=task.id,
                summary=summary,
                intent="price_inquiry",
                provider="openai",
                model="test-model",
                pipeline_version="test-v1",
            )
        )
        session.commit()


def _make_candidates(event_id: int, contents: list[str]) -> None:
    from app.db import SessionLocal
    from app.models.reply_candidate import ReplyCandidate

    request_id = str(uuid4())
    with SessionLocal() as session:
        for content in contents:
            session.add(
                ReplyCandidate(
                    event_id=event_id,
                    request_id=request_id,
                    content=content,
                    provider="openai",
                    model="test-model",
                )
            )
        session.commit()


def test_list_is_user_scoped_and_hides_deleted(client):
    mine = _make_user_source("mine")
    theirs = _make_user_source("theirs")
    base = datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)

    older = _make_event(
        mine.user_id,
        mine.source_id,
        sender="A",
        content="older",
        status="ready",
        happened_at=base,
    )
    newer = _make_event(
        mine.user_id,
        mine.source_id,
        sender="B",
        content="newer",
        status="received",
        happened_at=base + timedelta(minutes=1),
    )
    _make_event(
        mine.user_id,
        mine.source_id,
        sender="C",
        content="deleted",
        status="ready",
        happened_at=base + timedelta(minutes=2),
        deleted=True,
    )
    _make_event(
        theirs.user_id,
        theirs.source_id,
        sender="D",
        content="other user",
        status="ready",
        happened_at=base + timedelta(minutes=3),
    )

    response = client.get(f"/api/events?user_id={mine.user_id}")
    assert response.status_code == 200
    body = response.json()
    assert [row["id"] for row in body] == [newer, older]
    assert body[0]["analysis_status"] == "received"
    assert body[1]["analysis_status"] == "ready"

    # ``user_id`` is not optional: a bare listing does not exist.
    assert client.get("/api/events").status_code == 422


def test_list_filters_by_status(client):
    mine = _make_user_source("filter")
    base = datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)
    ready = _make_event(
        mine.user_id,
        mine.source_id,
        sender="A",
        content="ready",
        status="ready",
        happened_at=base,
    )
    _make_event(
        mine.user_id,
        mine.source_id,
        sender="B",
        content="received",
        status="received",
        happened_at=base + timedelta(minutes=1),
    )

    response = client.get(f"/api/events?user_id={mine.user_id}&status=ready")
    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == [ready]


def test_detail_carries_analysis_and_candidate_count(client):
    mine = _make_user_source("detail")
    event_id = _make_event(
        mine.user_id,
        mine.source_id,
        sender="A",
        content="message",
        status="ready",
        happened_at=datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc),
    )
    _make_analysis(event_id, summary="客户询问价格。")
    _make_candidates(event_id, ["回复一", "回复二"])

    response = client.get(f"/api/events/{event_id}?user_id={mine.user_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["content"] == "message"
    assert body["analysis_status"] == "ready"
    assert body["has_analysis"] is True
    assert body["analysis"]["summary"] == "客户询问价格。"
    assert body["analysis"]["intent"] == "price_inquiry"
    assert body["candidate_count"] == 2
    assert body["has_candidates"] is True


def test_detail_hides_other_users_and_deleted_events(client):
    mine = _make_user_source("owner")
    theirs = _make_user_source("stranger")
    base = datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)

    other = _make_event(
        theirs.user_id,
        theirs.source_id,
        sender="B",
        content="not yours",
        status="ready",
        happened_at=base,
    )
    deleted = _make_event(
        mine.user_id,
        mine.source_id,
        sender="C",
        content="gone",
        status="ready",
        happened_at=base + timedelta(minutes=1),
        deleted=True,
    )

    # Another user's event and a missing event are indistinguishable.
    assert (
        client.get(f"/api/events/{other}?user_id={mine.user_id}").status_code
        == 404
    )
    assert (
        client.get(f"/api/events/{deleted}?user_id={mine.user_id}").status_code
        == 404
    )
    # ``user_id`` is required on the detail lookup too.
    assert client.get(f"/api/events/{other}").status_code == 422


# --------------------------------------------------------------------------
# DELETE /api/events/{id} — soft delete (design §8)
# --------------------------------------------------------------------------


def _base_time() -> datetime:
    return datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)


def test_owner_soft_deletes_event_and_it_disappears(client):
    mine = _make_user_source("delete")
    event_id = _make_event(
        mine.user_id,
        mine.source_id,
        sender="A",
        content="remove me",
        status="ready",
        happened_at=_base_time(),
    )

    response = client.delete(f"/api/events/{event_id}?user_id={mine.user_id}")
    assert response.status_code in (200, 204)

    # Gone from the list and from the detail route.
    listed = client.get(f"/api/events?user_id={mine.user_id}").json()
    assert all(row["id"] != event_id for row in listed)
    assert (
        client.get(f"/api/events/{event_id}?user_id={mine.user_id}").status_code
        == 404
    )


def test_soft_delete_sets_deleted_at_and_keeps_candidates(client):
    """Candidates/analysis rows stay in the table; only their event goes away."""
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.reply_candidate import ReplyCandidate
    from sqlalchemy import func, select

    mine = _make_user_source("soft")
    event_id = _make_event(
        mine.user_id,
        mine.source_id,
        sender="A",
        content="keep rows",
        status="ready",
        happened_at=_base_time(),
    )
    _make_candidates(event_id, ["回复一", "回复二"])

    assert client.delete(f"/api/events/{event_id}?user_id={mine.user_id}").status_code in (200, 204)

    with SessionLocal() as session:
        event = session.get(Event, event_id)
        assert event is not None
        assert event.deleted_at is not None
        remaining = session.execute(
            select(func.count())
            .select_from(ReplyCandidate)
            .where(ReplyCandidate.event_id == event_id)
        ).scalar_one()
    assert remaining == 2

    # The reply routes now treat the event as missing.
    assert (
        client.get(f"/api/events/{event_id}/replies?user_id={mine.user_id}").status_code
        == 404
    )


def test_deleting_twice_is_404(client):
    mine = _make_user_source("twice")
    event_id = _make_event(
        mine.user_id,
        mine.source_id,
        sender="A",
        content="delete twice",
        status="ready",
        happened_at=_base_time(),
    )

    assert client.delete(f"/api/events/{event_id}?user_id={mine.user_id}").status_code in (200, 204)
    assert client.delete(f"/api/events/{event_id}?user_id={mine.user_id}").status_code == 404


def test_delete_other_users_event_is_404_and_untouched(client):
    mine = _make_user_source("del-owner")
    theirs = _make_user_source("del-stranger")
    event_id = _make_event(
        theirs.user_id,
        theirs.source_id,
        sender="B",
        content="not yours to delete",
        status="ready",
        happened_at=_base_time(),
    )

    assert client.delete(f"/api/events/{event_id}?user_id={mine.user_id}").status_code == 404

    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        assert session.get(Event, event_id).deleted_at is None


def test_delete_requires_user_id(client):
    mine = _make_user_source("del-nouser")
    event_id = _make_event(
        mine.user_id,
        mine.source_id,
        sender="A",
        content="needs a user",
        status="ready",
        happened_at=_base_time(),
    )
    assert client.delete(f"/api/events/{event_id}").status_code == 422
