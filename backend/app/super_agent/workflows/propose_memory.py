"""Memory-proposal workflow: one feedback in, one pending proposal (or none).

Pure function of ``(session, task)`` like the other workflows: it loads the
``reply_feedback`` named in the payload (and that feedback's event), asks the
model what durable memory the exchange suggests, stores it in
``memory_proposals`` and returns. It never commits — the worker owns the
transaction (design §3, rule 1).

The properties this task depends on:

* **V1 never writes ``memories``.** This workflow is the only producer of
  proposals; the only writer of an approved memory is the review endpoint.
* **Evidence is validated, not trusted.** The model may suggest
  ``source_event_ids``; each one must be an event that belongs to the same
  user, or it is dropped. The triggering event is always included, so a
  proposal always has at least one owned piece of evidence.
* **Duplicate pending proposals are skipped, not fatal.** The insert uses
  ``ON CONFLICT DO NOTHING`` against the partial index
  ``uq_memory_pending (user_id, md5(content)) WHERE status = 'pending'``.
  A rejected proposal is outside that predicate, so the same content can be
  proposed again later.
* **A malformed model answer is permanent.** Non-JSON, a non-object, a
  non-string ``memory`` or a non-list/non-integer ``source_event_ids`` raise
  :class:`~app.model_gateway.PermanentTaskError`; the worker fails the task
  on the first attempt instead of retrying a contract error three times.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app import model_gateway, usage
from app.model_gateway import PermanentTaskError
from app.models.event import Event
from app.models.memory_proposal import MemoryProposal
from app.models.reply_feedback import ReplyFeedback
from app.models.task import Task
from app.tasks import idempotency

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "你在为用户维护长期记忆。输入是一条聊天消息，以及用户最终选择了怎样的回复。\n"
    "判断标准只有一条：这件事以后回消息时还会用得上吗？只有「会」才写进记忆。\n"
    "\n"
    "值得记（举例，不是清单）：\n"
    "- 对方的稳定信息：称呼、家庭关系、工作、住处、身体状况、忌口与偏好；\n"
    "- 长期的习惯与偏好：「他周末一般回老家看外婆」「她不吃辣」；\n"
    "- 已经定下、之后会反复引用的计划或约定：「下周三去深圳出差三天」；\n"
    "- 回复里体现出的用户自己的偏好。\n"
    "\n"
    "不值得记（返回 null）：\n"
    "- 一次性的寒暄、确认、道谢；\n"
    "- 说完就过去的安排：「明天三点见」；\n"
    "- 没有具体事实的情绪发泄；\n"
    "- 只是把原话复述一遍，没有任何抽象。\n"
    "\n"
    "输出必须是一个 JSON 对象，只有两种形态：\n"
    '{"memory": "一句中文结论，第三人称，包含具体信息", "source_event_ids": [支持它的事件 id]}\n'
    '{"memory": null, "source_event_ids": []}\n'
    "\n"
    "规则：事实必须来自输入，不得编造；宁缺勿滥，但对方身上稳定的信息不要漏。"
)

_IDEMPOTENCY_PREFIX = "memory-proposal:"


@dataclass(frozen=True)
class ProposalResult:
    """What the workflow produced; ``result_ref`` is what the task stores."""

    feedback_id: int
    user_id: int
    proposal_ids: list[int]  # only the rows actually inserted
    skipped: int  # proposals the pending unique index swallowed
    result_ref: str


def _payload_value(task: Task, key: str) -> object:
    payload = task.payload or {}
    return payload.get(key)


def _feedback_id(task: Task) -> int:
    feedback_id = _payload_value(task, "feedback_id")
    if not isinstance(feedback_id, int) or isinstance(feedback_id, bool):
        raise PermanentTaskError("memory_proposal task payload has no feedback_id")
    return feedback_id


def _extractor_version(task: Task) -> str:
    """The version this task was created for.

    The payload wins when it carries one; otherwise parse the idempotency key
    (``memory-proposal:{feedback_id}:{version}``). The constant is the last
    resort so a hand-made task still records something sensible.
    """
    version = _payload_value(task, "extractor_version")
    if isinstance(version, str) and version:
        return version

    key = task.idempotency_key or ""
    if key.startswith(_IDEMPOTENCY_PREFIX):
        _, _, tail = key.partition(_IDEMPOTENCY_PREFIX)
        _feedback_part, sep, version_part = tail.rpartition(":")
        if sep and version_part:
            return version_part
    return idempotency.EXTRACTOR_VERSION


def _load_feedback(session: Session, task: Task) -> tuple[ReplyFeedback, Event]:
    feedback_id = _feedback_id(task)
    feedback = session.get(ReplyFeedback, feedback_id)
    if feedback is None:
        raise PermanentTaskError(f"reply_feedback {feedback_id} does not exist")

    event = session.get(Event, feedback.event_id)
    if event is None or event.deleted_at is not None:
        # A deleted event is not evidence; proposing from it would outlive
        # the user's deletion.
        raise PermanentTaskError(
            f"event {feedback.event_id} for feedback {feedback_id} is not available"
        )
    return feedback, event


def build_user_prompt(feedback: ReplyFeedback, event: Event) -> str:
    """The model input: the message, plus what the user did with the reply."""
    lines = [
        f"event_id: {event.id}",
        f"sender: {event.sender}",
        f"message: {event.content}",
        f"user_action: {feedback.action}",
    ]
    final_content = (feedback.final_content or "").strip()
    if final_content:
        lines.append(f"final_reply: {final_content}")
    return "\n".join(lines)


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
        raise PermanentTaskError("memory proposal response was not valid JSON") from exc


def parse_proposal(content: str) -> tuple[str | None, list[int]]:
    """``(memory, source_event_ids)`` from a model answer, or a permanent error."""
    data = _decode_json(content)
    if not isinstance(data, dict):
        raise PermanentTaskError("memory proposal response was not a JSON object")

    memory = data.get("memory")
    if memory is None:
        cleaned_memory: str | None = None
    elif isinstance(memory, str):
        cleaned_memory = memory.strip() or None
    else:
        raise PermanentTaskError("memory proposal 'memory' must be a string or null")

    raw_ids = data.get("source_event_ids")
    if raw_ids is None:
        return cleaned_memory, []
    if not isinstance(raw_ids, list):
        raise PermanentTaskError("memory proposal 'source_event_ids' must be an array")

    event_ids: list[int] = []
    for item in raw_ids:
        if not isinstance(item, int) or isinstance(item, bool):
            raise PermanentTaskError(
                "memory proposal 'source_event_ids' must contain integers"
            )
        event_ids.append(item)
    return cleaned_memory, event_ids


def _owned_event_ids(session: Session, user_id: int, candidate_ids: list[int]) -> list[int]:
    """Keep only ids of live events that belong to ``user_id``.

    The model's suggestion is untrusted input: an id for another user's event,
    a soft-deleted event or a non-existent one must never be stored as this
    proposal's evidence.
    """
    unique = sorted({event_id for event_id in candidate_ids if event_id > 0})
    if not unique:
        return []
    owned = set(
        session.execute(
            select(Event.id).where(
                Event.id.in_(unique),
                Event.user_id == user_id,
                Event.deleted_at.is_(None),
            )
        ).scalars()
    )
    dropped = len(unique) - len(owned)
    if dropped:
        logger.warning(
            "dropped %d source_event_ids not live events of user_id=%s",
            dropped,
            user_id,
        )
    return [event_id for event_id in unique if event_id in owned]


def run(session: Session, task: Task) -> ProposalResult:
    """Propose (or skip) one memory for the task's feedback; does not commit."""
    feedback, event = _load_feedback(session, task)
    version = _extractor_version(task)

    with usage.record_model_calls(event.user_id, "memory_proposal"):
        try:
            result = model_gateway.generate(
                SYSTEM_PROMPT,
                build_user_prompt(feedback, event),
                user_id=event.user_id,
            )
        except model_gateway.EmptyCompletion:
            # One retry before treating empty as "nothing to remember": a real
            # model sometimes returns nothing for a message that does carry a
            # durable fact, and dropping it silently would lose the memory.
            logger.info("memory proposal returned empty; retrying once")
            try:
                result = model_gateway.generate(
                    SYSTEM_PROMPT,
                    build_user_prompt(feedback, event),
                )
            except model_gateway.EmptyCompletion:
                result = None
        if result is None:
            # For this workflow an empty answer means exactly what
            # {"memory": null} means: nothing worth remembering. Empty is
            # retryable at the gateway, so letting it through burned three
            # calls and ended in a failed task for an ordinary message.
            logger.info(
                "memory proposal feedback_id=%s user_id=%s: empty answer, "
                "nothing to remember",
                feedback.id,
                event.user_id,
            )
            return ProposalResult(
                feedback_id=feedback.id,
                user_id=event.user_id,
                proposal_ids=[],
                skipped=0,
                result_ref=f"memory_proposals:{feedback.id}:{version}",
            )
    memory, suggested_ids = parse_proposal(result.content)

    proposal_ids: list[int] = []
    skipped = 0
    if memory is not None:
        # The triggering event is always evidence; model suggestions are
        # kept only when this user owns them.
        source_event_ids = sorted(
            {event.id, *_owned_event_ids(session, event.user_id, suggested_ids)}
        )
        stmt = (
            pg_insert(MemoryProposal)
            .values(
                user_id=event.user_id,
                # Whose conversation this came from: approval copies it onto
                # the memory, so a fact about one person stays theirs.
                contact_id=event.contact_id,
                content=memory,
                source_event_ids=source_event_ids,
                status="pending",
            )
            # Target the pending partial index explicitly: an unrelated
            # future unique violation on this table must not be swallowed.
            .on_conflict_do_nothing(
                index_elements=[MemoryProposal.user_id, text("md5(content)")],
                index_where=text("status = 'pending'"),
            )
            .returning(MemoryProposal.id)
        )
        proposal_id = session.execute(stmt).scalar_one_or_none()
        if proposal_id is None:
            skipped = 1
        else:
            proposal_ids.append(proposal_id)

    session.flush()

    logger.info(
        "memory proposal feedback_id=%s user_id=%s inserted=%d skipped=%d",
        feedback.id,
        event.user_id,
        len(proposal_ids),
        skipped,
    )

    return ProposalResult(
        feedback_id=feedback.id,
        user_id=event.user_id,
        proposal_ids=proposal_ids,
        skipped=skipped,
        result_ref=f"memory_proposals:{feedback.id}:{version}",
    )
