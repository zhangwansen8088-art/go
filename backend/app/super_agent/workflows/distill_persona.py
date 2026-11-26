"""Persona-distillation workflow: events in, one immutable version out.

This is the orchestration design §9.2 describes: it does **not** reuse
mem-persona's pipeline (which is bound to a SQLite connection), only its
algorithm layer —

* :func:`mem.persona.extract.extract_dimension` — one pass per dimension;
* :func:`mem.persona.validate.validate_claims` — quote must be verbatim;
* :func:`mem.persona.merge.merge_claims` / ``evidence_coverage`` — dedupe and
  coverage;
* :func:`mem.persona.extract.extract_conflicts` — one cross-dimension pass.

Storage is ours (:mod:`app.persona_store`).

Transaction shape (the rule this task exists to enforce):

1. Load the material and copy it into plain :class:`MaterialEvent` values,
   then **commit** — the read transaction is over before any model call.
2. Reserve the version row and commit it too, so other requests see it as
   ``building`` instead of blocking on a row lock.
3. Run every model call with **no transaction open**. Distillation takes
   minutes; holding a transaction that long locks rows other requests need.
4. Write claims/evidence/conflicts and mark the version ``ready`` in one short
   transaction. On any failure the version is marked ``failed`` (active version
   untouched) and the error propagates.

Idempotency is the material fingerprint: the same live ``ready`` event ids
produce the same ``(user_id, material_fingerprint)`` and therefore the existing
version is returned instead of a second distillation being started. A failed
version is retried **in place** (same row), and a ``building`` row is resumed
only by the task that owns it, so neither a transient failure nor a crash
produces a duplicate version.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from mem.corpus.message import Message
from mem.errors import DistillError
from mem.persona import extract, merge, validate
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import persona_store, usage
from app.model_gateway import PermanentTaskError
from app.message_clip import clip_message
from app.models.event import Event
from app.models.persona import PersonaVersion
from app.models.task import Task
from app.tasks import claim, idempotency

logger = logging.getLogger(__name__)

#: Bumped when the mem-persona prompts or orchestration change; recorded on
#: every version so a snapshot can be tied to the code that built it.
PERSONA_PIPELINE_VERSION = "mem-persona-v3"

#: How many times to re-try version-number allocation under concurrency.
_MAX_RESERVE_ATTEMPTS = 5

#: Error text is diagnostic, not a log dump; bound what reaches the row.
_MAX_ERROR_CHARS = 1000

_IDEMPOTENCY_PREFIX = "persona-distill:"


class LeaseLost(RuntimeError):
    """Another worker re-claimed the task while this one was building.

    A lost lease is not a failed build: the new owner resumes the same
    ``building`` version, so this worker must stop *before* writing anything.
    ``retryable`` is set for the worker's classifier, though the fenced
    ``finish.fail`` will normally refuse to touch a task someone else owns.
    """

    retryable = True
    rate_limited = False


class LLMClient(Protocol):
    """The tiny protocol ``mem.persona.extract`` expects."""

    def complete(self, system: str, user: str) -> str: ...


class GatewayLLMClient:
    """Adapt :mod:`app.model_gateway` to mem-persona's ``LLMClient``.

    Carries the account whose material is being distilled, so the call uses
    that account's own model when it has configured one.
    """

    def __init__(self, user_id: int | None = None) -> None:
        self._user_id = user_id

    def complete(self, system: str, user: str) -> str:
        from app import model_gateway

        return model_gateway.generate(system, user, user_id=self._user_id).content


@dataclass(frozen=True)
class DistillResult:
    """What the workflow produced; ``result_ref`` is what a task stores."""

    version_id: int
    user_id: int
    version: int
    material_count: int
    material_fingerprint: str
    created: bool
    result_ref: str


# --------------------------------------------------------------------------
# material loading (transaction 1: read, copy, commit)
# --------------------------------------------------------------------------


def _load_material(session: Session, user_id: int) -> list[persona_store.MaterialEvent]:
    """Live ``ready`` events for ``user_id``, copied out of the ORM.

    Soft-deleted events are not material (requirement 3): they contribute
    neither claims nor the fingerprint. Non-``ready`` events are excluded for
    the same reason — distillation reads finished material only.
    """
    rows = session.execute(
        select(Event)
        .where(
            Event.user_id == user_id,
            Event.status == "ready",
            Event.deleted_at.is_(None),
        )
        .order_by(Event.happened_at, Event.id)
    ).scalars()
    return [
        persona_store.MaterialEvent(
            id=event.id,
            sender=event.sender,
            content=event.content,
            happened_at=event.happened_at,
            deleted_at=event.deleted_at,
        )
        for event in rows
    ]


def _as_message(material: persona_store.MaterialEvent) -> Message:
    return Message(
        sender=material.sender,
        text=clip_message(material.content),
        ts=material.happened_at,
        platform="super-agent",
    )


# --------------------------------------------------------------------------
# version reservation (transaction 2: one short write)
# --------------------------------------------------------------------------


def _reserve_version(
    session: Session,
    user_id: int,
    fingerprint: str,
    material_count: int,
    task_id: int | None = None,
) -> tuple[int, int, bool]:
    """Return ``(version_id, version_number, created)``.

    * An existing ``ready`` version is returned untouched (``created=False``)
      — a repeat click must not start a second run.
    * An existing ``building`` version is resumed **only** by the task that
      owns it (``build_task_id == task_id``): that is a retried task whose
      previous attempt died after the row was committed. Any other task sees
      ``created=False`` and leaves the in-flight build alone.
    * An existing ``failed`` version is flipped back to ``building`` with a
      compare-and-swap (``WHERE status = 'failed'``) and reused, so a retry
      never allocates a new version number.
    * Otherwise the next ``version`` number is allocated. A concurrent
      allocation or fingerprint insert makes the savepoint fail; the loop
      re-reads and returns whichever row won.
    """
    for _ in range(_MAX_RESERVE_ATTEMPTS):
        row = session.execute(
            select(PersonaVersion).where(
                PersonaVersion.user_id == user_id,
                PersonaVersion.material_fingerprint == fingerprint,
            )
        ).scalar_one_or_none()

        if row is not None:
            if row.status == "failed":
                result = session.execute(
                    update(PersonaVersion)
                    .where(
                        PersonaVersion.id == row.id,
                        PersonaVersion.status == "failed",
                    )
                    .values(
                        status="building",
                        error=None,
                        finished_at=None,
                        coverage=None,
                        material_count=material_count,
                        build_task_id=task_id,
                    )
                )
                version_id, version_number = row.id, row.version
                session.commit()
                return version_id, version_number, result.rowcount == 1
            if (
                row.status == "building"
                and task_id is not None
                and row.build_task_id == task_id
            ):
                # This task's earlier attempt died mid-build; reuse the row.
                version_id, version_number = row.id, row.version
                session.commit()
                return version_id, version_number, True
            version_id, version_number = row.id, row.version
            session.commit()
            return version_id, version_number, False

        next_number = (
            session.execute(
                select(func.coalesce(func.max(PersonaVersion.version), 0)).where(
                    PersonaVersion.user_id == user_id
                )
            ).scalar_one()
            + 1
        )
        try:
            with session.begin_nested():
                version = PersonaVersion(
                    user_id=user_id,
                    version=next_number,
                    status="building",
                    material_fingerprint=fingerprint,
                    material_count=material_count,
                    pipeline_version=PERSONA_PIPELINE_VERSION,
                    build_task_id=task_id,
                )
                session.add(version)
                session.flush()  # assign version.id; may hit a unique index
                version_id = version.id
            session.commit()
            return version_id, next_number, True
        except IntegrityError:
            # Lost a race on (user_id, version) or the fingerprint; the
            # savepoint is already rolled back, so re-read and let the loop
            # return the winner.
            session.commit()

    raise RuntimeError(
        "could not reserve a persona version after repeated collisions"
    )


# --------------------------------------------------------------------------
# model calls (no transaction open)
# --------------------------------------------------------------------------


def _renew_model_lease(session: Session, task: Task | None) -> bool:
    """Heartbeat the task lease before a model call; ``False`` if it is gone.

    The build can take longer than the 300 s lease. Without a heartbeat the
    reaper would return the task to ``retrying`` and a second worker could
    claim the *same* task id — which the resume test treats as "my own build".
    Renewing before every model call keeps that window closed. The renewal is
    a short write and is committed immediately, so the model call still runs
    with no transaction open.

    A task with no owner (direct invocation in tests) has no lease to renew.
    """
    if task is None or claim.claimed_owner(task) is None:
        return True
    renewed = claim.renew_lease(session, task)
    session.commit()
    return renewed


def _distill(
    gateway: LLMClient,
    material: list[persona_store.MaterialEvent],
    *,
    before_model_call: Callable[[], None] | None = None,
) -> tuple[dict[str, list[Any]], list[Any], list[dict], float]:
    """Run every model call; returns ``(per_dimension, all_claims, conflicts, coverage)``.

    Deliberately pure with respect to the database: it is called only after the
    session has been committed and before the next write transaction starts.
    ``before_model_call`` runs before each completion so the caller can renew
    the task lease (and abort with :class:`LeaseLost` if it is gone).
    """
    messages = [_as_message(item) for item in material]
    blob = "\n".join(message.text for message in messages)
    resolve_event = persona_store.build_resolver(material)

    per_dimension: dict[str, list[Any]] = {}
    existing_by_dimension: dict[str, set[str]] = {
        dimension: set() for dimension in extract.DIMENSIONS
    }
    for dimension in extract.DIMENSIONS:
        if before_model_call is not None:
            before_model_call()
        drafts, _inline_conflicts = extract.extract_dimension(
            gateway, dimension, messages
        )
        accepted, _rejected = validate.validate_claims(drafts, blob)
        # The blob check can match text stitched across two events; only a
        # quote that resolves inside a *single* live event has real evidence.
        resolvable = [
            draft for draft in accepted if resolve_event(draft.quote) is not None
        ]
        merged = merge.merge_claims(
            resolvable, existing_by_dimension[dimension]
        )
        existing_by_dimension[dimension].update(
            claim.text for claim in merged.claims
        )
        per_dimension[dimension] = merged.claims

    # The four passes cannot see each other, so one sentence is easily emitted
    # as a procedure and again as a memory; the snapshot must hold it once.
    # Every version is built from scratch, so there is no stored copy to defer
    # to — the ranking alone decides the owner.
    per_dimension, dropped = merge.dedupe_across_dimensions(per_dimension)
    # A re-wording of the same conclusion is invisible to exact-text dedupe;
    # comparing only claims that cite the same event keeps it from merging two
    # claims that merely look alike. Resolved by event id, not quote text —
    # the passes quote different spans of one event.
    per_dimension, near_dropped = merge.dedupe_near_duplicates(
        per_dimension, evidence_key=lambda draft: resolve_event(draft.quote)
    )
    if dropped or near_dropped:
        logger.info(
            "persona distillation dropped %d duplicate claim(s) (%d exact, %d re-worded)",
            dropped + near_dropped,
            dropped,
            near_dropped,
        )

    all_claims = [
        claim
        for dimension in extract.DIMENSIONS
        for claim in per_dimension[dimension]
    ]
    if all_claims and before_model_call is not None:
        before_model_call()
    conflicts = (
        extract.extract_conflicts(gateway, all_claims, blob) if all_claims else []
    )
    return per_dimension, all_claims, conflicts, merge.evidence_coverage(all_claims)


# --------------------------------------------------------------------------
# finishing (transaction 3: write, mark ready / failed)
# --------------------------------------------------------------------------


def _error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:_MAX_ERROR_CHARS]


def _mark_failed(session: Session, version_id: int, exc: BaseException) -> None:
    """Record a terminal failure in its own short transaction."""
    try:
        session.rollback()
        session.execute(
            update(PersonaVersion)
            .where(PersonaVersion.id == version_id)
            .values(
                status="failed",
                error=_error_text(exc),
                finished_at=func.now(),
            )
        )
        session.commit()
    except Exception:  # pragma: no cover - best effort; never mask the cause
        logger.exception("could not mark persona version %s failed", version_id)
        session.rollback()


def _mark_ready(
    session: Session,
    version_id: int,
    per_dimension: dict[str, list[Any]],
    conflicts: list[dict],
    material: list[persona_store.MaterialEvent],
    coverage: float,
) -> persona_store.SaveReport:
    """Write the snapshot and flip the version to ``ready``; one transaction."""
    resolve_event = persona_store.build_resolver(material)
    report = persona_store.save_version_content(
        session, version_id, per_dimension, conflicts, resolve_event
    )
    session.execute(
        update(PersonaVersion)
        .where(PersonaVersion.id == version_id)
        .values(
            status="ready",
            coverage=coverage,
            error=None,
            finished_at=func.now(),
        )
    )
    session.commit()
    return report


# --------------------------------------------------------------------------
# entry points
# --------------------------------------------------------------------------


def run_distill(
    session: Session,
    user_id: int,
    gateway: LLMClient | None = None,
    *,
    task: Task | None = None,
) -> DistillResult:
    """Distill ``user_id``'s live material; returns without an open transaction.

    ``task`` binds this build to the task attempting it. It is used to resume
    the task's own orphaned ``building`` row and to heartbeat the task lease
    before every model call; direct callers (tests) may omit it.
    """
    gateway = GatewayLLMClient(user_id) if gateway is None else gateway
    task_id = None if task is None else task.id

    # 1. Load and copy the material, then end the read transaction.
    material = _load_material(session, user_id)
    fingerprint = persona_store.material_fingerprint(
        item.id for item in material
    )
    session.commit()

    # 2. Reserve the version row (commits). A repeat request returns here.
    version_id, version_number, created = _reserve_version(
        session, user_id, fingerprint, len(material), task_id
    )
    result = DistillResult(
        version_id=version_id,
        user_id=user_id,
        version=version_number,
        material_count=len(material),
        material_fingerprint=fingerprint,
        created=created,
        result_ref=idempotency.persona_distill(user_id, fingerprint),
    )
    if not created:
        logger.info(
            "persona distillation skipped user_id=%s version_id=%s",
            user_id,
            version_id,
        )
        return result

    def renew_or_abort() -> None:
        if not _renew_model_lease(session, task):
            raise LeaseLost(
                "persona distillation lost its task lease; "
                "another worker owns the task"
            )

    # 3. Model calls with no transaction open, heartbeat before each one.
    try:
        if material:
            # Every completion inside _distill is one real call: four
            # dimension passes plus the conflict pass (only when claims
            # exist). Each one is accounted separately; a retried build
            # counts its calls again because they were made again.
            with usage.record_model_calls(user_id, "persona_distillation"):
                per_dimension, _all_claims, conflicts, coverage = _distill(
                    gateway, material, before_model_call=renew_or_abort
                )
        else:
            per_dimension, conflicts, coverage = {}, [], 0.0
    except LeaseLost:
        # Another worker re-claimed the task and will resume this same
        # ``building`` row. Do not mark it failed and do not write anything.
        raise
    except DistillError as exc:
        # A malformed model answer is permanent: retrying the same prompt will
        # fail identically. Never echo the model output into the error.
        _mark_failed(session, version_id, exc)
        raise PermanentTaskError(
            "persona distillation model response was not valid JSON"
        ) from exc
    except Exception as exc:
        # A 429 is not a build failure: the worker parks the task and the same
        # task resumes this ``building`` row when the wait is over. Marking it
        # failed here would show users a spurious failure while they wait.
        if not getattr(exc, "rate_limited", False):
            _mark_failed(session, version_id, exc)
        raise

    # 4. Write the snapshot in one short transaction.
    try:
        _mark_ready(
            session,
            version_id,
            per_dimension,
            conflicts,
            material,
            coverage,
        )
    except Exception as exc:
        _mark_failed(session, version_id, exc)
        raise

    logger.info(
        "persona distillation ready user_id=%s version_id=%s version=%s "
        "material=%d claims=%d conflicts=%d",
        user_id,
        version_id,
        version_number,
        len(material),
        sum(len(claims) for claims in per_dimension.values()),
        len(conflicts),
    )
    return result


def _payload_user_id(task: Task) -> int:
    payload = task.payload or {}
    user_id = payload.get("user_id")
    if isinstance(user_id, int) and not isinstance(user_id, bool):
        return user_id

    # Fall back to the idempotency key shape owned by app.tasks.idempotency.
    key = task.idempotency_key or ""
    if key.startswith(_IDEMPOTENCY_PREFIX):
        tail = key[len(_IDEMPOTENCY_PREFIX):]
        user_part, sep, _fingerprint = tail.partition(":")
        if sep and user_part.isdigit():
            return int(user_part)
    raise PermanentTaskError("persona_distillation task payload has no user_id")


def run(session: Session, task: Task) -> DistillResult:
    """Task entry point. Commits internally; returns with no open transaction."""
    return run_distill(session, _payload_user_id(task), task=task)
