"""Conversation listing: one row per counterpart, newest activity first.

The event list answers "what arrived"; this answers "who am I talking to".
Grouping by ``(sender, platform)`` keeps two people with the same display name
on different platforms apart.

Soft-deleted events are excluded everywhere, matching the event list: a
deleted message must not keep a conversation alive in the UI either.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_session
from app.models.event import Event
from app.models.source import DataSource

router = APIRouter(prefix="/api", tags=["conversations"])

_PREVIEW_CHARS = 60


@router.get("/conversations")
def list_conversations(
    user_id: int,
    limit: int = Query(50, ge=1, le=200),
    session: Session = Depends(get_session),
) -> list[dict[str, object]]:
    """This user's conversations, most recently active first.

    ``user_id`` is required and every row is filtered on it — V1 has no auth
    header, so an unscoped listing must not exist.
    """
    rows = session.execute(
        select(
            Event.sender,
            DataSource.kind.label("platform"),
            func.count().label("count"),
            func.max(Event.happened_at).label("last_at"),
        )
        .join(DataSource, Event.source_id == DataSource.id)
        .where(Event.user_id == user_id, Event.deleted_at.is_(None))
        .group_by(Event.sender, DataSource.kind)
        .order_by(func.max(Event.happened_at).desc())
        .limit(limit)
    ).all()

    result: list[dict[str, object]] = []
    for row in rows:
        last = session.execute(
            select(Event.content)
            .where(
                Event.user_id == user_id,
                Event.sender == row.sender,
                Event.deleted_at.is_(None),
            )
            .order_by(Event.happened_at.desc(), Event.id.desc())
            .limit(1)
        ).scalar_one()
        preview = (
            last
            if len(last) <= _PREVIEW_CHARS
            else last[:_PREVIEW_CHARS] + "…"
        )
        result.append(
            {
                "sender": row.sender,
                "platform": row.platform,
                "count": int(row.count),
                "last_at": row.last_at,
                "last_preview": preview,
            }
        )
    return result
