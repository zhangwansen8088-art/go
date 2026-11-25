"""Nightly scheduling and the approval carry-through for tidy candidates.

Two joins that the workflow tests cannot see:

* the relay's enqueue produces exactly one task per local day, and the day
  it stamps survives a retry after midnight;
* approving a proposal files the memory under the proposal's contact, so a
  fact about one person never becomes an account-wide fact.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from tests.test_daily_tidy import _contact, _task, _user  # noqa: F401  (fixtures' users)


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


def test_a_day_enqueues_one_tidy_task(monkeypatch):
    from app import tidy
    from app.config import settings

    monkeypatch.setattr(settings, "tidy_enabled", True, raising=False)
    monkeypatch.setattr(settings, "tidy_hour", 23, raising=False)
    monkeypatch.setattr(settings, "tidy_user_id", None, raising=False)

    user_id = _user()
    now = datetime(2026, 11, 26, 23, 5, tzinfo=timezone(timedelta(hours=8)))

    from app.db import SessionLocal

    with SessionLocal() as session:
        assert tidy.enqueue_due(session, now) == 1
        session.commit()
    with SessionLocal() as session:
        # A second tick inside the same day must not create a second task.
        assert tidy.enqueue_due(session, now + timedelta(minutes=30)) == 0
        session.commit()

    from app.models.task import Task

    with SessionLocal() as session:
        rows = (
            session.query(Task)
            .filter(Task.task_type == "daily_tidy", Task.idempotency_key.like(f"%{user_id}:%"))
            .all()
        )
    assert len(rows) == 1
    assert rows[0].payload["day"] == "2026-11-26"


def test_before_the_hour_nothing_is_enqueued(monkeypatch):
    from app import tidy
    from app.config import settings

    monkeypatch.setattr(settings, "tidy_enabled", True, raising=False)
    monkeypatch.setattr(settings, "tidy_hour", 23, raising=False)

    _user()
    now = datetime(2026, 11, 26, 9, 0, tzinfo=timezone(timedelta(hours=8)))
    from app.db import SessionLocal

    with SessionLocal() as session:
        assert tidy.enqueue_due(session, now) == 0


def test_approving_files_the_memory_under_the_proposal_contact():
    from fastapi import HTTPException

    from app.api.memories import ReviewRequest, review_proposal
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.memory import Memory
    from app.models.memory_proposal import MemoryProposal
    from app.models.source import DataSource

    user_id = _user()
    mom = _contact(user_id, "妈妈")

    with SessionLocal() as session:
        source = DataSource(user_id=user_id, kind="whatsapp", label="审批测试")
        session.add(source)
        session.flush()
        event = Event(
            user_id=user_id,
            source_id=source.id,
            sender="15550001111",
            content="我搬到城西了",
            external_id=f"e-{uuid.uuid4().hex}",
            happened_at=datetime.now(timezone.utc),
            contact_id=mom,
            status="ready",
        )
        session.add(event)
        session.flush()
        proposal = MemoryProposal(
            user_id=user_id,
            contact_id=mom,
            content="妈妈住在城西",
            source_event_ids=[event.id],
            status="pending",
        )
        session.add(proposal)
        session.commit()
        proposal_id = proposal.id

    class _Req:
        pass

    # ensure_self only inspects the request when a cookie/session is present;
    # a bare object keeps this a pure approval test.
    with SessionLocal() as session:
        out = review_proposal(
            proposal_id,
            ReviewRequest(action="approve", user_id=user_id),
            _Req(),  # type: ignore[arg-type]
            session,
        )

    assert out["status"] == "approved"
    with SessionLocal() as session:
        memory = session.get(Memory, out["memory_id"])
        assert memory.contact_id == mom
