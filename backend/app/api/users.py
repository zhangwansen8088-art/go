"""User accounts: create one (optionally with its first password), list them.

Creating an account is an operator action: the request must carry a session
(``app.main`` rejects ``/api/*`` without one), and whoever is signed in is
assumed to be the operator. The new account starts with no data of its own —
events, memories and persona versions are all keyed by ``user_id``.

``password`` is optional. With it, the account can sign in immediately; without
it, the operator sets one later with ``python -m app.set_password``.

``email`` is unique. A duplicate is a ``409`` rather than a ``500``: the
pre-check gives the common case a clean answer, and the ``IntegrityError``
savepoint catch closes the race where two callers create the same email at
once.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import auth
from app.db import get_session
from app.models.event import Event
from app.models.event_analysis import EventAnalysis
from app.models.memory import Memory
from app.models.memory_proposal import MemoryProposal
from app.models.model_call import ModelCall
from app.models.persona import (
    PersonaClaim,
    PersonaClaimEvidence,
    PersonaConflict,
    PersonaVersion,
)
from app.models.reply_candidate import ReplyCandidate
from app.models.reply_feedback import ReplyFeedback
from app.models.source import DataSource
from app.models.task import Outbox, Task
from app.models.user import User

router = APIRouter(prefix="/api", tags=["users"])


class CreateUserRequest(BaseModel):
    email: str = Field(max_length=320)
    #: Optional first password. Absent means "no password yet".
    password: str | None = Field(default=None, max_length=200)


def _existing_user_id(session: Session, email: str) -> int | None:
    """Id of the user already holding ``email``, or ``None``.

    A named helper (rather than an inline query) so the race path below can be
    exercised directly: a test can make this report ``None`` while the row
    exists and force the ``IntegrityError`` branch.
    """
    return session.execute(
        select(User.id).where(User.email == email)
    ).scalar_one_or_none()


@router.post("/users", status_code=201)
def create_user(
    body: CreateUserRequest, session: Session = Depends(get_session)
) -> dict[str, object]:
    """Create one user; returns ``{id, email}``."""
    # One identifier, one case: mixed case must not create a second account.
    email = body.email.strip().lower()
    if not email:
        raise HTTPException(status_code=422, detail="email must not be empty")

    if body.password is not None and len(body.password) < auth.MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=422,
            detail=f"password must be at least {auth.MIN_PASSWORD_LENGTH} characters",
        )

    if _existing_user_id(session, email) is not None:
        raise HTTPException(status_code=409, detail="email already exists")

    user = User(email=email)
    if body.password:
        user.password_hash = auth.hash_password(body.password)
    try:
        # A savepoint confines a lost unique race to itself; the session stays
        # usable and the caller gets the same 409 as the pre-check path.
        with session.begin_nested():
            session.add(user)
            session.flush()
    except IntegrityError:
        raise HTTPException(
            status_code=409, detail="email already exists"
        ) from None

    session.commit()
    return {
        "id": user.id,
        "email": user.email,
        "has_password": user.password_hash is not None,
    }


@router.get("/users")
def list_users(session: Session = Depends(get_session)) -> dict[str, object]:
    """Every account, newest last. Hashes never leave the database."""
    rows = session.execute(select(User).order_by(User.id)).scalars().all()
    return {
        "users": [
            {
                "id": user.id,
                "email": user.email,
                "has_password": user.password_hash is not None,
            }
            for user in rows
        ]
    }


class DeleteAccountRequest(BaseModel):
    password: str


def _purge_user(session: Session, user: User) -> dict[str, int]:
    """Delete every row the account owns, children before parents.

    Order matters: there are no ON DELETE cascades, so a row is removed only
    after the rows that point at it. Tasks are machinery, but their payloads
    name this account's events, so those go too; other accounts' tasks are
    untouched.
    """
    uid = user.id
    event_ids = list(
        session.execute(select(Event.id).where(Event.user_id == uid)).scalars()
    )
    version_ids = list(
        session.execute(
            select(PersonaVersion.id).where(PersonaVersion.user_id == uid)
        ).scalars()
    )
    claim_ids = (
        list(
            session.execute(
                select(PersonaClaim.id).where(
                    PersonaClaim.version_id.in_(version_ids)
                )
            ).scalars()
        )
        if version_ids
        else []
    )

    task_conditions = [Task.payload["user_id"].astext == str(uid)]
    if event_ids:
        task_conditions.append(
            Task.payload["event_id"].astext.in_([str(i) for i in event_ids])
        )
    task_ids = list(
        session.execute(select(Task.id).where(or_(*task_conditions))).scalars()
    )

    counts: dict[str, int] = {}

    def run(name: str, statement) -> None:  # type: ignore[no-untyped-def]
        counts[name] = session.execute(statement).rowcount or 0

    # users.active_persona_version_id points at a row that is about to vanish.
    if user.active_persona_version_id is not None:
        user.active_persona_version_id = None
        session.flush()

    if claim_ids:
        run(
            "persona_claim_evidence",
            delete(PersonaClaimEvidence).where(
                PersonaClaimEvidence.claim_id.in_(claim_ids)
            ),
        )
    if version_ids:
        run(
            "persona_conflicts",
            delete(PersonaConflict).where(PersonaConflict.version_id.in_(version_ids)),
        )
        run(
            "persona_claims",
            delete(PersonaClaim).where(PersonaClaim.version_id.in_(version_ids)),
        )
    run("persona_versions", delete(PersonaVersion).where(PersonaVersion.user_id == uid))
    run("memories", delete(Memory).where(Memory.user_id == uid))
    run("memory_proposals", delete(MemoryProposal).where(MemoryProposal.user_id == uid))
    if event_ids:
        run(
            "reply_feedback",
            delete(ReplyFeedback).where(ReplyFeedback.event_id.in_(event_ids)),
        )
        run(
            "reply_candidates",
            delete(ReplyCandidate).where(ReplyCandidate.event_id.in_(event_ids)),
        )
        run(
            "event_analysis",
            delete(EventAnalysis).where(EventAnalysis.event_id.in_(event_ids)),
        )
    run("events", delete(Event).where(Event.user_id == uid))
    run("data_sources", delete(DataSource).where(DataSource.user_id == uid))
    run("model_calls", delete(ModelCall).where(ModelCall.user_id == uid))
    # Tasks go last: event_analysis.task_id and persona_versions.build_task_id
    # point at them, and both are gone by now.
    if task_ids:
        run("outbox", delete(Outbox).where(Outbox.task_id.in_(task_ids)))
        run("tasks", delete(Task).where(Task.id.in_(task_ids)))
    run("users", delete(User).where(User.id == uid))
    return counts


@router.delete("/users/me")
def delete_own_account(
    body: DeleteAccountRequest,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Delete the signed-in account and everything it owns.

    Irreversible, so the current password is required even though the cookie
    already proves the session — the same reasoning as changing it.
    """
    user_id = auth.require_user(request)
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="not signed in")
    if not auth.verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="password is wrong")

    counts = _purge_user(session, user)
    session.commit()
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    return {"deleted": True, "counts": counts}
