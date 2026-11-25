"""Relay process entrypoint: drain the outbox forever.

``app.relay.run_once`` owns one round — claim a batch of pending outbox rows
with ``FOR UPDATE SKIP LOCKED``, publish each task id, commit — and refuses a
session that already has an open transaction. This module is the loop around
it, plus the second periodic job design §10 gives the relay: **lease
recovery**. ``app.tasks.reaper.reap_expired`` runs on its own slower cadence
and commits its own transaction; without that loop a crashed worker's task
would stay ``processing`` forever (the reaper module docstring says the
periodic caller is responsible for the transaction, and this is that caller).
A third, slowest job checks whether a daily digest is due
(:mod:`app.digest`); its idempotency key makes repeated checks harmless.

Degradation contract: a Redis outage must not take the relay down, and must
not burn each outbox row's ``MAX_ATTEMPTS`` budget. Before claiming a batch
the loop probes Redis; while it is unreachable the outbox is left untouched
and the probe is retried on the next cycle. Per-row publish failures that
happen *during* a round are still recorded inside ``run_once``.

Each dependency gets its own fresh session per call, for the same reason: both
functions commit unconditionally and must never commit someone else's work.
"""

from __future__ import annotations

import logging
import os
import signal
import time

from app import digest, relay, tidy
from app.db import SessionLocal
from app.queue import RedisQueue
from app.tasks import reaper

logger = logging.getLogger(__name__)

#: Pause between rounds that published nothing.
DEFAULT_POLL_SECONDS = 1.0

#: How often expired leases are reaped. Slower than the outbox loop: a lease
#: is minutes long, so seconds of delay cost nothing, and the UPDATE scans
#: processing rows.
DEFAULT_REAP_SECONDS = 30.0

#: How often the daily-digest check runs. The check itself is cheap (an
#: indexed key lookup per user) and its own key makes repeats harmless, so
#: a minute is fine; the configured hour decides whether anything happens.
DEFAULT_DIGEST_SECONDS = 60.0


def _positive_float(var: str, default: float) -> float:
    """Read a positive number from the environment, falling back on garbage."""
    raw = os.environ.get(var)
    try:
        value = float(raw) if raw is not None else default
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _publishable(queue: RedisQueue) -> bool:
    """Probe Redis without logging: the caller reports state changes only."""
    try:
        queue.ping()
    except Exception:  # outage, bad URL, …
        return False
    return True


def _run_round(queue: RedisQueue) -> int:
    """One outbox round; a database error is logged and costs one cycle."""
    with SessionLocal() as session:
        try:
            return relay.run_once(session, queue)
        except Exception:  # database down, commit failure, …
            logger.exception("outbox round failed; retrying")
            session.rollback()
            return 0


def _reap_once() -> None:
    """Move expired ``processing`` rows on; the reaper does not commit."""
    with SessionLocal() as session:
        try:
            reaped = reaper.reap_expired(session)
            session.commit()
        except Exception:
            logger.exception("lease reaper failed; retrying next cycle")
            session.rollback()
            return
    if reaped:
        logger.info("reaped %d expired task lease(s)", reaped)


def _enqueue_digests() -> None:
    """Create any daily digest task that is due; own session and transaction."""
    with SessionLocal() as session:
        try:
            created = digest.enqueue_due(session)
            session.commit()
        except Exception:
            logger.exception("digest enqueue failed; retrying next cycle")
            session.rollback()
            return
    if created:
        logger.info("enqueued %d daily digest task(s)", created)


def _enqueue_tidies() -> None:
    """Create any nightly memory tidy task that is due; own transaction."""
    with SessionLocal() as session:
        try:
            created = tidy.enqueue_due(session)
            session.commit()
        except Exception:
            logger.exception("tidy enqueue failed; retrying next cycle")
            session.rollback()
            return
    if created:
        logger.info("enqueued %d daily tidy task(s)", created)


def _raise_keyboard_interrupt(signum: int, frame: object) -> None:
    """Turn SIGTERM into the same path Ctrl-C takes.

    ``docker stop`` sends SIGTERM, whose default action kills the process
    mid-iteration without running the ``except KeyboardInterrupt`` branch.
    The transaction would roll back and the reaper would recover the lease
    either way, but an operator expects to see the "stopped" line.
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
    poll = _positive_float("RELAY_POLL_INTERVAL_SECONDS", DEFAULT_POLL_SECONDS)
    reap_every = _positive_float("RELAY_REAP_INTERVAL_SECONDS", DEFAULT_REAP_SECONDS)
    digest_every = _positive_float(
        "RELAY_DIGEST_INTERVAL_SECONDS", DEFAULT_DIGEST_SECONDS
    )
    queue = RedisQueue.from_settings()
    logger.info("relay started")

    reachable: bool | None = None
    last_reap = 0.0  # reap on the first cycle
    last_digest = 0.0  # check for a due digest on the first cycle too
    try:
        while True:
            now = time.monotonic()

            if now - last_reap >= reap_every:
                last_reap = now
                _reap_once()

            if now - last_digest >= digest_every:
                last_digest = now
                _enqueue_digests()
                _enqueue_tidies()

            healthy = _publishable(queue)
            if healthy != reachable:
                # Log transitions, not every cycle: an outage would otherwise
                # write one warning per second.
                if healthy:
                    logger.info("redis reachable; delivering outbox batches")
                else:
                    logger.warning(
                        "redis unreachable; outbox rows are left uncontended "
                        "until it returns"
                    )
                reachable = healthy

            if healthy:
                _run_round(queue)

            # Unconditional floor sleep, whatever the round returned. A round
            # that "published" while individual rows failed (Redis answers
            # PING but rejects writes) returns a positive count; keying the
            # sleep on the count would spin at full CPU until rows park.
            time.sleep(poll)
    except KeyboardInterrupt:  # a SIGTERM handler raises this (see below)
        logger.info("relay stopped")


if __name__ == "__main__":
    main()
