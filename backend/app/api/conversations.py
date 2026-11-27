"""Conversation listing: one row per conversation, newest activity first.

A conversation is ``chat_id`` when the message came from a group and the
sender's own chat otherwise (``chat_id`` is NULL there). Grouping by sender
alone would merge two groups a person talks in, and would file group messages
as if they were private — which is exactly what made replies go to the wrong
place.

Soft-deleted events are excluded everywhere, matching the event list.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app import auth
from app.db import get_session
from app.models.event import Event
from app.models.outbound_message import OutboundMessage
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
    seen_keys: set[str] = set()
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
        #: A reply we sent is activity too. The list sorted on arrivals alone,
        #: so a conversation whose newest thing was our own reply sank to the
        #: bottom — and the thread view, which refreshes when this timestamp
        #: moves, never noticed the message we had just sent.
        outbound_at = _last_outbound_at(session, user_id, str(row.key))
        last_at = max(
            [t for t in (row.last_at, outbound_at) if t is not None]
        )
        seen_keys.add(str(row.key))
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
                "last_at": last_at,
                "last_preview": preview,
                "is_group": is_group,
            }
        )

    #: A thread we started but that has not been answered yet exists only in
    #: outbound_messages. Without this it would be missing from the list, which
    #: loses the conversation the moment the operator sends the first message.
    for extra in _outbound_only_conversations(session, user_id, seen_keys):
        result.append(extra)

    result.sort(key=lambda r: r["last_at"], reverse=True)
    return result[:limit]


def _last_outbound_at(
    session: Session, user_id: int, key: str
) -> object | None:
    return session.execute(
        select(func.max(OutboundMessage.created_at)).where(
            OutboundMessage.user_id == user_id,
            OutboundMessage.to_handle == key,
        )
    ).scalar_one_or_none()


def _outbound_only_conversations(
    session: Session, user_id: int, seen: set[str]
) -> list[dict[str, object]]:
    """Conversations that exist only because we sent something."""
    rows = session.execute(
        select(
            OutboundMessage.to_handle.label("key"),
            OutboundMessage.platform.label("platform"),
            func.max(OutboundMessage.created_at).label("last_at"),
        )
        .where(OutboundMessage.user_id == user_id)
        .group_by(OutboundMessage.to_handle, OutboundMessage.platform)
    ).all()

    out: list[dict[str, object]] = []
    for row in rows:
        key = str(row.key)
        if key in seen:
            continue
        last = session.execute(
            select(OutboundMessage.content)
            .where(
                OutboundMessage.user_id == user_id,
                OutboundMessage.to_handle == key,
            )
            .order_by(OutboundMessage.created_at.desc(), OutboundMessage.id.desc())
            .limit(1)
        ).scalar_one()
        preview = (
            last if len(last) <= _PREVIEW_CHARS else last[:_PREVIEW_CHARS] + "…"
        )
        #: A negative id looks like a group chat id; a positive one is a
        #: person's platform id. This is the same convention the ingest path
        #: uses, so the thread reads it back correctly.
        is_group = key.startswith("-")
        out.append(
            {
                "key": key,
                "sender_name": None,
                "display": key,
                "platform": row.platform,
                "count": 0,
                "last_at": row.last_at,
                "last_preview": preview,
                "is_group": is_group,
            }
        )
    return out


@router.get("/conversations/{key}/outbound")
def list_outbound(
    key: str,
    request: Request,
    user_id: int,
    limit: int = Query(200, ge=1, le=500),
    session: Session = Depends(get_session),
) -> list[dict[str, object]]:
    """What this user sent into one conversation, oldest first.

    A thread that shows only the other person's half is not a conversation:
    every reply the assistant drafted, sent, or failed to send vanished from
    the page that produced it. ``outbound_messages`` already records each
    attempt — this reads that record back.

    ``to_handle`` is what the message was sent to, and the conversation key is
    that same identity (the contact's id in a private chat, the group id in a
    group), so the match is exact rather than a fuzzy join.

    A failed send is included on purpose: the operator is looking at this page
    to find out what happened, and hiding the failure would be the opposite of
    that. ``status`` tells them which it was.
    """
    auth.ensure_self(user_id, request)
    rows = session.execute(
        select(OutboundMessage)
        .where(
            OutboundMessage.user_id == user_id,
            OutboundMessage.to_handle == key,
        )
        # Newest first with a limit, then reversed below: "the last N" is what
        # a limit means here, and the caller still gets oldest-first order.
        .order_by(OutboundMessage.created_at.desc(), OutboundMessage.id.desc())
        .limit(limit)
    ).scalars()

    return [
        {
            "id": row.id,
            "content": row.content,
            "platform": row.platform,
            "status": row.status,
            "happened_at": row.created_at,
            "direction": "out",
            "event_id": row.event_id,
            "contact_id": row.contact_id,
            #: The picture, when this message carried one. The thread renders
            #: it from the same media route the received side uses.
            "has_media": bool(row.media_key),
            "media_type": row.media_type,
        }
        for row in reversed(list(rows))
    ]


@router.get("/conversations/outbound/{outbound_id}/media")
def get_outbound_media(
    outbound_id: int,
    request: Request,
    user_id: int,
    session: Session = Depends(get_session),
) -> Response:
    """The picture attached to a message we sent.

    Same shape as an event's media route, and for the same reason: the content
    type goes out as recorded, because a browser refuses to render an image
    it is told is a download.

    Ownership is by ``user_id`` on the row itself. A picture we sent belongs
    to the account that sent it, so another account asking is a 404 — not a
    403, which would confirm the row exists.
    """
    row = session.get(OutboundMessage, outbound_id)
    if row is None or row.user_id != user_id:
        raise HTTPException(status_code=404, detail="message not found")
    if not row.media_key or not row.media_bucket:
        raise HTTPException(status_code=404, detail="message has no media")

    auth.ensure_self(user_id, request)

    from app import media_store

    blob = media_store.fetch_media(row.media_bucket, row.media_key)
    if blob is None:
        raise HTTPException(status_code=404, detail="media is not available")

    return Response(
        content=blob,
        media_type=row.media_type or "application/octet-stream",
        headers={"Cache-Control": "private, max-age=300"},
    )
