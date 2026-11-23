"""Atomic task claiming and lease renewal (design §6.4).

A worker claims work with a **single conditional UPDATE ... RETURNING**,
never a read-then-write. The row is selected inside the same statement with
``FOR UPDATE SKIP LOCKED``, so two workers racing for one row produce exactly
one winner; the loser's subquery sees no free row and the UPDATE affects zero
rows, which this module reports as ``None``. Read-then-write would let both
workers read the same ``queued`` row and both believe they own it.

Visibility rules that fall out of the state machine:

* only ``queued`` / ``retrying`` rows are candidates — terminal rows
  (``succeeded`` / ``failed`` / ``cancelled``) are never claimable, and an
  expired ``processing`` row is not claimable either: the reaper
  (``app.tasks.reaper``) is what turns a crashed worker's lease back into a
  ``retrying`` row. Claiming a ``processing`` row directly would race the
  reaper's ownership decision;
* a row with a future ``lease_until`` is hidden. That is deliberate: retry
  retry backoff (``finish.fail``) and supplier rate limits are expressed by
  pushing the lease into the future, so the queue skips the row until it
  expires.

``claim_by_id`` is the same conditional UPDATE aimed at one already-known id.
It is what turns a queue message into ownership: the message is only a hint —
the queue may redeliver an id, or deliver one another worker already took — so
the database row, not the message, decides who runs the task.

``claim_next``, ``claim_by_id`` and ``renew_lease`` do not commit: like
``create_task`` they join the caller's transaction, and the caller owns
durability. The worker loop (``app.worker``) commits the claim before running
the handler so a process crash leaves a ``processing`` row for the lease
reaper to recover.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.task import Task

#: The lease the claim grants. Design §6.4: five minutes, renewed by long
#: handlers.
DEFAULT_LEASE_SECONDS = 300

# One statement; read-then-write is the bug this module exists to prevent.
_CLAIM_SQL = text(
    """
    UPDATE tasks
    SET status = 'processing',
        worker_id = :worker_id,
        lease_until = now() + make_interval(secs => :lease_seconds),
        started_at = coalesce(started_at, now()),
        attempts = attempts + 1
    WHERE id = (
        SELECT id FROM tasks
        WHERE status IN ('queued', 'retrying')
          AND (lease_until IS NULL OR lease_until < now())
        ORDER BY id
        LIMIT 1
        FOR UPDATE SKIP LOCKED
    )
    RETURNING id
    """
)


def _check_lease(lease_seconds: int | float) -> None:
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be > 0")


def claimed_owner(task: Task) -> str | None:
    """The worker that claimed ``task``, as recorded by ``claim_next``.

    Falls back to the mapped ``worker_id`` for callers that did not obtain the
    task from ``claim_next``. This must *not* be replaced by a bare
    ``task.worker_id`` read in the fence queries: a commit expires mapped
    attributes, and after a task has been reaped and re-claimed elsewhere a
    reloaded ``worker_id`` names the new owner — which would make a zombie
    worker's write look legitimate.
    """
    owner = getattr(task, "claimed_by", None)
    if owner is not None:
        return owner
    return task.worker_id


def claim_next(
    session: Session, worker_id: str, lease_seconds: int = DEFAULT_LEASE_SECONDS
) -> Task | None:
    """Claim the oldest claimable task for ``worker_id``, or return ``None``.

    Returns ``None`` when no row was affected — empty queue, every remaining
    row leased or backing off, or another worker won the race. There is no
    retry here by design (§6.4: "影响行数为 0 就是没抢到，直接放弃").

    On success the task is ``processing``, owned by ``worker_id``, with
    ``attempts`` incremented and ``lease_until`` five minutes out (database
    clock). The caller owns the commit.
    """
    _check_lease(lease_seconds)

    row = session.execute(
        _CLAIM_SQL,
        {"worker_id": worker_id, "lease_seconds": float(lease_seconds)},
    ).one_or_none()
    if row is None:
        return None

    # Read back through the ORM in the same transaction. populate_existing
    # refreshes a stale instance the caller may already hold, so callers never
    # see pre-claim values.
    task = session.get(Task, row.id, populate_existing=True)
    if task is None:  # pragma: no cover - the UPDATE holds the row lock
        return None
    # Remember who won the claim on the instance itself. ``worker_id`` is a
    # mapped attribute, so a later ``session.commit()`` expires it and a read
    # could reload a *new* owner's value after this task was reaped and
    # re-claimed. ``claimed_by`` is a plain instance attribute: it survives
    # expiration and is what ``finish``/``renew_lease`` fence on.
    task.claimed_by = worker_id
    return task


# Same discipline as ``_CLAIM_SQL``, aimed at one id instead of "the oldest".
# A queue message names the id, so no ``SELECT ... FOR UPDATE`` subquery is
# needed: the UPDATE on the primary key is itself atomic and takes the row
# lock, and a racing claim simply updates zero rows. The predicates are
# deliberately identical so queue and poll share one set of visibility rules
# (terminal rows, live leases and retry backoff all stay unclaimable).
_CLAIM_BY_ID_SQL = text(
    """
    UPDATE tasks
    SET status = 'processing',
        worker_id = :worker_id,
        lease_until = now() + make_interval(secs => :lease_seconds),
        started_at = coalesce(started_at, now()),
        attempts = attempts + 1
    WHERE id = :task_id
      AND status IN ('queued', 'retrying')
      AND (lease_until IS NULL OR lease_until < now())
    """
)


def claim_by_id(
    session: Session,
    task_id: int,
    worker_id: str,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> Task | None:
    """Claim exactly ``task_id`` for ``worker_id``, or return ``None``.

    The queue-delivered counterpart of ``claim_next``. A queue message is a
    hint, not authority: the same id can be delivered twice, or delivered
    after another worker already claimed it. Only this conditional UPDATE can
    hand out ownership, and when it affects zero rows (already claimed,
    terminal, or still backing off) this returns ``None`` so the caller can
    skip the message.

    On success the task is ``processing``, owned by ``worker_id``, with
    ``attempts`` incremented and ``lease_until`` five minutes out (database
    clock). The caller owns the commit.
    """
    _check_lease(lease_seconds)

    result = session.execute(
        _CLAIM_BY_ID_SQL,
        {
            "task_id": task_id,
            "worker_id": worker_id,
            "lease_seconds": float(lease_seconds),
        },
    )
    if result.rowcount == 0:
        return None

    # Same read-back and instance marker as ``claim_next``: populate_existing
    # refreshes a stale instance, and ``claimed_by`` is the plain attribute
    # the fence queries use after a commit expires mapped attributes.
    task = session.get(Task, task_id, populate_existing=True)
    if task is None:  # pragma: no cover - the UPDATE holds the row lock
        return None
    task.claimed_by = worker_id
    return task


_LEASE_SQL = text(
    """
    UPDATE tasks
    SET lease_until = now() + make_interval(secs => :lease_seconds)
    WHERE id = :task_id
      AND status = 'processing'
      AND worker_id = :worker_id
    RETURNING lease_until
    """
)


def renew_lease(
    session: Session, task: Task, lease_seconds: int = DEFAULT_LEASE_SECONDS
) -> bool:
    """Extend a task's lease; ``False`` if this worker no longer owns it.

    A handler that may run longer than the lease must call this (a heartbeat),
    otherwise the reaper can hand the task to a second worker. The fenced
    ``WHERE`` is what makes the heartbeat safe: once the lease has expired and
    another worker re-claimed the row, ``worker_id`` is no longer ours and the
    renewal affects zero rows. Renewing *before* the reaper runs is likewise
    safe — the reaper only matches rows whose lease is still in the past.

    Does not commit; the caller owns the transaction.
    """
    _check_lease(lease_seconds)

    lease_until = session.execute(
        _LEASE_SQL,
        {
            "task_id": task.id,
            "worker_id": claimed_owner(task),
            "lease_seconds": float(lease_seconds),
        },
    ).scalar_one_or_none()
    if lease_until is None:
        return False
    task.lease_until = lease_until
    return True
