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

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import auth
from app.db import get_session
from app.models.user import User

router = APIRouter(prefix="/api", tags=["users"])


class CreateUserRequest(BaseModel):
    email: str
    #: Optional first password. Absent means "no password yet".
    password: str | None = None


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
