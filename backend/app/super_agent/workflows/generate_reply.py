"""Reply generation: one event in, a set of candidate replies out.

Pure function of ``(session, task)`` like the other workflows: it reads the
event named in the payload, calls the model gateway once for a batch of
candidates, stores them and returns. It never commits — the worker owns the
transaction (design §3, rule 1).

Two properties the rest of the pipeline depends on:

* **A duplicate candidate is skipped, not fatal.** Each row is inserted with
  ``ON CONFLICT DO NOTHING``, so the ``uq_candidates_content`` functional
  unique index (``md5(content)``) absorbs a model that returns the same text
  twice. There is deliberately **no pre-check SELECT**: the index is the
  contract, and skipping one duplicate must not abort the other candidates.
* **A malformed model answer is permanent.** Non-JSON, a non-list, a
  non-string item or an empty candidate set raise
  :class:`~app.model_gateway.PermanentTaskError`; the worker fails the task
  on the first attempt instead of retrying a contract error three times.

Generation does **not** move the event through its state machine: the event
was already ``ready`` after analysis, and producing candidates is a
side-effect the user requested, not an analysis lifecycle step.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app import model_gateway
from app.model_gateway import PermanentTaskError
from app.models.event import Event
from app.models.event_analysis import EventAnalysis
from app.models.persona import PersonaClaim, PersonaVersion
from app.models.reply_candidate import ReplyCandidate
from app.models.task import Task
from app.models.user import User

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You draft replies on behalf of the assistant's user. Return JSON only, "
    "no prose and no code fences: an array of candidate reply strings in the "
    "message's own language. Each candidate must be ready to send as-is. "
    "Do not invent facts that are not in the message."
)

#: Default cap on the persona section, in **characters** (Unicode code
#: points), not bytes. 2000 is design §9.1's limit: enough to convey a voice,
#: small enough that it cannot crowd out the message being answered.
DEFAULT_PERSONA_BUDGET = 2000

#: Only these dimensions reach the prompt. ``memory`` and ``procedure`` are
#: facts and habits about the user that can contradict the message being
#: answered; a persona block arguing with the event is worse than none.
_PERSONA_DIMENSIONS = ("interaction", "personality")

_PERSONA_HEADER = (
    "Persona notes: how this person talks and what they care about. "
    "Match the tone and phrasing below, but do not invent facts and do not "
    "treat these notes as the content to answer."
)

#: One "…" marks a cut claim.
_ELLIPSIS = "…"

#: Below this many characters a clipped claim says nothing useful, so the
#: block stops at the last whole claim instead.
_MIN_CLIPPED_CHARS = 15

#: Sentence terminators used to prefer a clean cut.
_SENTENCE_ENDINGS = "。！？；!?;"


@dataclass(frozen=True)
class ReplyGenerationResult:
    """What the workflow produced; ``result_ref`` is what the task stores."""

    event_id: int
    request_id: str
    candidate_ids: list[int]  # only the rows actually inserted
    skipped: int  # candidates the unique index swallowed
    result_ref: str


def _payload_value(task: Task, key: str) -> object:
    payload = task.payload or {}
    return payload.get(key)


def _load_event(session: Session, task: Task) -> Event:
    event_id = _payload_value(task, "event_id")
    if not isinstance(event_id, int):
        raise PermanentTaskError("reply_generation task payload has no event_id")
    event = session.get(Event, event_id)
    if event is None or event.deleted_at is not None:
        raise PermanentTaskError(f"event {event_id} does not exist")
    return event


def _request_id(task: Task) -> str:
    request_id = _payload_value(task, "request_id")
    if not isinstance(request_id, str) or not request_id:
        raise PermanentTaskError("reply_generation task payload has no request_id")
    return request_id


def _latest_analysis(session: Session, event_id: int) -> EventAnalysis | None:
    return session.execute(
        select(EventAnalysis)
        .where(EventAnalysis.event_id == event_id)
        .order_by(EventAnalysis.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def build_user_prompt(event: Event, analysis: EventAnalysis | None) -> str:
    """The model input: the message plus any analysis already available."""
    lines = [f"sender: {event.sender}", f"message: {event.content}"]
    if analysis is not None:
        if analysis.summary:
            lines.append(f"summary: {analysis.summary}")
        if analysis.intent:
            lines.append(f"intent: {analysis.intent}")
    return "\n".join(lines)


def _active_ready_version(session: Session, user_id: int) -> PersonaVersion | None:
    """``user_id``'s active version, but only if it is ``ready`` and theirs.

    The pointer is supposed to name a ``ready`` version of the same user, but
    it is data, not a guarantee: a stale pointer at a ``building``/``failed``
    version, or even at another user's version, is treated as absent rather
    than rendering a half-built or foreign persona.
    """
    if not isinstance(user_id, int):
        return None
    user = session.get(User, user_id)
    if user is None or user.active_persona_version_id is None:
        return None
    version = session.get(PersonaVersion, user.active_persona_version_id)
    if version is None or version.user_id != user_id or version.status != "ready":
        return None
    return version


def _persona_claims(session: Session, version_id: int) -> list[str]:
    """Eligible claim texts in render order: interaction, then personality."""
    rows = session.execute(
        select(PersonaClaim)
        .where(
            PersonaClaim.version_id == version_id,
            PersonaClaim.dimension.in_(_PERSONA_DIMENSIONS),
        )
        .order_by(PersonaClaim.id)
    ).scalars().all()

    by_dimension: dict[str, list[str]] = {
        dimension: [] for dimension in _PERSONA_DIMENSIONS
    }
    for row in rows:
        text = " ".join(row.text.split())  # one bullet per line
        if text:
            by_dimension[row.dimension].append(text)
    return [
        text
        for dimension in _PERSONA_DIMENSIONS
        for text in by_dimension[dimension]
    ]


def _clip(text: str, limit: int) -> str:
    """Longest useful prefix of ``text`` that fits ``limit`` characters.

    Python strings are sequences of Unicode code points, so indexing and
    slicing never split an encoded character — no byte operation happens
    here. The result ends with an ellipsis and is at most ``limit``
    characters long. The cut prefers a sentence terminator, then whitespace,
    and only falls back to a hard cut when the text offers no boundary.
    """
    if limit <= 1:
        return ""
    if len(text) <= limit:
        return text

    head = text[: limit - 1]  # leave room for the ellipsis
    floor = len(head) // 2  # do not throw away most of what fits

    boundary = max(head.rfind(mark) for mark in _SENTENCE_ENDINGS)
    if boundary >= floor:
        head = head[: boundary + 1]
    else:
        space = head.rfind(" ")
        if space >= floor:
            head = head[:space]

    return head.rstrip() + _ELLIPSIS


def build_persona_block(
    session: Session, user_id: int, budget: int = DEFAULT_PERSONA_BUDGET
) -> str:
    """The persona section of the system prompt, or ``""`` when there is none.

    Hard rules (design §9.1):

    * only ``interaction`` and ``personality`` claims are rendered;
    * the returned string is at most ``budget`` characters — the limit is on
      the block, and it is counted in characters, not bytes;
    * no active ``ready`` version (or no eligible claim) returns ``""`` so the
      caller can omit the section entirely instead of rendering an empty
      header;
    * a claim is truncated at a sentence boundary where one exists, and its
      ellipsis keeps the total under budget.
    """
    if not isinstance(budget, int) or budget <= 0:
        return ""

    version = _active_ready_version(session, user_id)
    if version is None:
        return ""
    claims = _persona_claims(session, version.id)
    if not claims:
        return ""

    if len(_PERSONA_HEADER) > budget:
        return ""
    block = _PERSONA_HEADER

    for text in claims:
        line = f"\n- {text}"
        if len(block) + len(line) <= budget:
            block += line
            continue
        # The whole claim does not fit: clip it, then stop (later claims
        # cannot fit either).
        room = budget - len(block) - len("\n- ") - 1  # 1 = ellipsis
        if room >= _MIN_CLIPPED_CHARS:
            block += f"\n- {_clip(text, room + 1)}"
        break

    # Nothing fit after the header: no block at all, never a bare header.
    if block == _PERSONA_HEADER:
        return ""
    return block


def build_system_prompt(persona_block: str) -> str:
    """``SYSTEM_PROMPT`` plus the optional persona section.

    An empty ``persona_block`` returns ``SYSTEM_PROMPT`` unchanged, so a user
    who has never distilled gets exactly the pre-persona prompt.
    """
    if not persona_block:
        return SYSTEM_PROMPT
    return f"{SYSTEM_PROMPT}\n\n{persona_block}"


def _decode_json(content: str) -> object:
    """Parse the answer, tolerating a ```json fence a model may add anyway."""
    raw = content.strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].lstrip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    try:
        return json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise PermanentTaskError("reply response was not valid JSON") from exc


def parse_candidates(content: str) -> list[str]:
    """Candidate strings from a model answer, or a permanent error.

    Accepts a bare JSON array or an object with a ``candidates`` array (some
    providers like a named key). Blank items are dropped; a non-string item is
    a contract error. An empty result is a permanent failure: storing nothing
    would look like a successful generation.
    """
    data = _decode_json(content)
    if isinstance(data, dict):
        data = data.get("candidates")
    if not isinstance(data, list):
        raise PermanentTaskError("reply response was not a JSON array")

    cleaned: list[str] = []
    for item in data:
        if not isinstance(item, str):
            raise PermanentTaskError("reply candidate is not a string")
        text = item.strip()
        if text:
            cleaned.append(text)

    if not cleaned:
        raise PermanentTaskError("reply response contained no candidates")
    return cleaned


def _insert_candidate(
    session: Session,
    event: Event,
    request_id: str,
    content: str,
    result: model_gateway.ModelResult,
) -> int | None:
    """Insert one candidate; ``None`` when the unique index skipped it."""
    stmt = (
        pg_insert(ReplyCandidate)
        .values(
            event_id=event.id,
            request_id=request_id,
            content=content,
            provider=result.provider,
            model=result.model,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            used_memory_ids=[],
        )
        .on_conflict_do_nothing()
        .returning(ReplyCandidate.id)
    )
    return session.execute(stmt).scalar_one_or_none()


def run(session: Session, task: Task) -> ReplyGenerationResult:
    """Generate and store candidates for the task's event; does not commit."""
    event = _load_event(session, task)
    request_id = _request_id(task)
    analysis = _latest_analysis(session, event.id)
    persona_block = build_persona_block(session, event.user_id)

    result = model_gateway.generate(
        build_system_prompt(persona_block),
        build_user_prompt(event, analysis),
    )
    candidates = parse_candidates(result.content)

    candidate_ids: list[int] = []
    skipped = 0
    for content in candidates:
        candidate_id = _insert_candidate(
            session, event, request_id, content, result
        )
        if candidate_id is None:
            skipped += 1
        else:
            candidate_ids.append(candidate_id)

    session.flush()

    logger.info(
        "reply candidates stored event_id=%s request_id=%s inserted=%d skipped=%d",
        event.id,
        request_id,
        len(candidate_ids),
        skipped,
    )

    return ReplyGenerationResult(
        event_id=event.id,
        request_id=request_id,
        candidate_ids=candidate_ids,
        skipped=skipped,
        result_ref=f"reply_candidates:{event.id}:{request_id}",
    )
