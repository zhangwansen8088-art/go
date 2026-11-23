"""Worker loop body: claim one task, run it, finish it.

This module owns the transaction boundaries and the crash contract; what a
task *does* is a handler. The default handler is the real orchestrator
(``app.super_agent.orchestrator``), dispatched by ``task.task_type``; tests
can still pass their own handler.

Transaction shape per task:

1. **Find a task.** The queue is read first, but a queue message is only a
   hint: it can be redelivered, or arrive after another worker already took
   the row. Ownership always comes from the database — ``claim_by_id`` for a
   hinted id, and ``claim_next`` as the fallback when the queue read times
   out. The fallback is not optional: the reaper returns a crashed task to
   ``retrying`` **without re-queueing it**, so a pure queue consumer would
   never see those rows again.
2. ``claim_next``/``claim_by_id`` takes the row and the event's "work has
   begun" transition (``orchestrator.mark_started``, ``received`` →
   ``analyzing``) is written **in the same transaction**, which is then
   committed immediately. The claim must be durable: if the process is
   killed while the handler runs, the row stays ``processing`` with a lease
   and the reaper brings it back (design §6.5). Putting the event transition
   here, not in the handler, is what keeps an event ``analyzing`` while its
   task is ``retrying``: the handler's rollback must not undo it (design §7,
   rule 1).
3. The handler runs. It may write workflow results; it must not commit.
4. On success ``finish.succeed``; on failure the handler's partial writes are
   rolled back first, then the failure is recorded. One commit at the end
   makes "results + terminal status" (or "no results + retry") atomic.

Failure classification is **data-driven**, never by exception class or catch
order: every gateway exception carries ``retryable`` / ``rate_limited``
attributes. ``RateLimited`` is special — it is not a task failure, so it goes
through ``finish.rate_limit`` and never burns an attempt. An exception that
forgets the flags falls back to the safe retryable default.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.model_gateway import MAX_RETRY_AFTER
from app.models.task import Task
from app.queue import DEFAULT_CONSUME_TIMEOUT_SECONDS
from app.super_agent import orchestrator
from app.tasks import claim, finish

logger = logging.getLogger(__name__)


class Queue(Protocol):
    """What the worker needs from a queue: one blocking read."""

    def consume(self, timeout_seconds: float) -> int | None: ...


#: A 429 must actually pause, even when the provider sends nothing usable.
#: Without a floor a missing/zero ``retry_after`` makes the task claimable
#: immediately and the loop hammers the provider.
MIN_BACKOFF_SECONDS = 5.0

#: What a handler returns: an opaque result pointer to store on the task.
Handler = Callable[[Session, Task], "str | None"]


def run_task(session: Session, task: Task) -> str | None:
    """The default handler: dispatch the task through the orchestrator."""
    return orchestrator.run(session, task).result_ref


def _claim_one(
    session: Session,
    worker_id: str,
    queue: Queue | None,
    timeout_seconds: float,
) -> Task | None:
    """Obtain one task: queue hint first, database poll as the fallback."""
    if queue is None:
        return claim.claim_next(session, worker_id)

    while True:
        try:
            task_id = queue.consume(timeout_seconds)
        except Exception as exc:  # Redis down, bad payload, …
            # The fallback exists precisely for a queue that cannot be read.
            # A degraded mode that only engaged on the happy-path timeout
            # would leave every task unclaimed during a Redis outage, so any
            # read failure degrades to the database poll instead of raising.
            # Only the exception class is logged: connection strings can
            # carry credentials.
            logger.warning(
                "queue read failed (%s); falling back to the database poll",
                type(exc).__name__,
            )
            return claim.claim_next(session, worker_id)
        if task_id is None:
            # Nothing arrived in time. Rows the reaper returned to
            # ``retrying`` are never re-queued, so this poll is what keeps
            # them alive; it also drains anything published by a relay that
            # never reached Redis.
            return claim.claim_next(session, worker_id)

        task = claim.claim_by_id(session, task_id, worker_id)
        if task is not None:
            return task

        # Stale hint: the id was delivered twice, or another worker already
        # took it. The conditional UPDATE wrote nothing, so end the read
        # transaction before blocking on the queue again.
        session.rollback()


def process_one(
    session: Session,
    worker_id: str,
    handler: Handler | None = None,
    queue: Queue | None = None,
    *,
    timeout_seconds: float = DEFAULT_CONSUME_TIMEOUT_SECONDS,
) -> bool:
    """Claim and run at most one task; ``True`` if one was handled.

    With ``queue`` set, a task id is read from the queue first and claimed by
    id; a read timeout — or any queue read failure — falls back to
    ``claim_next`` so database-only work is still drained. Without a queue the
    database is polled directly (the pre-queue behaviour, kept for callers and
    tests).

    **Session contract.** ``process_one`` owns the session's transaction: it
    commits the claim, rolls back a failed handler, and rolls back when there
    is no work. A session that already has a transaction therefore cannot be
    accepted — committing or rolling it back would silently swallow the
    caller's in-flight work — so that is a ``RuntimeError``, mirroring
    ``relay.run_once``. Give it a fresh, worker-dedicated session.

    Returns ``False`` only when nothing was claimable. A task whose handler
    raises is still "handled" (it was failed, parked for a rate limit, or
    scheduled for retry), so the caller can keep looping either way.
    """
    if session.in_transaction():
        raise RuntimeError(
            "worker.process_one() owns the session's transaction (it commits "
            "and rolls back on it), so it refuses a session with an active "
            "transaction: commit or roll back first, or pass a fresh "
            "worker-dedicated session (e.g. SessionLocal())."
        )

    handler = run_task if handler is None else handler

    task = _claim_one(session, worker_id, queue, timeout_seconds)
    if task is None:
        # The poll opened a read transaction even though it found nothing.
        # End it before returning: a worker loop reusing this session goes
        # straight back into the queue read, and must not block on Redis
        # while holding an idle transaction and its pooled connection.
        session.rollback()
        return False

    # Make the ownership *and* the analysis-started transition durable before
    # doing any work (see module docstring).
    task_id = task.id
    orchestrator.mark_started(session, task)
    session.commit()

    try:
        result_ref = handler(session, task)
    except Exception as exc:  # the handler's failure is the task's failure
        # Discard whatever partial work the handler wrote before dying: it
        # must not be committed alongside the retry marker.
        session.rollback()
        _record_failure(session, task, task_id, exc)
        session.commit()
        return True

    if not finish.succeed(session, task, result_ref):
        # Lease expired and another worker took over; discard our results
        # rather than mixing them into the new owner's attempt.
        logger.warning(
            "task %s was re-claimed by another worker; discarding this "
            "worker's result",
            task_id,
        )
        session.rollback()
        return True

    session.commit()
    return True


def _retry_after_seconds(exc: Exception) -> float:
    """A usable wait from whatever a 429-shaped exception carries.

    Must never raise: a non-numeric ``retry_after`` would otherwise turn a
    handled 429 into an unhandled worker crash. Every wait is clamped to
    ``[MIN_BACKOFF_SECONDS, MAX_RETRY_AFTER]`` so a missing, zero or ``inf``
    value cannot produce a tight 429 loop.
    """
    raw = getattr(exc, "retry_after", None)
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return MIN_BACKOFF_SECONDS
    if seconds != seconds:  # NaN
        return MIN_BACKOFF_SECONDS
    return min(max(seconds, MIN_BACKOFF_SECONDS), MAX_RETRY_AFTER)


def _record_failure(
    session: Session, task: Task, task_id: int, exc: Exception
) -> None:
    """Classify ``exc`` by its data attributes and record the outcome.

    Order of checks is *semantic*, not a subclass contract: ``rate_limited``
    is a distinct flag because a 429 carries ``retryable=False`` too and must
    not be treated as a permanent task error.
    """
    if getattr(exc, "rate_limited", False):
        # The deadline is a database-clock expression: claim_next compares
        # lease_until against DB now(), so an app-clock deadline would shift
        # the real wait by any clock skew between the two hosts.
        until = func.now() + timedelta(seconds=_retry_after_seconds(exc))
        if not finish.rate_limit(session, task, until):
            logger.warning(
                "task %s was re-claimed by another worker; not recording a "
                "rate-limit wait for it",
                task_id,
            )
        return

    message = f"{type(exc).__name__}: {exc}"
    retryable = getattr(exc, "retryable", True)
    if not finish.fail(session, task, message, retryable):
        logger.warning(
            "task %s was re-claimed by another worker; not recording a "
            "failure for it",
            task_id,
        )
        return

    # A retryable failure normally lands in ``retrying``; only the attempt
    # that exhausts the budget (or a non-retryable error) reaches ``failed``.
    # Read the landed status rather than re-deriving it, so this stays in
    # lock-step with ``finish.fail``'s rules.
    landed = session.execute(
        select(Task.status).where(Task.id == task_id)
    ).scalar_one()
    # A failed task is otherwise invisible: ``tasks.error`` is the only record
    # of it and no router exposes tasks, so ``docker compose logs worker``
    # would show nothing for a permanently stuck ``reply_generation`` or
    # ``memory_proposal``. Log the classification outcome here. Only the
    # exception *class* is named — never its message, the task payload or any
    # model content — so this line is safe to emit unconditionally.
    logger.warning(
        "task %s (%s) failed with %s; status=%s",
        task_id,
        task.task_type,
        type(exc).__name__,
        landed,
    )
    if landed == "failed":
        orchestrator.on_failure(session, task)
