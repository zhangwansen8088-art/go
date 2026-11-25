"""Worker process entrypoint: claim and run tasks forever.

``app.worker.process_one`` is one unit of work and owns the session's
transaction (see its module docstring). This loop supplies the three things it
needs in production:

* **A fresh, worker-dedicated session per iteration.** ``process_one``
  commits and rolls back the session it is given, so a session must never
  carry unrelated work; the loop must not reuse one across iterations for the
  same reason the contract exists.
* **A Redis queue.** ``RedisQueue.from_settings()`` reads
  ``settings.redis_url`` and the shared ``super-agent:tasks`` list name. A
  queue message is only a hint: ``process_one`` re-claims the id against the
  database and falls back to ``claim.claim_next`` whenever the queue is empty
  or unreadable.
* **A stable ``worker_id``.** The claim/finish fences compare it, so it must
  identify this process for its whole lifetime.

Degradation contract: if Redis is unreachable at *startup*, the worker logs it
and runs on the database poll (``queue=None``); it retries the connection
periodically. If Redis dies *later*, ``process_one`` already degrades every
read failure to the same poll. The idle sleep below is what keeps either case
from becoming a tight loop: a failed queue read returns in microseconds, so
without it the loop would hammer Redis and the database several times a second.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import time

from app.db import SessionLocal
from app.queue import RedisQueue
from app.worker import process_one

logger = logging.getLogger(__name__)

#: Pause after an iteration that found no work. Bounds log volume and load
#: while Redis is down (one failed read is immediate) and costs at most this
#: long of latency after an empty queue.
DEFAULT_IDLE_SECONDS = 1.0

#: How often a worker that started without Redis checks for it again. Tasks
#: are processed from the database poll either way — the queue only saves
#: latency — so this never blocks work.
DEFAULT_RECONNECT_SECONDS = 30.0


def _positive_float(var: str, default: float) -> float:
    """Read a positive number from the environment, falling back on garbage."""
    raw = os.environ.get(var)
    try:
        value = float(raw) if raw is not None else default
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _worker_id() -> str:
    """Stable per-process identity for the claim/lease fences."""
    explicit = os.environ.get("WORKER_ID", "").strip()
    if explicit:
        return explicit
    return f"worker-{socket.gethostname()}-{os.getpid()}"


def _connect_queue() -> RedisQueue | None:
    """Build the queue and probe it; ``None`` means "database poll only".

    Construction alone opens no socket, so the probe is explicit. Only the
    exception class is logged — a URL can carry credentials.
    """
    try:
        queue = RedisQueue.from_settings()
        queue.ping()
    except Exception as exc:
        logger.warning(
            "redis unreachable at startup (%s); running on the database poll",
            type(exc).__name__,
        )
        return None
    return queue


def _raise_keyboard_interrupt(signum: int, frame: object) -> None:
    """Turn SIGTERM into the same path Ctrl-C takes.

    ``docker stop`` sends SIGTERM, whose default action kills the process
    mid-iteration without running the ``except KeyboardInterrupt`` branch.
    ``process_one`` owns and rolls back its transaction either way, but an
    operator expects the "stopped" line.
    """
    raise KeyboardInterrupt


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # A request URL can carry a secret in its path or query (the Telegram bot
    # token does), so the HTTP client loggers stay quiet below WARNING.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
    idle = _positive_float("WORKER_IDLE_SECONDS", DEFAULT_IDLE_SECONDS)
    reconnect_every = _positive_float(
        "WORKER_RECONNECT_SECONDS", DEFAULT_RECONNECT_SECONDS
    )
    worker_id = _worker_id()
    queue = _connect_queue()
    next_connect = time.monotonic() + reconnect_every
    logger.info(
        "worker %s started (%s)",
        worker_id,
        "redis queue" if queue is not None else "database poll only",
    )

    try:
        while True:
            handled = False
            # Fresh session per iteration: process_one owns its transaction,
            # so nothing else may be pending on it.
            with SessionLocal() as session:
                try:
                    handled = process_one(session, worker_id, queue=queue)
                except Exception:  # never let one bad iteration kill the loop
                    logger.exception("worker iteration failed; continuing")

            if not handled:
                time.sleep(idle)

            if queue is None and time.monotonic() >= next_connect:
                queue = _connect_queue()
                if queue is not None:
                    logger.info(
                        "redis reachable; switching from the database poll to "
                        "the queue"
                    )
                next_connect = time.monotonic() + reconnect_every
    except KeyboardInterrupt:  # a SIGTERM handler raises this (see above)
        logger.info("worker %s stopped", worker_id)


if __name__ == "__main__":
    main()
