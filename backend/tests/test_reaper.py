"""Task 5: lease reaper — a crashed worker's task must come back.

Design §6.5: every expired ``processing`` row is returned to ``retrying``, or
to ``failed`` once its attempts are exhausted. The reaper must never touch a
row whose lease is still in the future — that is the row a live worker is
heartbeating — and it must not increment ``attempts``: the claim that
preceded the crash already counted that attempt, so incrementing here would
count one crash twice.
"""

from datetime import datetime, timedelta, timezone

from app.models.task import Task
from app.tasks import claim, create, reaper


def _past() -> datetime:
    # 60s, not 1s: the test container's clock can lag the host by ~1s, so
    # "one second ago" on the host may still be in the container's future and
    # the lease would read as unexpired.
    return datetime.now(timezone.utc) - timedelta(seconds=60)


def _future(seconds: int = 300) -> datetime:
    return datetime.now(timezone.utc) + timedelta(seconds=seconds)


def _processing(session, *, key: str, attempts: int, max_attempts: int, lease_until):
    task = create.create_task(session, "event_analysis", key, {})
    task.status = "processing"
    task.attempts = attempts
    task.max_attempts = max_attempts
    task.worker_id = "crashed-worker"
    task.lease_until = lease_until
    session.commit()
    return task


def test_expired_lease_returns_task_to_queue(alembic_runner, session):
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k1", {})
    session.commit()

    claimed = claim.claim_next(session, "w1")
    claimed.lease_until = _past()
    session.commit()

    assert reaper.reap_expired(session) == 1
    session.commit()

    assert claimed.status == "retrying"
    assert claimed.worker_id is None
    assert claimed.lease_until is None
    assert claimed.error == "lease expired"
    assert claimed.attempts == 1  # the claim counted it; the reaper does not
    # Immediately claimable again, by a different worker.
    again = claim.claim_next(session, "w2")
    assert again is not None
    assert again.id == claimed.id
    assert again.attempts == 2


def test_reaper_fails_task_after_max_attempts(alembic_runner, session):
    alembic_runner.upgrade("head")
    task = create.create_task(session, "event_analysis", "k1", {})
    task.max_attempts = 1
    task.attempts = 1
    task.status = "processing"
    task.lease_until = _past()
    session.commit()

    assert reaper.reap_expired(session) == 1
    session.commit()

    assert task.status == "failed"
    assert task.worker_id is None
    assert task.lease_until is None
    assert task.finished_at is not None
    # Failed is terminal: never claimable again.
    assert claim.claim_next(session, "w1") is None


def test_reaper_leaves_a_live_lease_alone(alembic_runner, session):
    """A worker that is still heartbeating has a future lease; reaping it
    would let a second worker run the same task."""
    alembic_runner.upgrade("head")
    task = _processing(
        session, key="k1", attempts=1, max_attempts=3, lease_until=_future()
    )

    assert reaper.reap_expired(session) == 0
    session.commit()

    assert task.status == "processing"
    assert task.worker_id == "crashed-worker"
    assert task.lease_until is not None


def test_extended_lease_is_not_reaped(alembic_runner, session):
    """The race the reviewer asks about: lease expires, then the worker renews
    it just before the reaper runs. The renewal must win."""
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k1", {})
    session.commit()

    task = claim.claim_next(session, "w1", lease_seconds=1)
    task.lease_until = _past()  # about to expire / already expired
    session.commit()

    assert claim.renew_lease(session, task, lease_seconds=300) is True
    session.commit()

    assert reaper.reap_expired(session) == 0
    session.commit()
    assert task.status == "processing"
    assert task.lease_until > _future(250)


def test_reaper_ignores_non_processing_statuses(alembic_runner, session):
    alembic_runner.upgrade("head")
    for i, status in enumerate(("queued", "retrying", "succeeded", "failed")):
        task = create.create_task(session, "event_analysis", f"k{i}", {})
        task.status = status
        task.lease_until = _past()
        session.commit()

    assert reaper.reap_expired(session) == 0


def test_reaper_reports_how_many_it_reaped(alembic_runner, session):
    alembic_runner.upgrade("head")
    for i in range(3):
        _processing(
            session, key=f"k{i}", attempts=1, max_attempts=3, lease_until=_past()
        )
    _processing(
        session, key="live", attempts=1, max_attempts=3, lease_until=_future()
    )

    assert reaper.reap_expired(session) == 3


def test_reaped_task_counts_its_attempts_exactly_once(alembic_runner, session):
    """Repeated crash/reap cycles consume one attempt per claim, never two."""
    alembic_runner.upgrade("head")
    create.create_task(session, "event_analysis", "k1", {})
    session.commit()

    for expected_attempts in (1, 2):
        task = claim.claim_next(session, "w1")
        assert task is not None
        assert task.attempts == expected_attempts
        task.lease_until = _past()
        session.commit()
        assert reaper.reap_expired(session) == 1
        session.commit()
        # The reaper itself must not bump the counter.
        assert task.attempts == expected_attempts

    assert session.query(Task).one().attempts == 2
