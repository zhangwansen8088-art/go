"""Worker loop body: claim one task, run it, finish it.

This module owns the transaction boundaries and the crash contract; what a
task *does* is a handler. The default handler is the real orchestrator
(``app.super_agent.orchestrator``), dispatched by ``task.task_type``; tests
can still pass their own handler.

Transaction shape per task:

1. ``claim_next`` takes the row and the event's "work has begun" transition
   (``orchestrator.mark_started``, ``received`` → ``analyzing``) is written
   **in the same transaction**, which is then committed immediately. The
   claim must be durable: if the process is killed while the handler runs,
   the row stays ``processing`` with a lease and the reaper brings it back
   (design §6.5). Putting the event transition here, not in the handler, is
   what keeps an event ``analyzing`` while its task is ``retrying``: the
   handler's rollback must not undo it (design §7, rule 1).
2. The handler runs. It may write workflow results; it must not commit.
3. On success ``finish.succeed``; on failure the handler's partial writes are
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
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.task import Task
from app.super_agent import orchestrator
from app.tasks import claim, finish

logger = logging.getLogger(__name__)

#: What a handler returns: an opaque result pointer to store on the task.
Handler = Callable[[Session, Task], "str | None"]


def run_task(session: Session, task: Task) -> str | None:
    """The default handler: dispatch the task through the orchestrator."""
    return orchestrator.run(session, task).result_ref


def process_one(
    session: Session, worker_id: str, handler: Handler | None = None
) -> bool:
    """Claim and run at most one task; ``True`` if one was handled.

    Returns ``False`` only when nothing was claimable. A task whose handler
    raises is still "handled" (it was failed, parked for a rate limit, or
    scheduled for retry), so the caller can keep looping either way.
    """
    handler = run_task if handler is None else handler

    task = claim.claim_next(session, worker_id)
    if task is None:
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


def _record_failure(
    session: Session, task: Task, task_id: int, exc: Exception
) -> None:
    """Classify ``exc`` by its data attributes and record the outcome.

    Order of checks is *semantic*, not a subclass contract: ``rate_limited``
    is a distinct flag because a 429 carries ``retryable=False`` too and must
    not be treated as a permanent task error.
    """
    if getattr(exc, "rate_limited", False):
        retry_after = float(getattr(exc, "retry_after", 0.0) or 0.0)
        until = datetime.now(timezone.utc) + timedelta(seconds=max(retry_after, 0.0))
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
    if landed == "failed":
        orchestrator.on_failure(session, task)
