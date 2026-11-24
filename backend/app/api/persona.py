"""Persona distillation API.

`POST /api/persona/distill` **enqueues** work; it never calls a model. The
design's 链路 B is explicit: check the material count, create a
``persona_distillation`` task, and let the worker run the minutes-long
distillation with the normal claim/lease/reaper machinery. A synchronous
request would hold an API thread for minutes and would be invisible to the
reaper if the process died mid-build.

Endpoints (design §8):

* ``POST /api/persona/distill`` — 422 when there are fewer than three live
  ``ready`` events; otherwise 202 with ``{task_id, version_id?, ...}``. The
  task key is ``persona-distill:{user_id}:{material_fingerprint}``, so a second
  click on unchanged material returns the same task rather than starting a
  second distillation.
* ``GET /api/persona/versions?user_id=`` — every version this user has.
* ``GET /api/persona/versions/{id}?user_id=`` — one version with its claims,
  evidence and conflicts.
* ``POST /api/persona/versions/{id}/activate`` — make a ``ready`` version the
  user's active one.

Rules V1 depends on:

* **The route only enqueues.** The version row (and all model work) is the
  workflow's job, so a crash leaves a leased ``processing`` task the reaper
  recovers instead of a half-built version with nobody watching it.
* **Only a ready version can be activated.** A ``building`` or ``failed``
  version is refused with ``409`` and the active version is unchanged.
* **Every lookup is user-scoped.** V1 has no auth header, so ``user_id`` is
  required; a version owned by someone else is indistinguishable from a
  missing one (``404``).
"""

from __future__ import annotations

from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import auth
from app.db import get_session
from app.models.event import Event
from app.models.persona import (
    PersonaClaim,
    PersonaClaimEvidence,
    PersonaConflict,
    PersonaVersion,
)
from app.models.task import Task
from app.models.user import User
from app.persona_store import material_fingerprint
from app.tasks import idempotency
from app.tasks.create import create_task

router = APIRouter(prefix="/api/persona", tags=["persona"])

#: Design 链路 B: distillation needs at least three finished messages. A
#: thinner corpus produces a caricature, not a persona.
MIN_MATERIALS = 3

#: A permanently failed task must not brick the fingerprint: a new click
#: enqueues ``...:retry-N``. This bound only stops a pathological loop.
_MAX_ENQUEUE_ATTEMPTS = 20


class DistillRequest(BaseModel):
    #: Required caller identity; all work is scoped to this user.
    user_id: int


class ActivateRequest(BaseModel):
    user_id: int


def _live_material_ids(session: Session, user_id: int) -> list[int]:
    """Ids of the events distillation would read: live and ``ready``.

    Soft-deleted events are excluded here for the same reason the workflow
    excludes them: a deleted event is not material and must not tip the
    minimum-count check or enter the fingerprint.
    """
    return list(
        session.execute(
            select(Event.id)
            .where(
                Event.user_id == user_id,
                Event.status == "ready",
                Event.deleted_at.is_(None),
            )
            .order_by(Event.id)
        ).scalars()
    )


def _enqueue_distillation(
    session: Session, user_id: int, fingerprint: str, payload: dict[str, object]
) -> Task:
    """Get the current task for this material, or enqueue the next retry.

    ``create_task`` is idempotent, which is exactly right while a task is
    queued/processing/retrying/succeeded. A **permanently failed** task,
    though, would be returned forever and the fingerprint would be bricked;
    in that case the key gains ``:retry-N`` and a fresh task is enqueued. The
    workflow reuses the failed version row via its ``failed -> building`` CAS,
    so retrying does not create a second version.
    """
    base = idempotency.persona_distill(user_id, fingerprint)
    key = base
    task: Task | None = None
    for attempt in range(_MAX_ENQUEUE_ATTEMPTS):
        task = create_task(session, "persona_distillation", key, payload)
        if task.status != "failed":
            return task
        key = f"{base}:retry-{attempt + 1}"
    assert task is not None  # pragma: no cover - the loop always runs once
    return task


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


@router.post("/distill", status_code=202)
def distill(
    body: DistillRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Queue one distillation task for this user's current material.

    The route does **no** model work. ``create_task`` is idempotent on the
    fingerprint key, so a repeat click returns the in-flight/succeeded task
    instead of enqueueing a second distillation. A permanently failed task is
    retried under a ``:retry-N`` key so the material is never bricked.
    """
    auth.ensure_self(body.user_id, request)
    if session.get(User, body.user_id) is None:
        raise HTTPException(status_code=404, detail="user not found")

    material_ids = _live_material_ids(session, body.user_id)
    material_count = len(material_ids)
    if material_count < MIN_MATERIALS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"材料不足：人格蒸馏需要至少 {MIN_MATERIALS} 条 ready 事件，"
                f"当前 {material_count} 条"
            ),
        )

    fingerprint = material_fingerprint(material_ids)
    existing_version = session.execute(
        select(PersonaVersion).where(
            PersonaVersion.user_id == body.user_id,
            PersonaVersion.material_fingerprint == fingerprint,
        )
    ).scalar_one_or_none()

    task = _enqueue_distillation(
        session,
        body.user_id,
        fingerprint,
        {"user_id": body.user_id, "material_fingerprint": fingerprint},
    )
    task_id = task.id
    existing_version_id = (
        None if existing_version is None else existing_version.id
    )
    session.commit()

    return {
        "task_id": task_id,
        "version_id": existing_version_id,
        "material_fingerprint": fingerprint,
        "material_count": material_count,
    }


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
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Make a ``ready`` version this user's active persona."""
    auth.ensure_self(body.user_id, request)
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
