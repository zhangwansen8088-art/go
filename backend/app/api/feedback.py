"""Feedback endpoint: record what the user did with a candidate.

Rules this endpoint enforces (Task 8):

* ``action`` is one of ``accepted | edited | rejected | regenerated``;
  anything else is a 422 from request validation.
* ``action == "edited"`` **requires** ``final_content``. An edit with no text
  records nothing useful, so it is rejected with 422 rather than stored.
* The candidate must exist (404 otherwise) and its event must still be live
  **and owned by the caller's ``user_id``** (404 otherwise). The recorded
  ``event_id`` is taken from the candidate, never trusted from the client. A
  caller that also sends ``event_id`` must match, or it is 422.
* **No memory is created here.** Recording feedback enqueues one
  ``memory_proposal`` task for ``accepted``/``edited`` only (in the same
  transaction as the feedback row), and that workflow may only write
  ``memory_proposals``. ``rejected``/``regenerated`` enqueue nothing — the
  user declined the reply, so no model call is spent deriving a memory from
  it. Human approval is still the only way a ``memories`` row comes into
  being.

Scoping note: as in :mod:`app.api.replies`, V1 has no auth header, so the
caller states ``user_id`` explicitly and ownership is enforced by walking
candidate → event. A missing candidate, a soft-deleted event and another
user's candidate are all indistinguishable ``404`` responses, so an
autoincrement candidate id cannot be enumerated across users.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import auth
from app.db import get_session
from app.models.event import Event
from app.models.reply_candidate import ReplyCandidate
from app.models.reply_feedback import ReplyFeedback
from app.tasks import idempotency
from app.tasks.create import create_task

router = APIRouter(prefix="/api", tags=["feedback"])

Action = Literal["accepted", "edited", "rejected", "regenerated"]


class FeedbackRequest(BaseModel):
    #: Required caller identity; the candidate's event must belong to it.
    user_id: int
    candidate_id: int
    action: Action
    final_content: str | None = None
    # Optional guard: when present it must match the candidate's event.
    event_id: int | None = None


@router.post("/feedback", status_code=201)
def record_feedback(
    body: FeedbackRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    auth.ensure_self(body.user_id, request)
    candidate = session.get(ReplyCandidate, body.candidate_id)
    if candidate is None:
        raise HTTPException(status_code=404, detail="candidate not found")

    event = session.get(Event, candidate.event_id)
    if (
        event is None
        or event.deleted_at is not None
        or event.user_id != body.user_id
    ):
        # Missing, deleted and another user's candidate all look identical.
        raise HTTPException(status_code=404, detail="candidate not found")

    if body.event_id is not None and body.event_id != candidate.event_id:
        raise HTTPException(
            status_code=422,
            detail="event_id does not match the candidate's event",
        )

    final_content: str | None = None
    if body.action == "edited":
        text = (body.final_content or "").strip()
        if not text:
            raise HTTPException(
                status_code=422,
                detail="final_content is required when action is 'edited'",
            )
        final_content = text

    feedback = ReplyFeedback(
        candidate_id=candidate.id,
        event_id=candidate.event_id,
        action=body.action,
        final_content=final_content,
    )
    session.add(feedback)
    # Assign the feedback id first: the proposal's idempotency key is built
    # from it. ``create_task`` writes the task and its outbox row through the
    # same session, so the feedback and the task commit together or not at all.
    session.flush()
    # Spend a model call only where the user signalled the reply is worth
    # learning from. ``rejected`` and ``regenerated`` deliberately enqueue
    # nothing: rejecting a candidate is declining its proposition, so deriving
    # a memory from it would charge the user for a call they refused, and
    # "evaluate three candidates" must not cost three proposals. Only an
    # accepted or edited reply carries a signal worth extracting from.
    if body.action in ("accepted", "edited"):
        create_task(
            session,
            "memory_proposal",
            idempotency.memory_proposal(feedback.id, idempotency.EXTRACTOR_VERSION),
            {
                "feedback_id": feedback.id,
                "extractor_version": idempotency.EXTRACTOR_VERSION,
            },
        )
    session.commit()

    return {
        "id": feedback.id,
        "candidate_id": feedback.candidate_id,
        "event_id": feedback.event_id,
        "action": feedback.action,
        "final_content": feedback.final_content,
    }
