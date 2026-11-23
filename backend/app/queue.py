"""Concrete task queue over Redis.

The relay publishes task ids; the worker consumes them. Both sides only need
the two methods below, which is exactly the duck-typed contract
``app.relay.Queue`` already assumes:

* ``publish(task_id)`` either returns or raises. A raise is the relay's signal
  to record ``attempts``/``last_error`` on the outbox row, so this method must
  never swallow a connection error.
* ``consume(timeout_seconds)`` blocks for up to that long and returns a task
  id, or ``None`` on timeout.

Redis lists give us both cheaply: ``LPUSH`` on publish, ``BRPOP`` on consume
(FIFO). At-least-once is the whole guarantee — the relay may publish an id
twice (crash between publish and commit), and Redis itself never removes a
message from a crashed consumer, it simply was never popped. Workers must
therefore treat every id as a hint and re-claim it through
``claim.claim_by_id``; the database row is the authority.

A message is only a string on the wire. Tasks carry no payload here — the row
is the source of truth — so nothing sensitive ever touches the queue.
"""

from __future__ import annotations

import math
from typing import Any

#: Relay and worker must agree on this; both take it as a constructor default.
DEFAULT_QUEUE_NAME = "super-agent:tasks"

#: One blocking read's budget. Long enough to save a busy-poll, short enough
#: that the worker notices new database-only work (a reaped row) promptly
#: through the poll fallback.
DEFAULT_CONSUME_TIMEOUT_SECONDS = 5.0


class RedisQueue:
    """A FIFO task-id queue backed by a Redis list.

    ``client`` is injectable so the wire format (``int`` -> ``str``) and the
    blocking read can be unit-tested without a live Redis; production callers
    should use ``from_settings()`` or pass ``url``.
    """

    def __init__(
        self,
        url: str | None = None,
        name: str = DEFAULT_QUEUE_NAME,
        client: Any | None = None,
    ) -> None:
        if client is None:
            if url is None:
                raise ValueError("RedisQueue needs either url or client")
            # Imported lazily so importing this module never opens a socket.
            import redis

            client = redis.Redis.from_url(url)
        self._client = client
        self._name = name

    @classmethod
    def from_settings(cls, name: str = DEFAULT_QUEUE_NAME) -> "RedisQueue":
        """Build the queue from ``settings.redis_url``."""
        from app.config import settings

        return cls(url=settings.redis_url, name=name)

    def ping(self) -> None:
        """Check the server answers. Raises if Redis is unreachable.

        Used by the process entrypoints (``app.worker_main``,
        ``app.relay_main``) to decide whether to start against the queue or
        fall back to the database poll. It deliberately returns nothing and
        lets connection errors propagate, like ``publish``.
        """
        self._client.ping()

    def publish(self, task_id: int) -> None:
        """Enqueue ``task_id``. Raises if Redis is unreachable (by design)."""
        self._client.lpush(self._name, str(int(task_id)))

    def consume(self, timeout_seconds: float) -> int | None:
        """Pop the oldest task id, blocking up to ``timeout_seconds``.

        Returns ``None`` on timeout so the worker can fall back to polling
        the database for work that never reached the queue (a row returned
        to ``retrying`` by the reaper is never re-published).
        """
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be > 0")
        # Redis blocking timeouts are whole seconds; ``0`` means "block
        # forever", which must never be reachable from a finite budget.
        seconds = max(1, math.ceil(timeout_seconds))
        item = self._client.brpop(self._name, timeout=seconds)
        if item is None:
            return None
        _key, raw = item
        return int(raw)
