"""Persona distillation API.

Four endpoints (design §8):

* ``POST /api/persona/distill`` — distill the user's current material and
  return the resulting version. If the material is unchanged the existing
  version is returned (``created: false``) and no second distillation runs.
* ``GET /api/persona/versions?user_id=`` — every version this user has.
* ``GET /api/persona/versions/{id}?user_id=`` — one version with its claims,
  evidence and conflicts.
* ``POST /api/persona/versions/{id}/activate`` — make a ``ready`` version the
  user's active one.

Rules V1 depends on:

* **Versions are immutable.** Distillation only ever creates a new row (or
  flips a failed one back to building on retry); ``ready`` rows are not edited.
* **Only a ready version can be activated.** A ``building`` or ``failed``
  version is refused with ``409`` and the active version is unchanged, so a
  half-built or broken snapshot can never become the persona in force.
* **Every lookup is user-scoped.** V1 has no auth header, so ``user_id`` is
  required; a version owned by someone else is indistinguishable from a
  missing one (``404``).
"""

from __future__ import annotations

from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_session
from app.models.persona import (
    PersonaClaim,
    PersonaClaimEvidence,
    PersonaConflict,
    PersonaVersion,
)
from app.models.user import User
from app.super_agent.workflows.distill_persona import run_distill

router = APIRouter(prefix="/api/persona", tags=["persona"])


class DistillRequest(BaseModel):
    #: Required caller identity; all work is scoped to this user.
    user_id: int


class ActivateRequest(BaseModel):
    user_id: int


def _coverage(value) -> float | None:
    return None if value is None else float(value)


def _serialize_version(
    version: PersonaVersion, *, active_version_id: int | None
) -> dict[str, object]:
    return {
        "id": version.id,
        "user_id": version.user_id,
        "version": version.version,
        "status": version.status,
        "material_count": version.material_count,
        "material_fingerprint": version.material_fingerprint,
        "coverage": _coverage(version.coverage),
        "pipeline_version": version.pipeline_version,
        "error": version.error,
        "finished_at": version.finished_at,
        "created_at": version.created_at,
        "active": version.id == active_version_id,
    }


def _active_version_id(session: Session, user_id: int) -> int | None:
    user = session.get(User, user_id)
    return None if user is None else user.active_persona_version_id


def _claims_for(session: Session, version_id: int) -> list[dict[str, object]]:
    claims = session.execute(
        select(PersonaClaim)
        .where(PersonaClaim.version_id == version_id)
        .order_by(PersonaClaim.dimension, PersonaClaim.id)
    ).scalars().all()
    if not claims:
        return []

    claim_ids = [claim.id for claim in claims]
    evidence: dict[int, list[int]] = defaultdict(list)
    for row in session.execute(
        select(PersonaClaimEvidence).where(
            PersonaClaimEvidence.claim_id.in_(claim_ids)
        )
    ).scalars():
        evidence[row.claim_id].append(row.event_id)

    return [
        {
            "id": claim.id,
            "dimension": claim.dimension,
            "text": claim.text,
            "evidence_level": claim.evidence_level,
            "evidence_event_ids": sorted(evidence.get(claim.id, [])),
        }
        for claim in claims
    ]


def _conflicts_for(session: Session, version_id: int) -> list[dict[str, str]]:
    rows = session.execute(
        select(PersonaConflict)
        .where(PersonaConflict.version_id == version_id)
        .order_by(PersonaConflict.id)
    ).scalars().all()
    return [{"a": row.a, "b": row.b, "note": row.note} for row in rows]


@router.post("/distill")
def distill(
    body: DistillRequest,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Distill (or return) this user's persona version for the current material."""
    if session.get(User, body.user_id) is None:
        raise HTTPException(status_code=404, detail="user not found")

    result = run_distill(session, body.user_id)

    # ``run_distill`` commits, which expires ORM instances; re-read the row in
    # a fresh short read transaction for the response.
    version = session.get(PersonaVersion, result.version_id)
    if version is None:  # pragma: no cover - the row was just created
        raise HTTPException(status_code=500, detail="persona version vanished")
    payload = _serialize_version(
        version, active_version_id=_active_version_id(session, body.user_id)
    )
    payload["created"] = result.created
    return payload


@router.get("/versions")
def list_versions(
    user_id: int,
    session: Session = Depends(get_session),
) -> list[dict[str, object]]:
    """This user's versions, oldest first."""
    active_version_id = _active_version_id(session, user_id)
    rows = session.execute(
        select(PersonaVersion)
        .where(PersonaVersion.user_id == user_id)
        .order_by(PersonaVersion.version)
    ).scalars().all()
    return [
        _serialize_version(row, active_version_id=active_version_id)
        for row in rows
    ]


@router.get("/versions/{version_id}")
def get_version(
    version_id: int,
    user_id: int,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """One version, with its claims, evidence event ids and conflicts."""
    version = session.get(PersonaVersion, version_id)
    if version is None or version.user_id != user_id:
        raise HTTPException(status_code=404, detail="persona version not found")

    payload = _serialize_version(
        version,
        active_version_id=_active_version_id(session, user_id),
    )
    payload["claims"] = _claims_for(session, version_id)
    payload["conflicts"] = _conflicts_for(session, version_id)
    return payload


@router.post("/versions/{version_id}/activate")
def activate_version(
    version_id: int,
    body: ActivateRequest,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Make a ``ready`` version this user's active persona."""
    version = session.get(PersonaVersion, version_id)
    if version is None or version.user_id != body.user_id:
        raise HTTPException(status_code=404, detail="persona version not found")
    if version.status != "ready":
        # A building or failed snapshot must never become the persona in
        # force; leave the current active version exactly as it was.
        raise HTTPException(
            status_code=409,
            detail=f"persona version is {version.status}, not ready",
        )

    user = session.get(User, body.user_id)
    if user is None:  # pragma: no cover - version ownership implies the user
        raise HTTPException(status_code=404, detail="user not found")
    user.active_persona_version_id = version_id
    session.commit()

    return {
        "user_id": body.user_id,
        "active_persona_version_id": version_id,
    }
