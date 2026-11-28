"""Reply endpoints: request a generation, then read the candidates.

V1 is single-user but has no auth header, so a caller states its ``user_id``
explicitly and ownership is enforced on every lookup: an event is loaded by
id **and** ``user_id`` and **and** ``deleted_at IS NULL``. A wrong or missing
owner is a ``404`` (indistinguishable from a missing event), so an
autoincrement id cannot be enumerated across users.

``request_id`` is generated here with :func:`uuid.uuid4` and returned to the
caller (design §8, convention 1). The client never supplies it, so pressing
"generate" twice produces two different ids and two candidate sets — that is
the intended way to regenerate.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import auth
from app.db import get_session
from app.models.outbound_message import OutboundMessage
from app.super_agent.workflows import auto_reply as auto_reply_workflow
from app.models.event import Event
from app.models.reply_candidate import ReplyCandidate
from app.tasks import idempotency
from app.tasks.create import create_task

router = APIRouter(prefix="/api/events", tags=["replies"])


def _platform_for_event(session: Session, event: Event) -> str | None:
    from app.models.source import DataSource

    source = session.get(DataSource, event.source_id)
    return source.kind if source is not None else None


def _load_live_event(session: Session, event_id: int, user_id: int) -> Event:
    """An event by id, owned by ``user_id`` and not soft-deleted."""
    event = session.execute(
        select(Event).where(
            Event.id == event_id,
            Event.user_id == user_id,
            Event.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if event is None:
        # A missing event and another user's event look identical on purpose.
        raise HTTPException(status_code=404, detail="event not found")
    return event


@router.post("/{event_id}/replies", status_code=202)
def request_replies(
    event_id: int,
    user_id: int,
    response: Response,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Queue one generation task and return its server-side request id."""
    event = _load_live_event(session, event_id, user_id)

    request_id = str(uuid.uuid4())
    task = create_task(
        session,
        "reply_generation",
        idempotency.reply_generation(event.id, request_id),
        {"event_id": event.id, "request_id": request_id},
    )
    session.commit()

    response.headers["Location"] = (
        f"/api/events/{event.id}/replies?request_id={request_id}"
        f"&user_id={user_id}"
    )
    return {"request_id": request_id, "task_id": task.id}


@router.get("/{event_id}/replies")
def list_replies(
    event_id: int,
    user_id: int,
    request_id: str | None = None,
    session: Session = Depends(get_session),
) -> list[dict[str, object]]:
    """Candidates for the event, optionally narrowed to one request id.

    ``user_id`` must own the event or the response is ``404``. ``request_id``
    lets a caller read the set produced by one generation press after the
    event has several; it is the same id the ``Location`` header of a
    ``POST`` advertises.
    """
    event = _load_live_event(session, event_id, user_id)

    stmt = select(ReplyCandidate).where(ReplyCandidate.event_id == event.id)
    if request_id is not None:
        stmt = stmt.where(ReplyCandidate.request_id == request_id)
    rows = session.execute(
        stmt.order_by(ReplyCandidate.id)
    ).scalars().all()

    return [
        {
            "id": row.id,
            "event_id": row.event_id,
            "request_id": row.request_id,
            "content": row.content,
            "provider": row.provider,
            "model": row.model,
            # Which approved memories the generation prompt actually carried,
            # so the memory→reply trace is auditable through the API and not
            # only by querying the row (design §11.10).
            "used_memory_ids": row.used_memory_ids,
            "created_at": row.created_at,
        }
        for row in rows
    ]


class SendReplyRequest(BaseModel):
    user_id: int
    candidate_id: int
    #: Optional rewrite: the operator can edit the text before it goes out.
    content: str | None = Field(default=None, max_length=4000)


@router.post("/{event_id}/replies/send")
def send_reply(
    event_id: int,
    body: SendReplyRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Send one candidate to the person who wrote the event.

    This is the manual counterpart of automatic sending, and it exists because
    level 1 ("draft") is only useful if sending is one press away. The same
    ``outbound_messages`` row is written, so the hourly cap and the audit trail
    cover hand-sent replies too.
    """
    auth.ensure_self(body.user_id, request)
    event = _load_live_event(session, event_id, body.user_id)

    candidate = session.get(ReplyCandidate, body.candidate_id)
    if candidate is None or candidate.event_id != event.id:
        raise HTTPException(status_code=404, detail="candidate not found")

    text = (body.content or candidate.content or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="reply text is empty")

    platform = _platform_for_event(session, event)
    if platform is None:
        raise HTTPException(
            status_code=409,
            detail="this message's source has no gateway to send through",
        )

    row = OutboundMessage(
        user_id=event.user_id,
        contact_id=event.contact_id,
        event_id=event.id,
        candidate_id=candidate.id,
        platform=platform,
        #: Filed under the conversation, addressed to the person: in a group
        #: those are the group id and the member's id respectively.
        to_handle=event.chat_id or event.sender,
        content=text,
        status="sent",
    )
    try:
        from app.gateways import meta as meta_gateway

        acct = meta_gateway.account_for(session, event.user_id, platform)
        auto_reply_workflow._send(platform, event.sender, text, account=acct)
    except Exception as exc:
        row.status = "failed"
        row.error = str(exc)[:500]
        session.add(row)
        session.commit()
        # The row is the record of the attempt; the caller gets a 502 so the
        # console can show it without guessing from a bare 200.
        raise HTTPException(
            status_code=502, detail=f"send failed: {row.error}"
        ) from None

    session.add(row)
    session.commit()
    return {
        "outbound_id": row.id,
        "status": row.status,
        "platform": platform,
        "content": text,
    }
