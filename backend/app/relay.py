"""Outbox relay: move committed tasks onto the queue, at least once.

The outbox row and the task row are written in the same transaction
(``app.tasks.create``), so "a task exists" always implies "a delivery is
pending". This module drains those pending deliveries:

* rows are claimed with ``SELECT ... FOR UPDATE SKIP LOCKED`` so two relay
  processes can run side by side without publishing the same row twice;
* a successful publish stamps ``sent_at`` and the row is never selected
  again;
* a failed publish records ``attempts`` and ``last_error``, leaves
  ``sent_at`` NULL, and the next round retries it — a Redis outage simply
  lets unsent rows accumulate and the first healthy round drains them;
* after ``MAX_ATTEMPTS`` failures the row is parked: it is no longer
  selected, but it stays in the table (``sent_at IS NULL``,
  ``attempts >= MAX_ATTEMPTS``) so an operator can find it. Parked rows are
  announced twice over: a WARNING naming the row id is logged at the moment
  the cap is reached, and ``stuck_count(session)`` is the queryable form for
  dashboards / alerts.

Queue contract (deliberately minimal): ``queue.publish(task_id)`` either
returns or raises. Anything else — connection object, batching, retry
policy inside Redis — belongs to the queue implementation, not here.

Transaction scope: ``run_once`` owns its transaction and commits it at the
end of every round. That is what releases the row locks (so a crashed or
slow relay cannot block others) and what makes the per-row bookkeeping
durable. Call it with a session dedicated to the relay, not a request
session that still holds uncommitted work.

Delivery is at-least-once, not exactly-once: if the process dies between
``publish`` and ``commit`` the row will be published again. Workers must
therefore be idempotent — which is guaranteed by the task state machine,
not by this relay.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.task import Outbox

logger = logging.getLogger(__name__)

#: Rows claimed per round. Bounded so one slow queue cannot hold an
#: unbounded number of row locks open.
BATCH_SIZE = 100

#: Failed publishes tolerated per row before it is parked for an operator.
MAX_ATTEMPTS = 10

#: Keeps a pathological exception string from bloating the outbox table.
_MAX_ERROR_CHARS = 2000


class Queue(Protocol):
    """What the relay needs from a queue. Redis is one implementation."""

    def publish(self, task_id: int) -> None: ...


def _claim_batch(session: Session) -> list[Outbox]:
    """Lock up to ``BATCH_SIZE`` deliverable rows, skipping rows another
    relay already holds."""
    return list(
        session.execute(
            select(Outbox)
            .where(Outbox.sent_at.is_(None), Outbox.attempts < MAX_ATTEMPTS)
            .order_by(Outbox.id)
            .limit(BATCH_SIZE)
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )


def run_once(session: Session, queue: Queue) -> int:
    """Publish one batch of pending outbox rows; return how many went out.

    Commits its own transaction (see module docstring). A publish failure on
    one row does not stop the rest of the batch.
    """
    rows = _claim_batch(session)
    published = 0

    for row in rows:
        try:
            queue.publish(row.task_id)
        except Exception as exc:  # queue down, connection lost, …
            row.attempts += 1
            row.last_error = f"{type(exc).__name__}: {exc}"[:_MAX_ERROR_CHARS]
            if row.attempts >= MAX_ATTEMPTS:
                # Parked: no longer selected, but still visible in the table
                # and reported by stuck_count().
                logger.warning(
                    "outbox row %s hit retry cap (%d attempts); left unsent "
                    "for an operator: %s",
                    row.id,
                    row.attempts,
                    row.last_error,
                )
            else:
                logger.info(
                    "outbox row %s publish failed (attempt %d/%d): %s",
                    row.id,
                    row.attempts,
                    MAX_ATTEMPTS,
                    row.last_error,
                )
        else:
            row.sent_at = datetime.now(timezone.utc)
            published += 1

    session.commit()
    return published


def stuck_count(session: Session) -> int:
    """How many rows have exhausted their publish retries.

    The queryable counterpart of the retry-cap warning: alert on this being
    non-zero instead of relying on someone reading the logs.
    """
    return session.execute(
        select(func.count())
        .select_from(Outbox)
        .where(Outbox.sent_at.is_(None), Outbox.attempts >= MAX_ATTEMPTS)
    ).scalar_one()
