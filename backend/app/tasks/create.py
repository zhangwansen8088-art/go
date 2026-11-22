"""Atomic task creation: the task row and its outbox row, or nothing.

``create_task`` is idempotent on ``tasks.idempotency_key``. The UNIQUE index
is the foundation of duplicate prevention; this module only makes the
observable behaviour match it:

* the first caller for a key gets a task plus its outbox row;
* a repeated or concurrent caller gets the *existing* task back — never an
  IntegrityError, never a duplicate;
* if the task row exists, the outbox row exists too (same atomic unit).

Transaction note (deliberate, vs. the brief's sketch): we use a SAVEPOINT
(``session.begin_nested``), **not** ``session.begin()`` + ``session.rollback``.
``session.begin()`` raises when a transaction is already open — the normal
case inside a request that has just inserted events — and a top-level
``rollback`` on a key collision would erase that caller's not-yet-committed
work. A SAVEPOINT confines the collision to itself and leaves the caller's
transaction, and the session, fully usable. The caller owns the commit, so
task creation joins the surrounding business transaction (design §6.2).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.task import Outbox, Task


def _existing(session: Session, key: str) -> Task | None:
    return session.execute(
        select(Task).where(Task.idempotency_key == key)
    ).scalar_one_or_none()


def create_task(
    session: Session, task_type: str, key: str, payload: dict[str, Any]
) -> Task:
    """Create ``key``'s task, or return the one already there.

    Must not raise on a duplicate key and must not leave ``session`` unusable
    afterwards. Does not commit; the caller's transaction owns durability.
    """
    existing = _existing(session, key)
    if existing is not None:
        return existing

    try:
        with session.begin_nested():
            task = Task(task_type=task_type, idempotency_key=key, payload=payload)
            session.add(task)
            session.flush()  # assign task.id; may raise on a lost unique race
            session.add(Outbox(task_id=task.id))
            session.flush()
    except IntegrityError:
        # Another transaction committed the same key between our SELECT and
        # flush. The savepoint rolled back cleanly; read the winner back.
        existing = _existing(session, key)
        if existing is None:  # pragma: no cover - only if the constraint vanished
            raise
        return existing

    return task
