"""Memory proposal review API.

Two endpoints (design §8):

* ``GET /api/memories/proposals?user_id=`` — this user's **pending** proposals.
* ``POST /api/memories/proposals/{id}/review`` — approve or reject one.

The human-review rules V1 depends on:

* **Nothing is remembered automatically.** This endpoint is the only writer
  of ``memories``; the workflow only writes ``memory_proposals``.
* **Approval is atomic.** The proposal is flipped to ``approved`` with a
  compare-and-swap ``UPDATE ... WHERE status = 'pending'`` and the ``memories``
  row is inserted in the *same* transaction. A failure after the update rolls
  the update back, so "memory created, proposal still pending" (or the
  reverse) cannot be observed.
* **A proposal is reviewed at most once.** A second review — whether the
  first was approve or reject — is ``409 Conflict``; the CAS is also what
  makes two concurrent approvals produce exactly one memory.
* **Evidence is re-validated at approval.** Every ``source_event_ids`` entry
  must be an event owned by the proposal's user (``422`` otherwise, and the
  proposal stays pending). A row whose evidence points at another user's
  event can therefore never become a memory, even if it was inserted outside
  the workflow.
* **Every lookup is user-scoped.** V1 has no auth header, so the caller names
  the user: ``user_id`` is required on the list endpoint, and optional on
  review (when present it must own the proposal, else ``404``; when absent
  the proposal's own ``user_id`` scopes the operation).

``approve``/``reject`` and their past-tense spellings ``approved``/``rejected``
are accepted; the stored status is always ``approved`` or ``rejected``.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.db import get_session
from app.models.event import Event
from app.models.memory import Memory
from app.models.memory_proposal import MemoryProposal

router = APIRouter(prefix="/api/memories", tags=["memories"])

ReviewAction = Literal["approve", "reject", "approved", "rejected"]

#: ``approve`` and ``approved`` mean the same terminal status.
_ACTION_STATUS: dict[str, str] = {
    "approve": "approved",
    "approved": "approved",
    "reject": "rejected",
    "rejected": "rejected",
}


class ReviewRequest(BaseModel):
    action: ReviewAction
    #: Optional caller identity; when present it must own the proposal.
    user_id: int | None = None


def _serialize(proposal: MemoryProposal) -> dict[str, object]:
    return {
        "id": proposal.id,
        "user_id": proposal.user_id,
        "content": proposal.content,
        "source_event_ids": list(proposal.source_event_ids or []),
        "status": proposal.status,
        "created_at": proposal.created_at,
        "reviewed_at": proposal.reviewed_at,
    }


def _events_belong_to_user(
    session: Session, user_id: int, source_event_ids: list[int]
) -> bool:
    """True when every referenced event exists and is owned by ``user_id``.

    An empty list passes: a proposal with no evidence is weak but not
    fraudulent, and rejecting it is the reviewer's job.
    """
    unique = set(source_event_ids)
    if not unique:
        return True
    owned = set(
        session.execute(
            select(Event.id).where(
                Event.id.in_(unique), Event.user_id == user_id
            )
        ).scalars()
    )
    return owned == unique


@router.get("/proposals")
def list_pending_proposals(
    user_id: int,
    session: Session = Depends(get_session),
) -> list[dict[str, object]]:
    """This user's pending proposals, oldest first."""
    rows = session.execute(
        select(MemoryProposal)
        .where(
            MemoryProposal.user_id == user_id,
            MemoryProposal.status == "pending",
        )
        .order_by(MemoryProposal.id)
    ).scalars().all()
    return [_serialize(row) for row in rows]


@router.post("/proposals/{proposal_id}/review")
def review_proposal(
    proposal_id: int,
    body: ReviewRequest,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Approve (create a memory) or reject one pending proposal."""
    proposal = session.get(MemoryProposal, proposal_id)
    # A proposal owned by someone else is indistinguishable from a missing
    # one: the caller must not learn that another user's row exists.
    if proposal is None or (
        body.user_id is not None and proposal.user_id != body.user_id
    ):
        raise HTTPException(status_code=404, detail="proposal not found")

    if proposal.status != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"proposal is already {proposal.status}",
        )

    target = _ACTION_STATUS[body.action]
    user_id = proposal.user_id
    content = proposal.content
    source_event_ids = list(proposal.source_event_ids or [])

    if target == "approved" and not _events_belong_to_user(
        session, user_id, source_event_ids
    ):
        raise HTTPException(
            status_code=422,
            detail=(
                "proposal source_event_ids must reference events owned by the "
                "proposal's user"
            ),
        )

    # Compare-and-swap: only a still-pending row is updated. This is the
    # concurrency guard that makes two simultaneous approvals yield one
    # memory; it runs in the same transaction as the memory insert below.
    updated = session.execute(
        update(MemoryProposal)
        .where(
            MemoryProposal.id == proposal_id,
            MemoryProposal.user_id == user_id,
            MemoryProposal.status == "pending",
        )
        .values(status=target, reviewed_at=func.now())
        .returning(MemoryProposal.reviewed_at)
    ).scalar_one_or_none()

    if updated is None:
        # Another request won the race between our read and this update.
        session.rollback()
        raise HTTPException(
            status_code=409,
            detail="proposal was reviewed concurrently",
        )

    memory_id: int | None = None
    if target == "approved":
        memory = Memory(
            user_id=user_id,
            content=content,
            source_event_ids=source_event_ids,
            approved_at=func.now(),
        )
        session.add(memory)
        session.flush()  # assign the id; a failure here rolls the flip back
        memory_id = memory.id

    session.commit()

    return {
        "proposal_id": proposal_id,
        "status": target,
        "memory_id": memory_id,
        "reviewed_at": updated,
    }
