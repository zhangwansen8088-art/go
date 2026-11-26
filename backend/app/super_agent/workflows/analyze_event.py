"""Event-analysis workflow: one chat message in, ``{summary, intent}`` out.

This is a pure function of ``(session, task)``: it reads the event named in
the task payload, calls the model gateway once, stores the result in
``event_analysis`` and moves the event through its state machine. It never
commits — the worker owns the transaction (design §3, rule 1).

Three properties the rest of the pipeline depends on:

* **A redelivery cannot duplicate an analysis.** The insert is
  ``ON CONFLICT (event_id, pipeline_version) DO NOTHING``, so the unique
  constraint does the work and a duplicate delivery skips instead of raising
  or overwriting the first result.
* **A malformed model answer is permanent.** Missing JSON, a non-object, or
  no ``summary`` raise :class:`PermanentTaskError`; the worker fails the task
  on the first attempt instead of retrying a contract error three times. The
  exception text deliberately omits the model output.
* **Event status is driven only by task state.** ``mark_started`` (called in
  the claim transaction) moves ``received``/``analysis_failed`` to
  ``analyzing``; success moves to ``ready``; only a terminal failure moves to
  ``analysis_failed``. A retrying task never touches the event.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app import model_gateway, usage
from app.model_gateway import PermanentTaskError
from app.message_clip import clip_message
from app.models.event import Event
from app.models.event_analysis import EventAnalysis
from app.models.task import Task
from app.tasks import idempotency

logger = logging.getLogger(__name__)

#: Short on purpose: this runs once per imported message, not per reply.
SYSTEM_PROMPT = (
    "You analyze one chat message. Reply with JSON only, no prose and no code "
    "fences, using exactly these keys: "
    '"summary" (one concise sentence in the message\'s own language) and '
    '"intent" (a short label for what the sender wants, or null when unclear).'
)

#: Event statuses that mean "an analysis task is (re)starting".
_STARTABLE = ("received", "analysis_failed")

_IDEMPOTENCY_PREFIX = "event-analysis:"


@dataclass(frozen=True)
class AnalysisResult:
    """What the workflow produced; ``result_ref`` is what the task stores."""

    event_id: int
    pipeline_version: str
    summary: str
    intent: str | None
    analysis_id: int | None  # None when the row already existed
    result_ref: str


def _payload_event_id(task: Task) -> int | None:
    payload = task.payload or {}
    event_id = payload.get("event_id")
    return event_id if isinstance(event_id, int) else None


def _pipeline_version(task: Task) -> str:
    """The version this task was created for.

    The payload wins when it carries one; otherwise parse the idempotency key
    (``event-analysis:{event_id}:{version}``), whose shape is owned by
    :mod:`app.tasks.idempotency`. The constant is the last resort so a
    hand-made task still records something correct for the current build.
    """
    payload = task.payload or {}
    version = payload.get("pipeline_version")
    if isinstance(version, str) and version:
        return version

    key = task.idempotency_key or ""
    if key.startswith(_IDEMPOTENCY_PREFIX):
        _, _, tail = key.partition(_IDEMPOTENCY_PREFIX)
        event_part, sep, version_part = tail.rpartition(":")
        if sep and event_part and version_part:
            return version_part
    return idempotency.PIPELINE_VERSION


def _load_event(session: Session, task: Task) -> Event:
    event_id = _payload_event_id(task)
    if event_id is None:
        raise PermanentTaskError("event_analysis task payload has no event_id")
    event = session.get(Event, event_id)
    if event is None:
        raise PermanentTaskError(f"event {event_id} does not exist")
    return event


def build_user_prompt(event: Event) -> str:
    """The model input. One message, nothing else — kept deterministic."""
    return f"sender: {event.sender}\nmessage: {clip_message(event.content)}"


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
        # Never echo the model output: it may contain prompt-derived text.
        raise PermanentTaskError("analysis response was not valid JSON") from exc


def parse_analysis(content: str) -> tuple[str, str | None]:
    """``(summary, intent)`` from a model answer, or a permanent error."""
    data = _decode_json(content)
    if not isinstance(data, dict):
        raise PermanentTaskError("analysis response was not a JSON object")

    summary = data.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise PermanentTaskError("analysis response is missing a non-empty summary")

    intent = data.get("intent")
    if intent is not None and not isinstance(intent, str):
        raise PermanentTaskError("analysis intent must be a string or null")
    cleaned_intent = intent.strip() if isinstance(intent, str) else ""
    return summary.strip(), (cleaned_intent or None)


def mark_started(session: Session, task: Task) -> None:
    """Move the event to ``analyzing`` (called with the claim, before work).

    This runs in the *claim's* transaction, not the handler's, so a handler
    rollback cannot undo it. That is what keeps the event ``analyzing`` while
    its task is ``retrying`` (design §7, rule 1). Idempotent: an event that is
    already ``analyzing`` or ``ready`` is left alone.
    """
    event_id = _payload_event_id(task)
    if event_id is None:  # run() raises the permanent error later
        return
    event = session.get(Event, event_id)
    if event is None:
        return
    if event.status in _STARTABLE:
        event.status = "analyzing"
        session.flush()


def on_failure(session: Session, task: Task) -> None:
    """The task reached ``failed``: mark the event ``analysis_failed``.

    Only called for a terminal failure. A ``retrying`` task must not call
    this (design §7: retry does not change ``events.status``).
    """
    event_id = _payload_event_id(task)
    if event_id is None:
        return
    event = session.get(Event, event_id)
    if event is None:
        return
    event.status = "analysis_failed"
    session.flush()


def run(session: Session, task: Task) -> AnalysisResult:
    """Analyze the task's event; write the row and set the event ``ready``."""
    event = _load_event(session, task)
    version = _pipeline_version(task)

    with usage.record_model_calls(event.user_id, "event_analysis"):
        result = model_gateway.generate(
            SYSTEM_PROMPT,
            build_user_prompt(event),
            user_id=event.user_id,
        )
    summary, intent = parse_analysis(result.content)

    stmt = (
        pg_insert(EventAnalysis)
        .values(
            event_id=event.id,
            task_id=task.id,
            summary=summary,
            intent=intent,
            provider=result.provider,
            model=result.model,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            pipeline_version=version,
        )
        .on_conflict_do_nothing(index_elements=["event_id", "pipeline_version"])
        .returning(EventAnalysis.id)
    )
    analysis_id = session.execute(stmt).scalar_one_or_none()

    event.status = "ready"
    session.flush()

    logger.info(
        "event analysis stored event_id=%s pipeline_version=%s duplicate=%s",
        event.id,
        version,
        analysis_id is None,
    )

    return AnalysisResult(
        event_id=event.id,
        pipeline_version=version,
        summary=summary,
        intent=intent,
        analysis_id=analysis_id,
        result_ref=f"event_analysis:{event.id}:{version}",
    )
