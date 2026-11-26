"""Event import and read API.

V1 is single-user: a request names the ``data_source`` it imports into and
the owning ``user_id`` is taken from that row, so every event written is
still scoped to a user and every lookup is by ``source_id`` (never by a
bare event id). The read endpoints take ``user_id`` explicitly and filter on
it, because there is no auth header in V1 (design §8, convention 2).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Response,
    UploadFile,
)
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_session
from app.imports.text_export import ParsedEvent, decode_text, parse_text
from app.models.event import Event
from app.models.event_analysis import EventAnalysis
from app.models.reply_candidate import ReplyCandidate
from app.models.source import DataSource
from app.models.task import Outbox, Task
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


def _queue_event_analysis(session: Session, event: Event) -> Task:
    """Queue the per-event analysis task in the caller's transaction (Task 3).

    The event row and its task/outbox rows commit together, so a stored event
    always has its analysis queued. ``create_task`` is idempotent on
    ``event-analysis:{event_id}:{pipeline_version}``, so an event never gets a
    second analysis task for the same pipeline version.
    """
    return create_task(
        session,
        "event_analysis",
        idempotency.event_analysis(event.id, idempotency.PIPELINE_VERSION),
        {"event_id": event.id},
    )


def _rearm_failed_analysis(session: Session, event: Event) -> Task:
    """Make this event's analysis runnable again, reusing its one task row.

    The idempotency key ``event-analysis:{event_id}:{pipeline_version}`` is
    the invariant "one analysis per event per pipeline version", and a UNIQUE
    index backs it — so a fresh ``create_task`` here would simply hand back
    the old, already-``failed`` row and a manual retry would do nothing. We
    therefore **reset that same row** rather than mint a new key shape:

    * ``status='queued'`` and ``attempts=0`` (plus the lease/finish columns
      cleared) make it claimable again with a full retry budget;
    * the outbox row is un-sent (``sent_at=NULL``, ``attempts=0``) so the
      relay republishes the id — a reset alone would leave it waiting only on
      the worker's slower database poll;
    * ``event.status`` is left alone: ``analyze_event.mark_started`` moves a
      ``analysis_failed`` event to ``analyzing`` in the claim transaction.

    Chosen over bumping an attempt component into the key because it keeps
    the idempotency key meaningful, keeps the history of prior attempts in the
    same row, and cannot accumulate an unbounded number of task rows from
    repeated retries.
    """
    task = session.execute(
        select(Task).where(
            Task.idempotency_key
            == idempotency.event_analysis(event.id, idempotency.PIPELINE_VERSION)
        )
    ).scalar_one_or_none()
    if task is None:  # pragma: no cover - every stored event queued one
        # Defensive: an event written outside the import path has no task.
        task = _queue_event_analysis(session, event)
        return task

    task.status = "queued"
    task.attempts = 0
    task.worker_id = None
    task.lease_until = None
    task.rate_limited_until = None
    task.error = None
    task.result_ref = None
    task.started_at = None
    task.finished_at = None
    session.flush()

    outbox = session.execute(
        select(Outbox).where(Outbox.task_id == task.id)
    ).scalar_one_or_none()
    if outbox is None:  # pragma: no cover - task creation writes both
        session.add(Outbox(task_id=task.id))
    else:
        outbox.sent_at = None
        outbox.attempts = 0
        outbox.last_error = None
    session.flush()
    return task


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
    sender: str | None = None,
    chat_id: str | None = None,
    q: str | None = Query(None, max_length=100),
    days: int | None = Query(None, ge=1, le=3650),
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = Query(200, ge=1, le=1000),
    session: Session = Depends(get_session),
) -> list[dict[str, object]]:
    """This user's live events, newest first.

    ``user_id`` is required and every row is filtered on it: there is no auth
    header in V1, so a bare event listing must not exist (design §8,
    convention 2). Soft-deleted events are excluded, matching the detail
    endpoint and the reply routes.

    ``q`` matches content or sender, case-insensitively, with ``%`` and ``_``
    treated as literal text. ``days`` is shorthand for "the last N days";
    ``since``/``until`` take exact instants.
    """
    stmt = select(Event).where(
        Event.user_id == user_id, Event.deleted_at.is_(None)
    )
    if status is not None:
        stmt = stmt.where(Event.status == status)
    if chat_id is not None:
        # A group thread: the conversation is the group, not the speaker.
        stmt = stmt.where(Event.chat_id == chat_id)
    elif sender is not None:
        # A private thread: the sender *is* the conversation.
        stmt = stmt.where(Event.sender == sender, Event.chat_id.is_(None))
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        stmt = stmt.where(
            or_(
                Event.content.ilike(pattern, escape="\\"),
                Event.sender.ilike(pattern, escape="\\"),
            )
        )
    if days is not None:
        since = datetime.now(timezone.utc) - timedelta(days=days)
    if since is not None:
        stmt = stmt.where(Event.happened_at >= since)
    if until is not None:
        stmt = stmt.where(Event.happened_at <= until)
    stmt = stmt.order_by(Event.happened_at.desc(), Event.id.desc()).limit(limit)
    events = session.execute(stmt).scalars().all()

    ids = [event.id for event in events]
    analyses = _latest_analyses(session, ids)
    counts = _candidate_counts(session, ids)
    # One query for the user's (few) sources beats a join per row.
    sources = {
        source.id: source
        for source in session.execute(
            select(DataSource).where(DataSource.user_id == user_id)
        ).scalars()
    }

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
                "source_kind": (
                    sources[event.source_id].kind
                    if event.source_id in sources
                    else None
                ),
                "source_label": (
                    sources[event.source_id].label
                    if event.source_id in sources
                    else None
                ),
                "happened_at": event.happened_at,
                "sender": event.sender,
                "sender_name": event.sender_name,
                "chat_id": event.chat_id,
                "chat_title": event.chat_title,
                "content_preview": preview,
                # The preview clips at 160 chars; a chat thread needs the
                # whole message.
                "content": content,
                # Whether there is an original to render, and what it is. A
                # photo whose OCR found nothing still deserves to be seen.
                "has_media": bool(event.media_key),
                "media_type": event.media_type,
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
    source = session.get(DataSource, event.source_id)
    return {
        "id": event.id,
        "user_id": event.user_id,
        "source_id": event.source_id,
        # A bare id tells nobody where the message came from.
        "source_kind": source.kind if source is not None else None,
        "source_label": source.label if source is not None else None,
        "external_id": event.external_id,
        "happened_at": event.happened_at,
        "sender": event.sender,
        "content": event.content,
        # The console renders the original when there is one; a photo whose
        # OCR found nothing is still worth looking at.
        "has_media": bool(event.media_key),
        "media_type": event.media_type,
        "media_size": event.media_size,
        "status": event.status,
        "analysis_status": event.status,
        "created_at": event.created_at,
        "has_analysis": analysis is not None,
        "analysis": _serialize_analysis(analysis),
        "candidate_count": count,
        "has_candidates": count > 0,
    }


@router.get("/{event_id}/media")
def get_event_media(
    event_id: int,
    user_id: int,
    session: Session = Depends(get_session),
) -> Response:
    """The original image or voice note, exactly as it was stored.

    The content type is sent as recorded, not as ``application/octet-stream``:
    a browser refuses to render an image it is told is a download.

    Ownership is the same rule as every other event route — another account's
    event is a 404. The bytes are cached privately for a few minutes so
    re-opening a thread does not re-fetch from object storage every time.
    """
    event = _load_live_event_for_user(session, event_id, user_id)
    if not event.media_key or not event.media_bucket:
        raise HTTPException(status_code=404, detail="event has no media")

    from app import media_store

    blob = media_store.fetch_media(event.media_bucket, event.media_key)
    if blob is None:
        # Storage is configured but the object is gone, or storage is off.
        raise HTTPException(status_code=404, detail="media is not available")

    return Response(
        content=blob,
        media_type=event.media_type or "application/octet-stream",
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.post("/{event_id}/analyze", status_code=202)
def analyze_event_now(
    event_id: int,
    user_id: int,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Re-run analysis for one event (the ``analysis_failed`` retry route).

    Re-importing cannot recover a failed event: ``external_id`` is unchanged,
    so import skips it, and there is no other way to ask for analysis again.
    This is that way. Only an ``analysis_failed`` event is accepted — the
    status whose only exit was the dead end the UI described.

    Ownership is enforced exactly like the read/delete routes: another user's
    event, or a deleted one, is an indistinguishable ``404``. A live event in
    any other status is ``409`` — re-analysing ``received``/``analyzing`` would
    duplicate in-flight work, and a ``ready`` event already has its analysis
    (a re-run under the same pipeline version would insert nothing and only
    churn a model call).

    The idempotency key already exists for this event, so the existing task is
    reset to ``queued`` rather than a second one being minted; see
    :func:`_rearm_failed_analysis` for why. The reset and its outbox re-arm
    commit together, so the 202 means "claimable now", not "maybe later".
    """
    event = _load_live_event_for_user(session, event_id, user_id)
    if event.status != "analysis_failed":
        raise HTTPException(
            status_code=409,
            detail=(
                "only an analysis_failed event can be re-analyzed "
                f"(this event is {event.status!r})"
            ),
        )

    task = _rearm_failed_analysis(session, event)
    session.commit()
    return {"task_id": task.id, "status": "queued"}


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
