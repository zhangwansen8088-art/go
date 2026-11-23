"""Event import and read API.

V1 is single-user: a request names the ``data_source`` it imports into and
the owning ``user_id`` is taken from that row, so every event written is
still scoped to a user and every lookup is by ``source_id`` (never by a
bare event id). The read endpoints take ``user_id`` explicitly and filter on
it, because there is no auth header in V1 (design §8, convention 2).
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_session
from app.imports.text_export import ParsedEvent, decode_text, parse_text
from app.models.event import Event
from app.models.event_analysis import EventAnalysis
from app.models.reply_candidate import ReplyCandidate
from app.models.source import DataSource
from app.tasks import idempotency
from app.tasks.create import create_task

router = APIRouter(prefix="/api/events", tags=["events"])

MAX_IMPORT_BYTES = 5 * 1024 * 1024  # design §6: one file, 5 MB


def _to_event(source: DataSource, parsed: ParsedEvent) -> Event:
    return Event(
        user_id=source.user_id,
        source_id=source.id,
        external_id=parsed.external_id,
        happened_at=parsed.happened_at,
        sender=parsed.sender,
        content=parsed.content,
    )


def _existing_external_ids(
    session: Session, source_id: int, candidate_ids: set[str]
) -> set[str | None]:
    """The subset of ``candidate_ids`` this source already has."""
    if not candidate_ids:
        return set()
    return set(
        session.execute(
            select(Event.external_id).where(
                Event.source_id == source_id,
                Event.external_id.in_(candidate_ids),
            )
        ).scalars()
    )


def _queue_event_analysis(session: Session, event: Event) -> None:
    """Queue the per-event analysis task in the caller's transaction (Task 3).

    The event row and its task/outbox rows commit together, so a stored event
    always has its analysis queued. ``create_task`` is idempotent on
    ``event-analysis:{event_id}:{pipeline_version}``, so an event never gets a
    second analysis task for the same pipeline version.
    """
    create_task(
        session,
        "event_analysis",
        idempotency.event_analysis(event.id, idempotency.PIPELINE_VERSION),
        {"event_id": event.id},
    )


@router.post("/import")
def import_events(
    file: UploadFile = File(...),
    source_id: int = Form(...),
    session: Session = Depends(get_session),
) -> dict[str, int]:
    """Import an exported chat file into events.

    Idempotent: ``external_id`` is a hash of
    ``(happened_at, sender, content)`` and the database enforces
    ``UNIQUE (source_id, external_id)``, so re-importing the same file
    inserts nothing. Every newly imported event is queued for analysis
    (``tasks`` + ``outbox``) in the same transaction; re-imports queue
    nothing because no event is new.
    """
    raw = file.file.read(MAX_IMPORT_BYTES + 1)
    if len(raw) > MAX_IMPORT_BYTES:
        raise HTTPException(status_code=413, detail="file exceeds the 5 MB limit")

    source = session.get(DataSource, source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="source not found")
    if source.revoked_at is not None:
        raise HTTPException(status_code=403, detail="source authorization revoked")

    try:
        text = decode_text(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    parsed = parse_text(text, source_id)
    if not parsed and text.strip():
        # Never let a mis-exported file look like a successful empty import.
        raise HTTPException(
            status_code=422,
            detail=(
                "文件未被识别为已知格式：第一个非空行必须形如 "
                "'YYYY-MM-DD HH:MM:SS 昵称' 或 '[YYYY-MM-DD HH:MM] 昵称: 正文'"
            ),
        )

    # Pre-filter against what the source already has, so a normal re-import
    # is a single SELECT plus no writes. A duplicate inside the same file is
    # caught by `seen` as well.
    candidate_ids = {item.external_id for item in parsed}
    existing = _existing_external_ids(session, source_id, candidate_ids)

    candidates: list[ParsedEvent] = []
    seen: set[str | None] = set(existing)
    for item in parsed:
        if item.external_id in seen:
            continue
        seen.add(item.external_id)
        candidates.append(item)

    imported = 0
    if candidates:
        events = [_to_event(source, item) for item in candidates]
        session.add_all(events)
        try:
            # Flush assigns ids and surfaces any concurrent duplicate before
            # we queue analysis, so tasks are created for real event rows.
            session.flush()
            for event in events:
                _queue_event_analysis(session, event)
            session.commit()
            imported = len(candidates)
        except IntegrityError:
            # A concurrent import of the same source won the race. Fall back
            # to per-row savepoints so the response stays exact, and each
            # stored event still gets its analysis task in the same unit.
            session.rollback()
            source = session.get(DataSource, source_id)
            for item in candidates:
                try:
                    with session.begin_nested():
                        event = _to_event(source, item)
                        session.add(event)
                        session.flush()
                        _queue_event_analysis(session, event)
                    imported += 1
                except IntegrityError:
                    continue
            session.commit()

    return {"imported": imported, "skipped": len(parsed) - imported}


#: Preview length for the list view; the detail view returns full content.
_PREVIEW_CHARS = 160


def _latest_analyses(
    session: Session, event_ids: list[int]
) -> dict[int, EventAnalysis]:
    """The newest analysis row per event.

    Ordered newest-first and folded in Python: at most one row per pipeline
    version exists per event, so the per-call result is tiny and this avoids
    a ``DISTINCT ON`` that SQLAlchemy deprecates.
    """
    if not event_ids:
        return {}
    rows = session.execute(
        select(EventAnalysis)
        .where(EventAnalysis.event_id.in_(event_ids))
        .order_by(EventAnalysis.id.desc())
    ).scalars()
    latest: dict[int, EventAnalysis] = {}
    for row in rows:
        latest.setdefault(row.event_id, row)
    return latest


def _candidate_counts(
    session: Session, event_ids: list[int]
) -> dict[int, int]:
    """How many candidate replies each event has."""
    if not event_ids:
        return {}
    rows = session.execute(
        select(ReplyCandidate.event_id, func.count())
        .where(ReplyCandidate.event_id.in_(event_ids))
        .group_by(ReplyCandidate.event_id)
    ).all()
    return {event_id: int(count) for event_id, count in rows}


def _serialize_analysis(
    analysis: EventAnalysis | None,
) -> dict[str, object] | None:
    if analysis is None:
        return None
    return {
        "summary": analysis.summary,
        "intent": analysis.intent,
        "provider": analysis.provider,
        "model": analysis.model,
        "input_tokens": analysis.input_tokens,
        "output_tokens": analysis.output_tokens,
        "pipeline_version": analysis.pipeline_version,
        "created_at": analysis.created_at,
    }


@router.get("")
def list_events(
    user_id: int,
    status: str | None = None,
    limit: int = Query(200, ge=1, le=1000),
    session: Session = Depends(get_session),
) -> list[dict[str, object]]:
    """This user's live events, newest first.

    ``user_id`` is required and every row is filtered on it: there is no auth
    header in V1, so a bare event listing must not exist (design §8,
    convention 2). Soft-deleted events are excluded, matching the detail
    endpoint and the reply routes.
    """
    stmt = select(Event).where(
        Event.user_id == user_id, Event.deleted_at.is_(None)
    )
    if status is not None:
        stmt = stmt.where(Event.status == status)
    stmt = stmt.order_by(Event.happened_at.desc(), Event.id.desc()).limit(limit)
    events = session.execute(stmt).scalars().all()

    ids = [event.id for event in events]
    analyses = _latest_analyses(session, ids)
    counts = _candidate_counts(session, ids)

    result: list[dict[str, object]] = []
    for event in events:
        analysis = analyses.get(event.id)
        count = counts.get(event.id, 0)
        content = event.content
        preview = (
            content
            if len(content) <= _PREVIEW_CHARS
            else content[:_PREVIEW_CHARS] + "…"
        )
        result.append(
            {
                "id": event.id,
                "source_id": event.source_id,
                "happened_at": event.happened_at,
                "sender": event.sender,
                "content_preview": preview,
                "status": event.status,
                # The event status *is* the analysis state
                # (received/analyzing/ready/analysis_failed); both keys are
                # returned so a client can name it either way (design §8).
                "analysis_status": event.status,
                "analysis_summary": (
                    None if analysis is None else analysis.summary
                ),
                "candidate_count": count,
                "has_candidates": count > 0,
                "created_at": event.created_at,
            }
        )
    return result


def _load_live_event_for_user(
    session: Session, event_id: int, user_id: int
) -> Event:
    """An event by id, owned by ``user_id`` and not soft-deleted (404 else)."""
    event = session.execute(
        select(Event).where(
            Event.id == event_id,
            Event.user_id == user_id,
            Event.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if event is None:
        # A missing event and another user's event look identical on purpose.
        raise HTTPException(status_code=404, detail="event not found")
    return event


@router.get("/{event_id}")
def get_event(
    event_id: int,
    user_id: int,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """One event: the raw message, its analysis and whether replies exist.

    ``analysis_status`` and ``has_candidates`` let the page explain why no
    reply has been generated yet instead of looking stuck (design §8,
    convention 3).
    """
    event = _load_live_event_for_user(session, event_id, user_id)
    analysis = _latest_analyses(session, [event.id]).get(event.id)
    count = _candidate_counts(session, [event.id]).get(event.id, 0)
    return {
        "id": event.id,
        "user_id": event.user_id,
        "source_id": event.source_id,
        "external_id": event.external_id,
        "happened_at": event.happened_at,
        "sender": event.sender,
        "content": event.content,
        "status": event.status,
        "analysis_status": event.status,
        "created_at": event.created_at,
        "has_analysis": analysis is not None,
        "analysis": _serialize_analysis(analysis),
        "candidate_count": count,
        "has_candidates": count > 0,
    }


@router.delete("/{event_id}", status_code=204)
def delete_event(
    event_id: int,
    user_id: int,
    session: Session = Depends(get_session),
) -> None:
    """Soft-delete this user's event (design §8).

    Sets ``deleted_at`` and leaves the analysis and candidate rows in place.
    They stay in the database for the audit trail but become unreachable
    through every event route, all of which already filter
    ``deleted_at IS NULL`` (design: 已生成的候选一并不可见).

    Ownership is checked exactly like the read routes: an event owned by
    another user, or one that is already deleted, is ``404``. Deleting twice
    must not report success for a row that is already gone.
    """
    event = _load_live_event_for_user(session, event_id, user_id)
    event.deleted_at = datetime.now(timezone.utc)
    session.commit()
