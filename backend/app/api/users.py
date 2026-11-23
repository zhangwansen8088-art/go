"""User creation endpoint: the missing first link in the chain.

The frontend asks for a ``user_id``, but nothing in V1 produced one. This
endpoint creates the user row the rest of the API presupposes.

**Security note for V1.** There is no authentication: this endpoint is open by
design so a fresh deployment can be bootstrapped, and it must not be exposed
to the public internet as it stands (see :mod:`app.main`). Do not combine
allow-all CORS, no auth and enumerable ids.

``email`` is unique. A duplicate is a ``409`` rather than a ``500``: the
pre-check gives the common case a clean answer, and the ``IntegrityError``
savepoint catch closes the race where two callers create the same email at
once.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_session
from app.models.user import User

router = APIRouter(prefix="/api", tags=["users"])


class CreateUserRequest(BaseModel):
    email: str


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
    email = body.email.strip()
    if not email:
        raise HTTPException(status_code=422, detail="email must not be empty")

    if _existing_user_id(session, email) is not None:
        raise HTTPException(status_code=409, detail="email already exists")

    user = User(email=email)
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
    return {"id": user.id, "email": user.email}
