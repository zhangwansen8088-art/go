"""Enqueue one daily memory tidy-up per user, once per local day.

Same shape as :mod:`app.digest`: the unique key on ``tasks`` carries the
idempotency, so a slow relay tick may call :func:`enqueue_due` as often as it
likes inside one local day and exactly one task exists.

The day is stamped into the payload rather than recomputed by the worker: a
retry at 00:30 must still tidy the day it was queued for, not an empty new one.

Off unless enabled, so a deployment that never heard of this behaves as before.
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
        return ZoneInfo("UTC")


def enqueue_due(session: Session, now: datetime | None = None) -> int:
    """Create any tidy task that is due; returns how many were created.

    Does not commit — the caller owns the transaction.
    """
    settings = _settings()
    if not settings.tidy_enabled:
        return 0
    local = (now or datetime.now(timezone.utc)).astimezone(_zone())
    if local.hour < settings.tidy_hour:
        return 0

    day = local.date().isoformat()
    query = select(User.id).order_by(User.id)
    if settings.tidy_user_id is not None:
        query = query.where(User.id == settings.tidy_user_id)
    created = 0
    for user_id in session.execute(query).scalars():
        key = f"daily-tidy:{user_id}:{day}"
        existing = session.execute(
            select(Task.id).where(Task.idempotency_key == key)
        ).scalar_one_or_none()
        create_task(session, "daily_tidy", key, {"user_id": user_id, "day": day})
        if existing is None:
            created += 1
    return created
