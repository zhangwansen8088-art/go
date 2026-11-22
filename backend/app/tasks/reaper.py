"""Lease reaper: return a crashed worker's task to the queue (design §6.5).

Without this loop a worker crash leaves its task stuck in ``processing``
forever. Every expired ``processing`` row is moved by one statement to
``retrying`` — or to ``failed`` once the task has exhausted ``max_attempts``
— and the ``CASE`` makes the choice per row in the database, so the reaper
never needs a read-then-write pass.

Two properties the reviewer cares about:

* **A live lease is never reaped.** ``lease_until < now()`` is evaluated when
  the UPDATE runs, atomically. A worker that heartbeats (``claim.renew_lease``)
  pushes the lease into the future, so the row no longer matches. If a renewal
  and the reaper race, the row lock serialises them: the reaper re-evaluates
  after the renewal commits and skips the row, while a renewal that arrives
  after the reaper has already moved the row sees ``status <> 'processing'``
  and affects zero rows.
* **``attempts`` is not incremented here.** The claim that preceded the crash
  already counted that attempt; bumping it again would charge one crash twice
  and burn the task's budget prematurely.

Does not commit: the caller (a periodic job) owns the transaction.
"""

from __future__ import annotations

from sqlalchemy import case, func, update
from sqlalchemy.orm import Session

from app.models.task import Task


def reap_expired(session: Session) -> int:
    """Move every expired ``processing`` task on; return how many changed.

    ``retrying`` rows get a NULL lease and are immediately claimable;
    ``failed`` rows are terminal. ``error`` is only defaulted, never
    overwritten: if the handler recorded a real cause before dying, that is
    more useful than "lease expired".
    """
    exhausted = Task.attempts >= Task.max_attempts

    stmt = (
        update(Task)
        .where(Task.status == "processing", Task.lease_until < func.now())
        .values(
            status=case((exhausted, "failed"), else_="retrying"),
            worker_id=None,
            lease_until=None,
            error=func.coalesce(Task.error, "lease expired"),
            finished_at=case((exhausted, func.now()), else_=None),
        )
        .execution_options(synchronize_session=False)
    )
    return session.execute(stmt).rowcount
