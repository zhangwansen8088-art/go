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

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_session
from app.models.source import DataSource
from app.models.user import User

router = APIRouter(prefix="/api", tags=["data-sources"])


class CreateDataSourceRequest(BaseModel):
    user_id: int
    kind: str
    label: str


def _user_exists(session: Session, user_id: int) -> bool:
    """Named helper so the foreign-key race path can be tested directly."""
    return session.get(User, user_id) is not None


@router.post("/data-sources", status_code=201)
def create_data_source(
    body: CreateDataSourceRequest, session: Session = Depends(get_session)
) -> dict[str, object]:
    """Create one active source for an existing user; returns ``{id, kind, label}``."""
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
