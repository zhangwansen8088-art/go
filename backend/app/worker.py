"""Worker loop body: claim one task, run it, finish it.

This module is deliberately thin. It owns the transaction boundaries and the
crash contract; what a task *does* is a handler the caller supplies. Task 7
plugs the real orchestrator in as that handler.

Transaction shape per task:

1. ``claim_next`` takes the row and **commits immediately**. The claim must be
   durable: if the process is killed while the handler runs, the row stays
   ``processing`` with a lease, and the reaper brings it back after the lease
   expires (design §6.5). Holding the claim uncommitted would instead rely on
   connection teardown and would hide the reaper's whole reason to exist.
2. The handler runs. It may write workflow results; it must not commit.
3. On success ``finish.succeed``; on failure the handler's partial writes are
   rolled back first, then ``finish.fail`` records the error. One commit at
   the end makes "results + terminal status" (or "no results + retry") atomic.

The handler is called as ``handler(session, task) -> result_ref``. Raising is
how a handler reports a retryable failure; a permanent failure can raise and
let ``finish.fail`` decide from ``attempts``/``max_attempts``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from sqlalchemy.orm import Session

from app.models.task import Task
from app.tasks import claim, finish

logger = logging.getLogger(__name__)

#: What a handler returns: an opaque result pointer to store on the task.
Handler = Callable[[Session, Task], "str | None"]


def process_one(session: Session, worker_id: str, handler: Handler) -> bool:
    """Claim and run at most one task; ``True`` if one was handled.

    Returns ``False`` only when nothing was claimable. A task whose handler
    raises is still "handled" (it was failed or scheduled for retry), so the
    caller can keep looping either way.
    """
    task = claim.claim_next(session, worker_id)
    if task is None:
        return False

    # Make the ownership durable before doing any work (see module docstring).
    task_id = task.id
    session.commit()

    try:
        result_ref = handler(session, task)
    except Exception as exc:  # the handler's failure is the task's failure
        # Discard whatever partial work the handler wrote before dying: it
        # must not be committed alongside the retry marker.
        session.rollback()
        message = f"{type(exc).__name__}: {exc}"
        if not finish.fail(session, task, message, retryable=True):
            logger.warning(
                "task %s was re-claimed by another worker; not recording a "
                "failure for it",
                task_id,
            )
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
