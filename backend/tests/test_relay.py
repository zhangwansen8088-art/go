"""Task 4: outbox relay — at-least-once delivery with bounded retries.

The relay is driven against real PostgreSQL (conftest fixtures) but fake
queues: the tests pin exactly what the relay may assume of a queue
(``publish(task_id)`` either returning or raising) and what it must do with
the outbox rows in both cases.

A relay round owns its own transaction and refuses a session that already
has one, so each test commits ``create_task`` before calling ``run_once``.
That is also what production wants: the row locks taken with
``FOR UPDATE SKIP LOCKED`` must be released at the end of every round.
"""

import logging

import pytest
from sqlalchemy import text

from app import relay
from app.models.task import Outbox, Task
from app.tasks import create


class FakeQueue:
    """Records what a worker would have been asked to do."""

    def __init__(self):
        self.published = []

    def publish(self, task_id):
        self.published.append(task_id)


class FailingQueue:
    """Every publish fails, as a Redis outage would look to the relay."""

    def __init__(self, error=None):
        self.calls = []
        self.error = error or RuntimeError("redis down")

    def publish(self, task_id):
        self.calls.append(task_id)
        raise self.error


class SelectiveQueue:
    """Fails one task id (a poisoned row) and accepts the rest."""

    def __init__(self, failing_task_id):
        self.failing_task_id = failing_task_id
        self.calls = []
        self.published = []

    def publish(self, task_id):
        self.calls.append(task_id)
        if task_id == self.failing_task_id:
            raise RuntimeError("poisoned row")
        self.published.append(task_id)


@pytest.fixture
def fake_queue():
    return FakeQueue()


@pytest.fixture
def failing_queue():
    return FailingQueue()


# --------------------------------------------------------------------------
# happy path
# --------------------------------------------------------------------------


def test_relay_publishes_and_marks_sent(alembic_runner, session, fake_queue):
    alembic_runner.upgrade("head")
    task = create.create_task(session, "event_analysis", "k", {})
    session.commit()

    assert relay.run_once(session, fake_queue) == 1

    assert fake_queue.published == [task.id]
    row = session.query(Outbox).one()
    assert row.sent_at is not None
    assert row.attempts == 0
    assert row.last_error is None


def test_success_clears_stale_error_but_keeps_attempt_history(
    alembic_runner, session, fake_queue
):
    """A row that failed before and now succeeds must not keep stale error
    text; ``attempts`` stays as delivery history."""
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k", {})
    row = session.query(Outbox).one()
    row.attempts = 2
    row.last_error = "RuntimeError: redis down"
    session.commit()

    assert relay.run_once(session, fake_queue) == 1

    row = session.query(Outbox).one()
    assert row.sent_at is not None
    assert row.attempts == 2
    assert row.last_error is None


def test_run_once_refuses_a_session_with_uncommitted_work(
    alembic_runner, session, fake_queue
):
    """The relay commits unconditionally, so it must refuse a session that
    already has a transaction instead of committing the caller's work."""
    alembic_runner.upgrade("head")
    task = create.create_task(session, "event_analysis", "k", {})
    # Deliberately not committed: this is someone else's in-flight work.

    with pytest.raises(RuntimeError, match="active transaction"):
        relay.run_once(session, fake_queue)

    assert fake_queue.published == []
    assert session.query(Task).one().id == task.id  # still here, untouched

    # The refusal did not make it durable either.
    session.rollback()
    from app.db import SessionLocal

    with SessionLocal() as other:
        assert other.query(Task).count() == 0
        assert other.query(Outbox).count() == 0


def test_empty_outbox_publishes_nothing(alembic_runner, session, fake_queue):
    alembic_runner.upgrade("head")
    assert relay.run_once(session, fake_queue) == 0
    assert fake_queue.published == []


def test_sent_rows_are_not_published_again(alembic_runner, session, fake_queue):
    alembic_runner.upgrade("head")
    task = create.create_task(session, "event_analysis", "k", {})
    session.commit()

    assert relay.run_once(session, fake_queue) == 1
    assert relay.run_once(session, fake_queue) == 0

    assert fake_queue.published == [task.id]


# --------------------------------------------------------------------------
# queue failure: rows stay unsent and are retried
# --------------------------------------------------------------------------


def test_relay_survives_queue_failure(alembic_runner, session, failing_queue):
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k", {})
    session.commit()

    assert relay.run_once(session, failing_queue) == 0

    row = session.query(Outbox).one()
    assert row.sent_at is None
    assert row.attempts == 1
    assert row.last_error
    assert "redis down" in row.last_error


def test_next_successful_round_drains_the_backlog(
    alembic_runner, session, failing_queue, fake_queue
):
    """A Redis outage accumulates rows; the next healthy round drains them,
    oldest first."""
    alembic_runner.upgrade("head")
    first = create.create_task(session, "event_analysis", "a", {})
    second = create.create_task(session, "event_analysis", "b", {})
    session.commit()

    assert relay.run_once(session, failing_queue) == 0
    assert session.query(Outbox).filter(Outbox.sent_at.is_(None)).count() == 2
    session.commit()

    assert relay.run_once(session, fake_queue) == 2
    assert fake_queue.published == [first.id, second.id]
    assert session.query(Outbox).filter(Outbox.sent_at.is_(None)).count() == 0


def test_one_poisoned_row_does_not_block_the_batch(alembic_runner, session):
    alembic_runner.upgrade("head")
    poisoned = create.create_task(session, "event_analysis", "a", {})
    healthy = create.create_task(session, "event_analysis", "b", {})
    # Read the ids before committing: touching an expired attribute after the
    # commit would open a new transaction and trip the relay's guard.
    poisoned_id, healthy_id = poisoned.id, healthy.id
    session.commit()
    queue = SelectiveQueue(failing_task_id=poisoned_id)

    assert relay.run_once(session, queue) == 1

    rows = {row.task_id: row for row in session.query(Outbox).all()}
    assert queue.published == [healthy_id]
    assert rows[poisoned_id].sent_at is None
    assert rows[poisoned_id].attempts == 1
    assert rows[poisoned_id].last_error
    assert rows[healthy_id].sent_at is not None


# --------------------------------------------------------------------------
# bounded retries: 10 attempts, then the row is parked (never silently lost)
# --------------------------------------------------------------------------


def test_relay_stops_retrying_after_ten(
    alembic_runner, session, failing_queue, monkeypatch
):
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k", {})
    row = session.query(Outbox).one()
    row.attempts = relay.MAX_ATTEMPTS - 1
    session.commit()

    # alembic's fileConfig(disable_existing_loggers=True) switches off the
    # already-imported app.relay logger and detaches pytest's root handler;
    # capture on the relay logger directly (monkeypatch restores it after).
    relay_logger = logging.getLogger("app.relay")
    monkeypatch.setattr(relay_logger, "disabled", False)
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    capture = Capture(level=logging.WARNING)
    relay_logger.addHandler(capture)
    try:
        # The 10th failure is attempted, counted, and flagged in the log.
        assert relay.run_once(session, failing_queue) == 0
    finally:
        relay_logger.removeHandler(capture)

    assert len(failing_queue.calls) == 1
    row = session.query(Outbox).one()
    assert row.sent_at is None
    assert row.attempts == relay.MAX_ATTEMPTS
    messages = [r.getMessage() for r in records]
    assert any("retry cap" in m for m in messages), messages
    assert any(str(row.id) in m for m in messages), messages
    session.commit()

    # From now on the row is not selected at all...
    assert relay.run_once(session, failing_queue) == 0
    assert len(failing_queue.calls) == 1
    assert relay.MAX_ATTEMPTS == 10

    # ...but it stays queryable so an operator can find it.
    assert relay.stuck_count(session) == 1


def test_stuck_count_ignores_rows_that_are_sent_or_still_retrying(
    alembic_runner, session, fake_queue
):
    alembic_runner.upgrade("head")
    sent = create.create_task(session, "event_analysis", "sent", {})
    retrying = create.create_task(session, "event_analysis", "retrying", {})
    stuck = create.create_task(session, "event_analysis", "stuck", {})

    rows = session.query(Outbox).order_by(Outbox.id).all()
    for row in rows:
        if row.task_id == retrying.id:
            row.attempts = 3
        elif row.task_id == stuck.id:
            row.attempts = relay.MAX_ATTEMPTS
    session.commit()

    # The healthy row and the still-retrying row go out; the parked one does
    # not.
    assert relay.run_once(session, fake_queue) == 2
    assert fake_queue.published == [sent.id, retrying.id]
    assert relay.stuck_count(session) == 1


# --------------------------------------------------------------------------
# batching and concurrency
# --------------------------------------------------------------------------


def test_batch_size_is_bounded(alembic_runner, session, fake_queue, monkeypatch):
    alembic_runner.upgrade("head")
    for i in range(3):
        create.create_task(session, "event_analysis", f"k{i}", {})
    session.commit()

    monkeypatch.setattr(relay, "BATCH_SIZE", 2)
    assert relay.run_once(session, fake_queue) == 2
    assert relay.run_once(session, fake_queue) == 1
    assert len(fake_queue.published) == 3
    assert relay.BATCH_SIZE >= 1


def test_rows_locked_by_another_relay_are_skipped(
    alembic_runner, session, fake_queue
):
    """Two relay processes must never publish the same row: a row held
    ``FOR UPDATE`` by another transaction is skipped by ``SKIP LOCKED``."""
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k", {})
    session.commit()

    from app.db import SessionLocal

    other = SessionLocal()
    try:
        claimed = other.execute(
            text(
                "SELECT id FROM outbox WHERE sent_at IS NULL "
                "FOR UPDATE SKIP LOCKED"
            )
        ).all()
        assert len(claimed) == 1  # the other relay holds the only row

        assert relay.run_once(session, fake_queue) == 0
        assert fake_queue.published == []
    finally:
        other.rollback()
        other.close()

    # Once the other relay's transaction ends, the row is available again.
    assert relay.run_once(session, fake_queue) == 1
