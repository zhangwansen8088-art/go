"""Enqueue one daily digest per user, once per local day.

Idempotency rides on the existing unique key on ``tasks``:
``daily-digest:{user_id}:{local-date}``. The relay calls :func:`enqueue_due`
on a slow tick; every repeat inside the same local day returns the row that
already exists instead of creating another one.

Nothing happens unless the digest is configured: both ``digest_enabled`` and
``digest_chat_id`` must be set, so a deployment that has never heard of this
feature behaves exactly as before.

``app.config`` is imported lazily: this module is reachable from the worker's
import graph, and settings must not be built before the test suite has set
``DATABASE_URL``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.task import Task
from app.models.user import User
from app.tasks.create import create_task


def _settings():
    from app.config import settings

    return settings


def _zone() -> ZoneInfo:
    try:
        return ZoneInfo(_settings().digest_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        # A typo in the setting must not stop the relay; UTC is a safe guess.
        # Narrow on purpose: a NameError or similar bug must surface, not
        # silently become "the digest runs in UTC".
        return ZoneInfo("UTC")


def enqueue_due(session: Session, now: datetime | None = None) -> int:
    """Create any digest task that is due; returns how many were created.

    Does not commit — the caller owns the transaction.
    """
    settings = _settings()
    if not (settings.digest_enabled and settings.digest_chat_id):
        return 0
    local = (now or datetime.now(timezone.utc)).astimezone(_zone())
    if local.hour < settings.digest_hour:
        return 0

    day = local.date().isoformat()
    query = select(User.id).order_by(User.id)
    if settings.digest_user_id is not None:
        # One chat belongs to one account: without this, a deployment with
        # several accounts would mail everyone's day to whoever owns the chat.
        query = query.where(User.id == settings.digest_user_id)
    created = 0
    for user_id in session.execute(query).scalars():
        key = f"daily-digest:{user_id}:{day}"
        existing = session.execute(
            select(Task.id).where(Task.idempotency_key == key)
        ).scalar_one_or_none()
        create_task(
            session,
            "daily_digest",
            key,
            # The local day this task is for: a retry after midnight must
            # still summarise the day it was queued for.
            {"user_id": user_id, "day": day},
        )
        if existing is None:
            created += 1
    return created
