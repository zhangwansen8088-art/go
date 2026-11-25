"""Conversation listing: one row per conversation, newest activity first.

A conversation is ``chat_id`` when the message came from a group and the
sender's own chat otherwise (``chat_id`` is NULL there). Grouping by sender
alone would merge two groups a person talks in, and would file group messages
as if they were private — which is exactly what made replies go to the wrong
place.

Soft-deleted events are excluded everywhere, matching the event list.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, func, or_, select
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

    Each row carries both ``key`` (what to pass to the thread and send
    endpoints) and ``display`` (what to show): for a group they are the chat id
    and the group title; for a private chat both are the sender.
    """
    conversation = func.coalesce(Event.chat_id, Event.sender)
    rows = session.execute(
        select(
            conversation.label("key"),
            func.max(Event.chat_title).label("title"),
            func.max(Event.sender_name).label("sender_name"),
            DataSource.kind.label("platform"),
            func.count().label("count"),
            func.max(Event.happened_at).label("last_at"),
            func.bool_or(Event.chat_id.is_not(None)).label("is_group"),
        )
        .join(DataSource, Event.source_id == DataSource.id)
        .where(Event.user_id == user_id, Event.deleted_at.is_(None))
        .group_by(conversation, DataSource.kind)
        .order_by(func.max(Event.happened_at).desc())
        .limit(limit)
    ).all()

    result: list[dict[str, object]] = []
    for row in rows:
        last = session.execute(
            select(Event.content)
            .where(
                Event.user_id == user_id,
                Event.deleted_at.is_(None),
                or_(
                    and_(Event.chat_id.is_(None), Event.sender == row.key),
                    Event.chat_id == row.key,
                ),
            )
            .order_by(Event.happened_at.desc(), Event.id.desc())
            .limit(1)
        ).scalar_one()
        preview = (
            last if len(last) <= _PREVIEW_CHARS else last[:_PREVIEW_CHARS] + "…"
        )
        is_group = bool(row.is_group)
        result.append(
            {
                "key": row.key,
                "sender_name": row.sender_name,
                "display": (
                    (row.title or row.key)
                    if is_group
                    else (row.sender_name or row.key)
                ),
                "platform": row.platform,
                "count": int(row.count),
                "last_at": row.last_at,
                "last_preview": preview,
                "is_group": is_group,
            }
        )
    return result
