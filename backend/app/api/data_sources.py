"""Data-source creation endpoint: the import channel a user imports into.

A data source ties an authorized import channel (e.g. one WeChat export batch)
to an existing user. It is created active: ``revoked_at`` stays null.

**Security note for V1.** There is no authentication: this endpoint is open by
design so a fresh deployment can be bootstrapped, and it must not be exposed
to the public internet as it stands (see :mod:`app.main`). Do not combine
allow-all CORS, no auth and enumerable ids.

An unknown ``user_id`` is a ``404``; the source is never created for a user
that does not exist.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import auth
from app.db import get_session
from app.models.event import Event
from app.models.source import DataSource
from app.models.user import User

router = APIRouter(prefix="/api", tags=["data-sources"])


class CreateDataSourceRequest(BaseModel):
    user_id: int
    kind: str
    label: str


class RevokeDataSourceRequest(BaseModel):
    user_id: int


def _user_exists(session: Session, user_id: int) -> bool:
    """Named helper so the foreign-key race path can be tested directly."""
    return session.get(User, user_id) is not None


@router.get("/data-sources")
def list_data_sources(
    user_id: int, session: Session = Depends(get_session)
) -> list[dict[str, object]]:
    """This user's sources, oldest first, with how many live events each holds.

    Revoked sources are included: the import form needs to show *why* a
    source it remembers can no longer be used.
    """
    counts = dict(
        session.execute(
            select(Event.source_id, func.count())
            .where(Event.user_id == user_id, Event.deleted_at.is_(None))
            .group_by(Event.source_id)
        ).all()
    )
    rows = session.execute(
        select(DataSource)
        .where(DataSource.user_id == user_id)
        .order_by(DataSource.id)
    ).scalars()
    return [
        {
            "id": source.id,
            "kind": source.kind,
            "label": source.label,
            "granted_at": source.granted_at,
            "revoked": source.revoked_at is not None,
            "event_count": counts.get(source.id, 0),
        }
        for source in rows
    ]


@router.post("/data-sources", status_code=201)
def create_data_source(
    body: CreateDataSourceRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Create one active source for an existing user; returns ``{id, kind, label}``."""
    auth.ensure_self(body.user_id, request)
    if not _user_exists(session, body.user_id):
        raise HTTPException(status_code=404, detail="user not found")

    kind = body.kind.strip()
    label = body.label.strip()
    if not kind:
        raise HTTPException(status_code=422, detail="kind must not be empty")
    if not label:
        raise HTTPException(status_code=422, detail="label must not be empty")

    source = DataSource(user_id=body.user_id, kind=kind, label=label)
    try:
        # The user can be deleted between the check above and this insert; the
        # foreign key then rejects the row. That race is still a 404, never a
        # 500, and the savepoint keeps the session usable.
        with session.begin_nested():
            session.add(source)
            session.flush()
    except IntegrityError:
        raise HTTPException(status_code=404, detail="user not found") from None

    session.commit()
    return {"id": source.id, "kind": source.kind, "label": source.label}


@router.post("/data-sources/{source_id}/revoke")
def revoke_data_source(
    source_id: int,
    body: RevokeDataSourceRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Revoke one source; further imports from it are refused (403).

    Revocation is a timestamp, not a delete: events already imported stay, and
    ``revoked_at`` non-null is what the import path checks (design §8,
    criterion 9).

    Idempotent — revoking twice returns the timestamp set the first time, so a
    retried request cannot move the revocation date. A source owned by another
    user, or no source at all, is a ``404``: the caller must not be able to
    tell "someone else's source" from "no such source".
    """
    source = session.get(DataSource, source_id)
    auth.ensure_self(body.user_id, request)
    if source is None or source.user_id != body.user_id:
        raise HTTPException(status_code=404, detail="source not found")

    if source.revoked_at is None:
        source.revoked_at = datetime.now(timezone.utc)
        session.commit()

    return {"id": source.id, "revoked_at": source.revoked_at.isoformat()}
