"""Task 5: atomic claim, completion, and lease renewal.

This is the concurrency-correctness core (Review Focus 1). ``claim_next`` must
be a single conditional ``UPDATE ... RETURNING`` — never read-then-write — so
two workers racing for one row produce exactly one winner and one ``None``.

The tests run against real PostgreSQL (conftest fixtures); SQLite is not
substituted by design, because ``FOR UPDATE SKIP LOCKED`` is the mechanism
under test.
"""

import threading
from datetime import datetime, timedelta, timezone

import pytest

from app.models.task import Task
from app.tasks import claim, create, finish, reaper
from app import worker


def _past() -> datetime:
    # 60s, not 1s: the test container's clock can lag the host by ~1s, so
    # "one second ago" on the host may still be in the container's future and
    # the lease would read as unexpired.
    return datetime.now(timezone.utc) - timedelta(seconds=60)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------
# the core guarantee: one task, two workers, one winner
# --------------------------------------------------------------------------


def test_two_workers_claim_different_tasks(alembic_runner, session):
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k1", {})

    a = claim.claim_next(session, "w1")
    b = claim.claim_next(session, "w2")

    assert a is not None
    assert b is None  # only one task exists; the second worker gets nothing


def test_claimed_task_invisible_to_others(alembic_runner, session):
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k1", {})
    session.commit()

    claimed = claim.claim_next(session, "w1")
    assert claimed is not None
    session.commit()

    from app.db import SessionLocal

    with SessionLocal() as other:
        assert claim.claim_next(other, "w2") is None


def test_concurrent_claim_has_exactly_one_winner(alembic_runner, session):
    """Two real sessions race for one row at the same instant.

    ``FOR UPDATE SKIP LOCKED`` must make the loser see no claimable row
    instead of blocking or claiming the same task. This is the empirical form
    of Review Focus 1: a read-then-write implementation would let both read
    the same ``queued`` row and both claim it.
    """
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "race", {})
    session.commit()

    from app.db import SessionLocal

    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def run(name: str) -> None:
        with SessionLocal() as s:
            barrier.wait(timeout=10)
            task = claim.claim_next(s, name)
            outcomes[name] = task.worker_id if task is not None else None
            s.commit()

    threads = [threading.Thread(target=run, args=(name,)) for name in ("w1", "w2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    winners = [name for name, won in outcomes.items() if won is not None]
    assert len(winners) == 1, outcomes
    # The winner's worker_id is its own name.
    assert outcomes[winners[0]] == winners[0]
    assert list(outcomes.values()).count(None) == 1


def test_claim_returns_none_when_queue_is_empty(alembic_runner, session):
    alembic_runner.upgrade("head")
    assert claim.claim_next(session, "w1") is None


# --------------------------------------------------------------------------
# what the claim writes
# --------------------------------------------------------------------------


def test_claim_marks_processing_and_leases_the_task(alembic_runner, session):
    alembic_runner.upgrade("head")
    created = create.create_task(session, "event_analysis", "k1", {})
    created_id = created.id

    task = claim.claim_next(session, "w1", lease_seconds=300)

    assert task is not None
    assert task.id == created_id
    assert task.status == "processing"
    assert task.worker_id == "w1"
    assert task.attempts == 1
    assert task.started_at is not None
    assert task.lease_until is not None
    # Five minutes from the database clock, not some past/future typo.
    assert task.lease_until > _now() + timedelta(seconds=250)
    assert task.lease_until < _now() + timedelta(seconds=350)


def test_claim_is_oldest_first(alembic_runner, session):
    alembic_runner.upgrade("head")
    first = create.create_task(session, "event_analysis", "k1", {})
    second = create.create_task(session, "event_analysis", "k2", {})
    first_id, second_id = first.id, second.id

    assert claim.claim_next(session, "w1").id == first_id
    assert claim.claim_next(session, "w2").id == second_id


def test_second_claim_keeps_started_at_and_increments_attempts(
    alembic_runner, session
):
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k1", {})
    session.commit()

    first = claim.claim_next(session, "w1")
    first_started = first.started_at
    assert first.attempts == 1
    # Simulate the lease expiring (worker crashed); the reaper returns the
    # processing row to the queue.
    first.lease_until = _past()
    session.commit()
    assert reaper.reap_expired(session) == 1
    session.commit()

    second = claim.claim_next(session, "w2")
    assert second is not None
    assert second.attempts == 2
    # coalesce(started_at, now()) must not move the first start time.
    assert second.started_at == first_started
    assert second.worker_id == "w2"


def test_terminal_tasks_are_never_claimable(alembic_runner, session):
    alembic_runner.upgrade("head")
    task = create.create_task(session, "event_analysis", "k1", {})
    for status in ("succeeded", "failed", "cancelled"):
        task.status = status
        task.lease_until = None
        session.commit()
        assert claim.claim_next(session, "w1") is None


def test_queued_task_with_future_lease_is_not_claimable(alembic_runner, session):
    """A future lease is the retry-backoff mechanism; it hides the row."""
    alembic_runner.upgrade("head")
    task = create.create_task(session, "event_analysis", "k1", {})
    task.status = "retrying"
    task.lease_until = _now() + timedelta(seconds=60)
    session.commit()

    assert claim.claim_next(session, "w1") is None


def test_rejects_non_positive_lease(alembic_runner, session):
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k1", {})
    with pytest.raises(ValueError):
        claim.claim_next(session, "w1", lease_seconds=0)


# --------------------------------------------------------------------------
# finish.succeed
# --------------------------------------------------------------------------


def test_succeed_clears_worker_and_lease(alembic_runner, session):
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k1", {})
    session.commit()
    task = claim.claim_next(session, "w1")

    assert finish.succeed(session, task, "analysis:42") is True
    session.commit()

    assert task.status == "succeeded"
    assert task.result_ref == "analysis:42"
    assert task.worker_id is None
    assert task.lease_until is None
    assert task.finished_at is not None
    # A succeeded task can never be claimed again.
    assert claim.claim_next(session, "w2") is None


def test_succeed_refuses_a_task_that_is_not_processing(alembic_runner, session):
    alembic_runner.upgrade("head")
    task = create.create_task(session, "event_analysis", "k1", {})  # queued

    assert finish.succeed(session, task, "x") is False
    assert task.status == "queued"
    assert task.result_ref is None


# --------------------------------------------------------------------------
# finish.fail: retryable vs. exhausted
# --------------------------------------------------------------------------


def test_fail_retryable_sets_retrying_with_backoff(alembic_runner, session):
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k1", {})
    session.commit()
    task = claim.claim_next(session, "w1")  # attempts = 1

    assert finish.fail(session, task, "timeout", retryable=True) is True
    session.commit()

    assert task.status == "retrying"
    assert task.worker_id is None
    assert task.error == "timeout"
    assert task.finished_at is None
    # First retry backs off 30 s (design §6.7), so it is not claimable now.
    assert task.lease_until > _now() + timedelta(seconds=20)
    assert task.lease_until < _now() + timedelta(seconds=40)
    assert claim.claim_next(session, "w2") is None

    # Once the backoff elapses the task is claimable again.
    task.lease_until = _past()
    session.commit()
    again = claim.claim_next(session, "w2")
    assert again is not None
    assert again.attempts == 2


def test_fail_retryable_when_attempts_exhausted_becomes_failed(
    alembic_runner, session
):
    alembic_runner.upgrade("head")
    task = create.create_task(session, "event_analysis", "k1", {})
    task.max_attempts = 1
    session.commit()
    claimed = claim.claim_next(session, "w1")  # attempts = 1 == max

    assert finish.fail(session, claimed, "boom", retryable=True) is True
    session.commit()

    assert claimed.status == "failed"
    assert claimed.lease_until is None
    assert claimed.worker_id is None
    assert claimed.finished_at is not None
    assert claim.claim_next(session, "w2") is None


def test_fail_non_retryable_is_failed_immediately(alembic_runner, session):
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k1", {})
    session.commit()
    task = claim.claim_next(session, "w1")

    assert finish.fail(session, task, "bad request", retryable=False) is True
    session.commit()

    assert task.status == "failed"
    assert task.finished_at is not None


def test_finish_cannot_clobber_a_task_reclaimed_by_another_worker(
    alembic_runner, session
):
    """A zombie worker whose lease expired must not overwrite the new owner's
    state: finish is fenced on ``status='processing'`` and ``worker_id``."""
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k1", {})
    session.commit()

    zombie = claim.claim_next(session, "w1")
    zombie.lease_until = _past()  # its lease expired
    session.commit()
    assert reaper.reap_expired(session) == 1
    session.commit()

    from app.db import SessionLocal

    with SessionLocal() as other:
        fresh = claim.claim_next(other, "w2")
        assert fresh is not None
        assert fresh.worker_id == "w2"
        other.commit()

    # The zombie now tries to finish what it no longer owns.
    assert finish.succeed(session, zombie, "stale") is False
    assert finish.fail(session, zombie, "stale", retryable=True) is False
    session.commit()

    with SessionLocal() as check:
        row = check.get(Task, zombie.id)
        assert row.status == "processing"
        assert row.worker_id == "w2"
        assert row.result_ref is None


# --------------------------------------------------------------------------
# lease renewal: a heartbeating worker is not reaped
# --------------------------------------------------------------------------


def test_renew_lease_extends_the_lease(alembic_runner, session):
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k1", {})
    session.commit()
    task = claim.claim_next(session, "w1", lease_seconds=1)
    session.commit()

    assert claim.renew_lease(session, task, lease_seconds=300) is True
    session.commit()

    assert task.lease_until > _now() + timedelta(seconds=250)


def test_renew_lease_fails_for_a_task_it_no_longer_owns(alembic_runner, session):
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k1", {})
    session.commit()

    zombie = claim.claim_next(session, "w1")
    zombie.lease_until = _past()
    session.commit()
    assert reaper.reap_expired(session) == 1
    session.commit()

    from app.db import SessionLocal

    with SessionLocal() as other:
        fresh = claim.claim_next(other, "w2")
        assert fresh is not None
        other.commit()

    assert claim.renew_lease(session, zombie, lease_seconds=300) is False


# --------------------------------------------------------------------------
# worker loop skeleton (Task 7 plugs the orchestrator in as the handler)
# --------------------------------------------------------------------------


def test_worker_succeeds_on_a_clean_handler(alembic_runner, session):
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k1", {})
    session.commit()

    def handler(s, task):
        return f"result:{task.id}"

    assert worker.process_one(session, "w1", handler) is True

    from app.db import SessionLocal

    with SessionLocal() as s:
        row = s.query(Task).one()
        assert row.status == "succeeded"
        assert row.result_ref == f"result:{row.id}"
        assert row.worker_id is None


def test_worker_retries_a_raising_handler(alembic_runner, session):
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k1", {})
    session.commit()

    def handler(s, task):
        raise RuntimeError("model exploded")

    assert worker.process_one(session, "w1", handler) is True

    from app.db import SessionLocal

    with SessionLocal() as s:
        row = s.query(Task).one()
        assert row.status == "retrying"
        assert row.attempts == 1
        assert "model exploded" in row.error
        assert row.lease_until > _now() + timedelta(seconds=20)


def test_worker_returns_false_when_nothing_is_claimable(alembic_runner, session):
    alembic_runner.upgrade("head")

    def handler(s, task):  # pragma: no cover - must not run
        raise AssertionError("handler must not run")

    assert worker.process_one(session, "w1", handler) is False
