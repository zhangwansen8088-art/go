"""Task 14a: the queue/worker seam.

The relay publishes task ids; the worker consumes them. These tests pin the
two rules that make that safe:

* a queue message is a **hint** — ownership still comes from the conditional
  database UPDATE (``claim.claim_by_id``), so a redelivered or already-claimed
  id runs nothing;
* a queue timeout **falls back to the database poll**, because the reaper
  returns a crashed task to ``retrying`` without re-queueing it — a pure
  queue consumer would lose that work.

Unit tests use a fake queue (and a fake Redis client for the wire format), so
no live Redis is required. The worker tests still need PostgreSQL for the
same reason ``test_claim.py`` does: ``claim_by_id`` is a real conditional
UPDATE and SQLite cannot stand in for it.
"""

import logging
import threading
from datetime import datetime, timedelta, timezone

import pytest
import redis.exceptions

from app import queue as queue_mod, relay, worker
from app.models.task import Outbox, Task
from app.queue import RedisQueue
from app.tasks import claim, create, reaper


def _other_session():
    # Imported lazily: app.db reads DATABASE_URL at import time and the
    # conftest fixture only sets it when the tests start.
    from app.db import SessionLocal

    return SessionLocal()


# --------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------


class FakeQueue:
    """A queue that hands out a fixed list of ids, then "times out"."""

    def __init__(self, task_ids=()):
        self._ids = list(task_ids)
        self.published = []
        self.consume_calls = 0

    def publish(self, task_id):
        self.published.append(task_id)
        self._ids.append(task_id)

    def consume(self, timeout_seconds):
        self.consume_calls += 1
        return self._ids.pop(0) if self._ids else None


class FakeRedis:
    """The two list commands RedisQueue uses; no socket involved."""

    def __init__(self, responses=()):
        self.pushed = []
        self._responses = list(responses)
        self.brpop_calls = []

    def lpush(self, name, value):
        self.pushed.append((name, value))
        return 1

    def brpop(self, name, timeout):
        self.brpop_calls.append((name, timeout))
        return self._responses.pop(0) if self._responses else None


class BrokenRedis:
    """Every write fails, as a Redis outage looks to the relay."""

    def lpush(self, name, value):
        raise redis.exceptions.ConnectionError("redis down")

    def brpop(self, name, timeout):  # pragma: no cover - publish path only
        raise redis.exceptions.ConnectionError("redis down")


class RaisingQueue:
    """A queue whose read fails, as a Redis outage looks to the worker."""

    def __init__(self, error):
        self.error = error
        self.consume_calls = 0

    def consume(self, timeout_seconds):
        self.consume_calls += 1
        raise self.error


def _past() -> datetime:
    # 60s: the test container's clock can lag the host by ~1s, so a one-second
    # margin can still be in the container's future and read as unexpired.
    return datetime.now(timezone.utc) - timedelta(seconds=60)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_task(session, key: str = "k1") -> int:
    """Create and commit one task; return its id (not a possibly-expired ORM
    instance)."""
    task = create.create_task(session, "event_analysis", key, {})
    task_id = task.id
    session.commit()
    return task_id


# --------------------------------------------------------------------------
# RedisQueue: the concrete implementation (no live Redis)
# --------------------------------------------------------------------------


def test_publish_encodes_the_task_id_on_the_configured_list():
    client = FakeRedis()
    q = RedisQueue(client=client, name="tasks")
    q.publish(42)
    assert client.pushed == [("tasks", "42")]


def test_consume_returns_an_int_then_none_on_timeout():
    client = FakeRedis([("tasks", b"42")])
    q = RedisQueue(client=client, name="tasks")

    assert q.consume(0.2) == 42
    assert q.consume(0.2) is None
    # Sub-second budgets are rounded up to Redis's one-second minimum; they
    # must never round down to 0, which means "block forever".
    assert client.brpop_calls == [("tasks", 1), ("tasks", 1)]


def test_consume_accepts_a_decoded_response():
    client = FakeRedis([("tasks", "7")])
    assert RedisQueue(client=client, name="tasks").consume(1) == 7


def test_ping_reports_a_reachable_server():
    """The entrypoints probe Redis with ``ping``; it must raise or return."""

    class PingingRedis:
        def __init__(self):
            self.calls = 0

        def ping(self):
            self.calls += 1
            return True

    client = PingingRedis()
    assert RedisQueue(client=client).ping() is None
    assert client.calls == 1


def test_ping_propagates_a_connection_error():
    """A probe must not swallow an outage: the caller decides the fallback."""

    class DeadRedis:
        def ping(self):
            raise redis.exceptions.ConnectionError("redis down")

    with pytest.raises(redis.exceptions.ConnectionError):
        RedisQueue(client=DeadRedis()).ping()


def test_consume_rejects_a_non_positive_timeout():
    with pytest.raises(ValueError):
        RedisQueue(client=FakeRedis(), name="tasks").consume(0)


# --------------------------------------------------------------------------
# claim_by_id: ownership comes from the row, not the message
# --------------------------------------------------------------------------


def test_claim_by_id_claims_a_queued_task(alembic_runner, session):
    alembic_runner.upgrade("head")
    task_id = _new_task(session)

    claimed = claim.claim_by_id(session, task_id, "w1")

    assert claimed is not None
    assert claimed.id == task_id
    assert claimed.status == "processing"
    assert claimed.worker_id == "w1"
    assert claimed.attempts == 1
    assert claimed.lease_until > _now() + timedelta(seconds=250)


def test_claim_by_id_returns_none_for_an_already_claimed_task(
    alembic_runner, session
):
    alembic_runner.upgrade("head")
    task_id = _new_task(session)
    assert claim.claim_by_id(session, task_id, "w1") is not None
    session.commit()

    with _other_session() as other:
        assert claim.claim_by_id(other, task_id, "w2") is None
        assert other.get(Task, task_id).worker_id == "w1"


def test_two_workers_claiming_the_same_id_have_exactly_one_winner(
    alembic_runner, session
):
    alembic_runner.upgrade("head")
    task_id = _new_task(session)

    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def run(name: str) -> None:
        with _other_session() as s:
            barrier.wait(timeout=10)
            winner = claim.claim_by_id(s, task_id, name)
            outcomes[name] = winner is not None
            s.commit()

    threads = [threading.Thread(target=run, args=(name,)) for name in ("w1", "w2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert list(outcomes.values()).count(True) == 1, outcomes
    assert list(outcomes.values()).count(False) == 1, outcomes


def test_claim_by_id_skips_terminal_rows_and_future_leases(
    alembic_runner, session
):
    alembic_runner.upgrade("head")
    done_id = _new_task(session, "done")
    session.get(Task, done_id).status = "succeeded"
    backoff = create.create_task(session, "event_analysis", "backoff", {})
    backoff.status = "retrying"
    backoff.lease_until = _now() + timedelta(seconds=60)
    backoff_id = backoff.id
    session.commit()

    assert claim.claim_by_id(session, done_id, "w1") is None
    assert claim.claim_by_id(session, backoff_id, "w1") is None


# --------------------------------------------------------------------------
# worker: queue first, poll as fallback
# --------------------------------------------------------------------------


def test_queue_hint_for_an_already_claimed_task_runs_nothing(
    alembic_runner, session
):
    alembic_runner.upgrade("head")
    task_id = _new_task(session)
    original = claim.claim_by_id(session, task_id, "w0")
    assert original is not None
    session.commit()

    calls = []

    def handler(s, t):  # pragma: no cover - must not run
        calls.append(t.id)
        return "x"

    queue = FakeQueue([task_id])
    assert worker.process_one(session, "w1", handler, queue) is False
    assert calls == []

    with _other_session() as check:
        row = check.get(Task, task_id)
        assert row.status == "processing"
        assert row.worker_id == "w0"
        assert row.attempts == 1


def test_the_same_id_published_twice_runs_once(alembic_runner, session):
    alembic_runner.upgrade("head")
    task_id = _new_task(session)
    calls = []

    def handler(s, t):
        calls.append(t.id)
        return "result"

    queue = FakeQueue([task_id, task_id])
    assert worker.process_one(session, "w1", handler, queue) is True
    assert worker.process_one(session, "w1", handler, queue) is False

    assert calls == [task_id]
    with _other_session() as check:
        assert check.get(Task, task_id).status == "succeeded"


def test_queue_timeout_falls_back_to_the_database_poll(alembic_runner, session):
    alembic_runner.upgrade("head")
    task_id = _new_task(session)

    queue = FakeQueue([])  # consume always "times out"
    assert worker.process_one(session, "w1", lambda s, t: "x", queue) is True

    with _other_session() as check:
        assert check.get(Task, task_id).status == "succeeded"


def test_reaped_task_absent_from_the_queue_is_still_processed(
    alembic_runner, session
):
    """The reaper moves a crashed task to ``retrying`` without re-queueing
    it; the poll fallback is what keeps it from being stranded."""
    alembic_runner.upgrade("head")
    task_id = _new_task(session)

    crashed = claim.claim_next(session, "w0")
    assert crashed is not None
    crashed.lease_until = _past()
    session.commit()
    assert reaper.reap_expired(session) == 1
    session.commit()

    queue = FakeQueue([])  # the id was never published
    assert worker.process_one(session, "w1", lambda s, t: "x", queue) is True

    with _other_session() as check:
        row = check.get(Task, task_id)
        assert row.status == "succeeded"
        assert row.attempts == 2  # the crashed claim, then the fallback claim


def test_a_failing_queue_read_falls_back_to_the_poll(alembic_runner, session):
    """A Redis outage must degrade to the database poll, not raise: the
    fallback exists precisely for a queue that cannot be read."""
    alembic_runner.upgrade("head")
    task_id = _new_task(session)
    queue = RaisingQueue(redis.exceptions.ConnectionError("redis down"))

    assert worker.process_one(session, "w1", lambda s, t: "x", queue) is True
    assert queue.consume_calls == 1

    with _other_session() as check:
        assert check.get(Task, task_id).status == "succeeded"


def test_a_corrupt_queue_payload_is_skipped_and_falls_back(
    alembic_runner, session
):
    """``int(raw)`` on garbage raises; one bad message must not kill the
    worker while the row it referred to is still claimable in the database."""
    alembic_runner.upgrade("head")
    task_id = _new_task(session)
    queue = RedisQueue(client=FakeRedis([("tasks", b"not-an-int")]), name="tasks")

    assert worker.process_one(session, "w1", lambda s, t: "x", queue) is True

    with _other_session() as check:
        assert check.get(Task, task_id).status == "succeeded"


def test_process_one_leaves_no_transaction_when_nothing_is_claimable(
    alembic_runner, session
):
    """A poll miss must not hand the caller a session stuck in an open
    transaction: the next cycle blocks on the queue with that transaction
    (and its pooled connection) held."""
    alembic_runner.upgrade("head")
    assert session.in_transaction() is False

    assert worker.process_one(session, "w1", queue=FakeQueue([])) is False
    assert session.in_transaction() is False


def test_process_one_refuses_a_session_with_uncommitted_work(
    alembic_runner, session
):
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "uncommitted", {})

    with pytest.raises(RuntimeError, match="active transaction"):
        worker.process_one(session, "w1")

    session.rollback()
    with _other_session() as check:
        assert check.query(Task).count() == 0


# --------------------------------------------------------------------------
# a failed task is logged (otherwise a failure is invisible in worker logs)
# --------------------------------------------------------------------------


class _RetryableBoom(Exception):
    retryable = True


class _PermanentBoom(Exception):
    retryable = False


def _capture_worker_logs(monkeypatch):
    """Collect ``app.worker`` records even after alembic disables its logger.

    ``alembic/env.py`` calls ``fileConfig(disable_existing_loggers=True)``,
    which switches off the already-imported ``app.worker`` logger, so a bare
    ``caplog`` would see nothing and the assertion would be vacuous.
    """
    worker_logger = logging.getLogger("app.worker")
    monkeypatch.setattr(worker_logger, "disabled", False)
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = Capture(level=logging.WARNING)
    worker_logger.addHandler(handler)
    # Restore the logger's own level after the test (monkeypatch also restores
    # ``disabled``); the handler is removed by the caller.
    monkeypatch.setattr(worker_logger, "level", worker_logger.level)
    worker_logger.setLevel(logging.WARNING)
    return worker_logger, handler, records


@pytest.mark.parametrize(
    "exc, expected_status",
    [
        (_RetryableBoom("upstream 503"), "retrying"),
        (_PermanentBoom("bad payload"), "failed"),
    ],
    ids=["retryable-landing-retrying", "permanent-landing-failed"],
)
def test_a_failed_task_logs_its_id_and_landing_status(
    alembic_runner, session, monkeypatch, exc, expected_status
):
    """The ordinary retry/failure paths must emit a log line naming the task.

    ``tasks.error`` is the only other trace and no router exposes tasks, so
    without this an operator sees nothing in ``docker compose logs worker``.
    """
    alembic_runner.upgrade("head")
    task_id = _new_task(session)

    logger, handler, records = _capture_worker_logs(monkeypatch)

    def failing_handler(s, t):
        raise exc

    try:
        assert worker.process_one(session, "w1", failing_handler) is True
    finally:
        logger.removeHandler(handler)

    messages = [record.getMessage() for record in records]
    assert any(
        str(task_id) in message and expected_status in message
        for message in messages
    ), messages
    # The exception class is named; its message must not leak.
    assert any(type(exc).__name__ in message for message in messages), messages
    assert str(exc) not in "\n".join(messages)


# --------------------------------------------------------------------------
# relay: publish failures surface, they are never swallowed
# --------------------------------------------------------------------------


def test_publish_failure_surfaces_to_the_relay(alembic_runner, session):
    alembic_runner.upgrade("head")
    task_id = _new_task(session)
    queue = RedisQueue(client=BrokenRedis(), name="tasks")

    assert relay.run_once(session, queue) == 0

    row = session.query(Outbox).one()
    assert row.task_id == task_id
    assert row.sent_at is None
    assert row.attempts == 1
    assert row.last_error and "redis down" in row.last_error


def test_real_queue_satisfies_the_relay_protocol():
    """The relay only needs ``publish(task_id)``; RedisQueue provides it."""
    assert hasattr(RedisQueue, "publish")
    assert callable(RedisQueue.publish)
    assert queue_mod.DEFAULT_CONSUME_TIMEOUT_SECONDS > 0
