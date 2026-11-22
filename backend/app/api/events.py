"""Event import API.

V1 is single-user: a request names the ``data_source`` it imports into and
the owning ``user_id`` is taken from that row, so every event written is
still scoped to a user and every lookup is by ``source_id`` (never by a
bare event id).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_session
from app.imports.text_export import ParsedEvent, decode_text, parse_text
from app.models.event import Event
from app.models.source import DataSource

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
    inserts nothing. This step does **not** create analysis tasks (Task 3).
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
        session.add_all([_to_event(source, item) for item in candidates])
        try:
            session.commit()
            imported = len(candidates)
        except IntegrityError:
            # A concurrent import of the same source won the race. Fall back
            # to per-row savepoints so the response stays exact.
            session.rollback()
            source = session.get(DataSource, source_id)
            for item in candidates:
                try:
                    with session.begin_nested():
                        session.add(_to_event(source, item))
                    imported += 1
                except IntegrityError:
                    continue
            session.commit()

    return {"imported": imported, "skipped": len(parsed) - imported}
