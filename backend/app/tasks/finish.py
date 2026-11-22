"""Finish a claimed task: success is terminal, failure either retries or ends.

Both functions are **fenced** on ``status = 'processing'`` *and*
``worker_id = <the owner we think we are>``. That fence is what stops a
zombie worker — one whose lease expired and whose task another worker has
already re-claimed — from overwriting the new owner's state. A fenced UPDATE
affects zero rows and this module reports ``False``; the caller must treat
that as "someone else owns this task now" and leave it alone.

Retry semantics (design §6.7): ``retryable=True`` returns the task to
``retrying`` **only while attempts remain**. Once ``attempts >=
max_attempts`` the same call produces ``failed`` — the task is never allowed
to exceed its budget. ``retryable=False`` fails immediately.

Retry backoff is expressed through ``lease_until``, exactly as the claim
query expects: the retrying row is invisible until its lease elapses. The
three tiers are the design's 30 s / 2 min / 10 min.

Neither function commits: they join the caller's transaction, which the
worker (or the workflow) owns.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, text, update
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ClauseElement

from app.models.task import Task
from app.tasks.claim import claimed_owner

#: Caps ``task.error`` so a pathological exception string cannot bloat the
#: table. Same bound the relay uses for ``last_error``.
MAX_ERROR_CHARS = 2000

#: attempt number → backoff seconds; attempts beyond the last tier wait the
#: last tier.
_BACKOFF_TIERS: tuple[tuple[int, int], ...] = ((1, 30), (2, 120))
_BACKOFF_CAP_SECONDS = 600


def backoff_seconds(attempts: int) -> int:
    """How long a retrying task waits after its ``attempts``-th failure."""
    for attempt, seconds in _BACKOFF_TIERS:
        if attempts <= attempt:
            return seconds
    return _BACKOFF_CAP_SECONDS


def _trim(error: str) -> str:
    return str(error)[:MAX_ERROR_CHARS]


def succeed(session: Session, task: Task, result_ref: str | None) -> bool:
    """Mark a processing task succeeded; ``False`` if we no longer own it.

    Clears ``worker_id`` and ``lease_until`` so the task can never be claimed
    again, stamps ``finished_at``, and drops any stale ``error`` from an
    earlier attempt. ``result_ref`` is the opaque pointer the workflow wants
    to keep (e.g. ``event_analysis:<id>``).
    """
    stmt = (
        update(Task)
        .where(
            Task.id == task.id,
            Task.status == "processing",
            Task.worker_id == claimed_owner(task),
        )
        .values(
            status="succeeded",
            result_ref=result_ref,
            worker_id=None,
            lease_until=None,
            rate_limited_until=None,
            error=None,
            finished_at=func.now(),
        )
        .returning(Task.id)
        .execution_options(synchronize_session=False)
    )
    return session.execute(stmt).scalar_one_or_none() is not None


def fail(
    session: Session, task: Task, error: str, retryable: bool
) -> bool:
    """Record a failure; ``False`` if we no longer own the task.

    ``retryable`` and remaining attempts decide the outcome:

    * ``retryable=False`` → ``failed`` immediately;
    * ``retryable=True`` and ``attempts < max_attempts`` → ``retrying`` with
      a backoff lease (30 s / 2 min / 10 min by attempt);
    * ``retryable=True`` and ``attempts >= max_attempts`` → ``failed``.

    ``attempts`` is not touched here: the claim that ran this attempt already
    counted it.
    """
    if retryable and task.attempts < task.max_attempts:
        # ``task.attempts`` is the attempt that just failed (the claim
        # incremented it), so this is its backoff tier.
        wait = backoff_seconds(task.attempts)
        values = {
            "status": "retrying",
            "worker_id": None,
            "lease_until": func.now() + text("make_interval(secs => :backoff)"),
            "error": _trim(error),
            "finished_at": None,
        }
        stmt = (
            update(Task)
            .where(
                Task.id == task.id,
                Task.status == "processing",
                Task.worker_id == claimed_owner(task),
            )
            .values(**values)
            .returning(Task.id)
            .execution_options(synchronize_session=False)
        )
        return (
            session.execute(stmt, {"backoff": float(wait)}).scalar_one_or_none()
            is not None
        )

    stmt = (
        update(Task)
        .where(
            Task.id == task.id,
            Task.status == "processing",
            Task.worker_id == claimed_owner(task),
        )
        .values(
            status="failed",
            worker_id=None,
            lease_until=None,
            error=_trim(error),
            finished_at=func.now(),
        )
        .returning(Task.id)
        .execution_options(synchronize_session=False)
    )
    return session.execute(stmt).scalar_one_or_none() is not None


#: Written to ``error`` for a rate-limit wait. It is *not* a task failure.
RATE_LIMIT_ERROR = "model provider rate limited"


def rate_limit(
    session: Session, task: Task, until: datetime | ClauseElement
) -> bool:
    """Park ``task`` until ``until`` because the model supplier said 429.

    A rate limit is **not a task failure** (design §6.7): this path must not
    call :func:`fail`. It leaves the retry budget untouched — and refunds the
    attempt the claim already charged, because a claim that immediately hits
    a 429 did no task work at all; without the refund a long 429 window walks
    ``attempts`` up to ``max_attempts`` one cycle at a time. It returns the
    task to the claimable state by (re)using ``lease_until`` as the wait,
    exactly the mechanism retry backoff uses. ``rate_limited_until`` records
    why the wait exists. The caller sets the event's status; this is only the
    task row.

    ``until`` should be a **database-clock** instant (e.g.
    ``func.now() + timedelta(seconds=n)``): ``claim_next`` fences on the same
    clock, so an app-clock deadline would shift the real wait by the skew.

    Fenced on ``processing`` + owner like the rest of this module, and does
    not commit: the worker owns the transaction.
    """
    stmt = (
        update(Task)
        .where(
            Task.id == task.id,
            Task.status == "processing",
            Task.worker_id == claimed_owner(task),
        )
        .values(
            status="retrying",
            worker_id=None,
            lease_until=until,
            rate_limited_until=until,
            attempts=func.greatest(Task.attempts - 1, 0),
            error=RATE_LIMIT_ERROR,
            finished_at=None,
        )
        .returning(Task.id)
        .execution_options(synchronize_session=False)
    )
    return session.execute(stmt).scalar_one_or_none() is not None
