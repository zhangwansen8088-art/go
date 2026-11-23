"""PostgreSQL replacements for mem-persona's ``resolve`` and ``persist``.

mem-persona's ``resolve.for_person`` and ``persist.save_claims`` are bound to
its own SQLite ``materials``/``claims`` tables, so they cannot be used here
(design §9.2). The algorithm layer — ``extract`` / ``validate`` / ``merge`` —
is imported unchanged; only the two storage-facing pieces are rewritten:

* :func:`build_resolver` maps a quote to the **event** it came from. Like the
  original it normalizes whitespace, so a partial quote still resolves; unlike
  the original it only considers events that are live (``deleted_at IS NULL``),
  so a soft-deleted event can never become a claim's evidence.
* :func:`save_version_content` writes claims, their evidence and the conflict
  pairs in one short transaction. A claim whose quote resolves to no event is
  **dropped before it is written** — the "no evidence, no claim" rule.

Nothing here commits or rolls back: the workflow owns the transaction boundary
(design §3, rule 1).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.models.persona import PersonaClaim, PersonaClaimEvidence, PersonaConflict

_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class MaterialEvent:
    """The parts of an event distillation needs, detached from the ORM.

    Copies are taken **before** the load transaction is committed, so model
    calls never touch (and therefore never lazily re-open) the session.
    """

    id: int
    sender: str
    content: str
    happened_at: datetime
    deleted_at: datetime | None = None


@dataclass(frozen=True)
class SaveReport:
    claims_written: int
    evidence_written: int
    conflicts_written: int
    dropped_without_evidence: int


def _normalize(text: str) -> str:
    return _WS.sub("", text)


def material_fingerprint(event_ids: Iterable[int]) -> str:
    """``sha256`` of the sorted ready-event ids, first 16 hex characters.

    Sorting and de-duplicating makes the value independent of query order and
    of an id arriving twice. Event content is immutable after import, so the
    id set uniquely identifies the material (design §6.1).
    """
    ordered = sorted({int(event_id) for event_id in event_ids})
    payload = ",".join(str(event_id) for event_id in ordered)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_resolver(
    events: Iterable[Any],
) -> Callable[[str], int | None]:
    """Return ``quote -> event id`` over ``events``, including partial quotes.

    Accepts either ORM :class:`~app.models.event.Event` rows or
    :class:`MaterialEvent` copies: only ``id``, ``content``, ``happened_at``
    and ``deleted_at`` are read. Soft-deleted events are skipped here too, so
    even a caller that forgets to filter cannot bind evidence to a deleted
    event.
    """
    corpus: list[tuple[str, int]] = []
    live = [
        event
        for event in events
        if getattr(event, "deleted_at", None) is None
    ]
    live.sort(key=lambda event: (event.happened_at, event.id))
    for event in live:
        corpus.append((_normalize(event.content), int(event.id)))

    def resolve(quote: str) -> int | None:
        needle = _normalize(quote or "")
        if not needle:
            return None
        for text, event_id in corpus:
            if needle in text:
                return event_id
        return None

    return resolve


def save_version_content(
    session: Session,
    version_id: int,
    per_dimension: Mapping[str, Iterable[Any]],
    conflicts: Iterable[Mapping[str, Any]],
    resolve_event: Callable[[str], int | None],
) -> SaveReport:
    """Write claims + evidence + conflicts for ``version_id``; does not commit.

    ``per_dimension`` maps a dimension to ``mem.persona.extract.ClaimDraft``
    objects (anything with ``text`` / ``evidence_level`` / ``quote``). Each
    draft is resolved through ``resolve_event`` first: a draft whose quote
    matches no single event is **dropped** and counted, never written. A
    conflict is written only when both of its texts belong to a claim this
    call actually wrote.
    """
    written_texts: set[str] = set()
    claims_written = 0
    evidence_written = 0
    dropped = 0

    for dimension, drafts in per_dimension.items():
        for draft in drafts:
            event_id = resolve_event(draft.quote)
            if event_id is None:
                dropped += 1
                continue
            claim = PersonaClaim(
                version_id=version_id,
                dimension=dimension,
                text=draft.text,
                evidence_level=draft.evidence_level,
            )
            session.add(claim)
            session.flush()  # assign claim.id
            session.add(
                PersonaClaimEvidence(claim_id=claim.id, event_id=event_id)
            )
            claims_written += 1
            evidence_written += 1
            written_texts.add(draft.text)

    conflicts_written = 0
    seen: set[tuple[str, str]] = set()
    for item in conflicts:
        a = str(item.get("a") or "").strip()
        b = str(item.get("b") or "").strip()
        if not a or not b or a == b:
            continue
        # A contradiction between a kept claim and a dropped one is not a
        # contradiction inside this version; skip it.
        if a not in written_texts or b not in written_texts:
            continue
        key = (a, b) if a < b else (b, a)
        if key in seen:
            continue
        seen.add(key)
        session.add(
            PersonaConflict(
                version_id=version_id,
                a=a,
                b=b,
                note=str(item.get("note") or ""),
            )
        )
        conflicts_written += 1

    session.flush()
    return SaveReport(
        claims_written=claims_written,
        evidence_written=evidence_written,
        conflicts_written=conflicts_written,
        dropped_without_evidence=dropped,
    )
