"""Memory API: what is remembered, what awaits review, and editing it.

* ``GET /api/memories?user_id=`` — approved, non-archived memories in use.
* ``PATCH /api/memories/{id}`` — rewrite one; its stale vector is cleared.
* ``DELETE /api/memories/{id}?user_id=`` — archive one out of use.
* ``GET /api/memories/proposals?user_id=`` — this user's **pending** proposals.
* ``POST /api/memories/proposals/{id}/review`` — approve or reject one.

The human-review rules V1 depends on:

* **Nothing is remembered automatically.** Review approval is the only way a
  ``memories`` row is *created*; the workflow only writes
  ``memory_proposals``. Editing and archiving act on rows that already went
  through that gate.
* **Approval is atomic.** The proposal is flipped to ``approved`` with a
  compare-and-swap ``UPDATE ... WHERE status = 'pending'`` and the ``memories``
  row is inserted in the *same* transaction. A failure after the update rolls
  the update back, so "memory created, proposal still pending" (or the
  reverse) cannot be observed.
* **A proposal is reviewed at most once.** A second review — whether the
  first was approve or reject — is ``409 Conflict``; the CAS is also what
  makes two concurrent approvals produce exactly one memory.
* **Evidence is re-validated at approval.** Every ``source_event_ids`` entry
  must be a live (not soft-deleted) event owned by the proposal's user
  (``422`` otherwise, and the proposal stays pending). A row whose evidence
  points at another user's — or a deleted — event can therefore never become
  a memory, even if it was inserted outside the workflow.
* **Every lookup is user-scoped.** V1 has no auth header, so the caller names
  the user: ``user_id`` is **required** on both endpoints. A proposal owned
  by someone else is indistinguishable from a missing one (``404``).

``approve``/``reject`` and their past-tense spellings ``approved``/``rejected``
are accepted; the stored status is always ``approved`` or ``rejected``.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import auth
from app.db import get_session
from app.models.contact import Contact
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
    #: Required caller identity; it must own the proposal.
    user_id: int


def _serialize(proposal: MemoryProposal) -> dict[str, object]:
    return {
        "id": proposal.id,
        "user_id": proposal.user_id,
        "content": proposal.content,
        # Whose fact this is: the reviewer sees the name, not just an id.
        "contact_id": proposal.contact_id,
        "contact_name": None,
        # An approved memory this candidate argues with (advisory only).
        "conflict_memory_id": proposal.conflict_memory_id,
        "source_event_ids": list(proposal.source_event_ids or []),
        "status": proposal.status,
        "created_at": proposal.created_at,
        "reviewed_at": proposal.reviewed_at,
    }


def _events_belong_to_user(
    session: Session, user_id: int, source_event_ids: list[int]
) -> bool:
    """True when every referenced event is live and owned by ``user_id``.

    A soft-deleted event is not evidence: the user deleted the source, so a
    memory must not outlive it. An empty list passes — a proposal with no
    evidence is weak but not fraudulent, and rejecting it is the reviewer's
    job.
    """
    unique = set(source_event_ids)
    if not unique:
        return True
    owned = set(
        session.execute(
            select(Event.id).where(
                Event.id.in_(unique),
                Event.user_id == user_id,
                Event.deleted_at.is_(None),
            )
        ).scalars()
    )
    return owned == unique


@router.get("")
def list_memories(
    user_id: int,
    contact_id: int | None = Query(None),
    limit: int = Query(200, ge=1, le=1000),
    session: Session = Depends(get_session),
) -> list[dict[str, object]]:
    """This user's approved, non-archived memories, newest first.

    The proposals list shows what awaits review; this shows what the assistant
    actually remembers right now — the console needs both to be honest about
    it. Archived rows are excluded, matching what reply generation reads.
    """
    conditions = [Memory.user_id == user_id, Memory.archived_at.is_(None)]
    if contact_id is not None:
        # Contact view: this person's facts only — not the global ones, which
        # the console shows in the unfiltered list.
        conditions.append(Memory.contact_id == contact_id)
    rows = session.execute(
        select(Memory)
        .where(*conditions)
        .order_by(Memory.approved_at.desc(), Memory.id.desc())
        .limit(limit)
    ).scalars().all()
    return [
        {
            "id": memory.id,
            "content": memory.content,
            "source_event_ids": memory.source_event_ids,
            "approved_at": memory.approved_at,
            "contact_id": memory.contact_id,
        }
        for memory in rows
    ]


class UpdateMemoryRequest(BaseModel):
    #: Required caller identity; it must own the memory.
    user_id: int
    content: str


#: Long enough for a real preference, short enough to stay a single fact.
MAX_MEMORY_CHARS = 2000


@router.patch("/{memory_id}")
def update_memory(
    memory_id: int,
    body: UpdateMemoryRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Rewrite an approved memory's text.

    The stored vector describes the old text, so it is cleared here and
    recomputed lazily the next time retrieval runs — editing a memory must
    never leave a vector that points at words the memory no longer contains.
    """
    auth.ensure_self(body.user_id, request)
    content = body.content.strip()
    if not content:
        raise HTTPException(status_code=422, detail="content must not be empty")
    if len(content) > MAX_MEMORY_CHARS:
        raise HTTPException(
            status_code=422,
            detail=f"content must be at most {MAX_MEMORY_CHARS} characters",
        )

    memory = session.get(Memory, memory_id)
    # Another account's memory is indistinguishable from a missing one.
    if memory is None or memory.user_id != body.user_id or memory.archived_at:
        raise HTTPException(status_code=404, detail="memory not found")

    memory.content = content
    memory.embedding = None
    memory.embedding_model = None
    session.commit()
    return {
        "id": memory.id,
        "content": memory.content,
        "source_event_ids": memory.source_event_ids,
        "approved_at": memory.approved_at,
    }


@router.delete("/{memory_id}")
def archive_memory(
    memory_id: int,
    user_id: int,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Stop using a memory: archived, not destroyed.

    Reply generation and the console only read non-archived rows (see
    ``app.super_agent.workflows.generate_reply``), so an archived memory is
    out of the assistant's head while the row — and the audit trail of where
    it came from — stays intact.
    """
    auth.ensure_self(user_id, request)
    memory = session.get(Memory, memory_id)
    if memory is None or memory.user_id != user_id or memory.archived_at:
        raise HTTPException(status_code=404, detail="memory not found")

    memory.archived_at = func.now()
    session.commit()
    return {"archived": True, "id": memory_id}


@router.get("/archived")
def list_archived_memories(
    user_id: int,
    limit: int = Query(200, ge=1, le=1000),
    session: Session = Depends(get_session),
) -> list[dict[str, object]]:
    """Memories the user put away, newest first — restorable, not gone."""
    rows = session.execute(
        select(Memory)
        .where(Memory.user_id == user_id, Memory.archived_at.is_not(None))
        .order_by(Memory.archived_at.desc(), Memory.id.desc())
        .limit(limit)
    ).scalars().all()
    return [
        {
            "id": memory.id,
            "content": memory.content,
            "source_event_ids": memory.source_event_ids,
            "approved_at": memory.approved_at,
            "archived_at": memory.archived_at,
        }
        for memory in rows
    ]


class RestoreRequest(BaseModel):
    #: Required caller identity; it must own the memory.
    user_id: int


@router.post("/{memory_id}/restore")
def restore_memory(
    memory_id: int,
    body: RestoreRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Un-archive a memory: it counts for replies again."""
    auth.ensure_self(body.user_id, request)
    memory = session.get(Memory, memory_id)
    if (
        memory is None
        or memory.user_id != body.user_id
        or memory.archived_at is None
    ):
        raise HTTPException(status_code=404, detail="archived memory not found")
    memory.archived_at = None
    session.commit()
    return {"restored": True, "id": memory_id}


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
    contact_ids = {row.contact_id for row in rows if row.contact_id is not None}
    names: dict[int, str] = {}
    if contact_ids:
        names = dict(
            session.execute(
                select(Contact.id, Contact.display_name).where(
                    Contact.user_id == user_id, Contact.id.in_(contact_ids)
                )
            ).all()
        )
    payload = []
    for row in rows:
        item = _serialize(row)
        item["contact_name"] = names.get(row.contact_id) if row.contact_id else None
        payload.append(item)
    return payload


@router.post("/proposals/{proposal_id}/review")
def review_proposal(
    proposal_id: int,
    body: ReviewRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Approve (create a memory) or reject one pending proposal."""
    auth.ensure_self(body.user_id, request)
    proposal = session.get(MemoryProposal, proposal_id)
    # A proposal owned by someone else is indistinguishable from a missing
    # one: the caller must not learn that another user's row exists.
    if proposal is None or proposal.user_id != body.user_id:
        raise HTTPException(status_code=404, detail="proposal not found")

    if proposal.status != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"proposal is already {proposal.status}",
        )

    target = _ACTION_STATUS[body.action]
    user_id = proposal.user_id
    content = proposal.content
    contact_id = proposal.contact_id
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
            # Carried through from the proposal: a fact learned in one
            # conversation stays scoped to that person.
            contact_id=contact_id,
            content=content,
            source_event_ids=source_event_ids,
            approved_at=func.now(),
            proposal_id=proposal_id,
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
