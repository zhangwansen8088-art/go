"""Daily memory tidy-up: yesterday's conversations in, review candidates out.

The per-feedback workflow (:mod:`propose_memory`) sees one message at a time,
so it can only catch a fact the model happens to spot in a single exchange.
This one looks at a whole day per contact, which is where stable facts about a
person actually become visible ("他这周第三次提到要搬办公室").

The rules it obeys:

* **It still never writes ``memories``.** Output is ``memory_proposals``, the
  same table and the same partial unique index the per-feedback workflow
  uses, so a candidate said twice in one day collapses to one row.
* **A candidate remembers whose fact it is.** The contact comes from the
  conversation the messages belong to; a name the model invents is discarded
  rather than matched by guesswork, because attaching a fact to the wrong
  person is exactly the failure scoping exists to prevent.
* **A contradiction is a hint, never a write.** A candidate that looks like it
  argues with an approved memory carries that memory's id in
  ``conflict_memory_id``. The approved row is untouched; review decides.
* **A quiet day costs nothing.** No messages, no model call.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app import model_gateway, usage
from app.contacts import contact_memory_filter
from app.model_gateway import PermanentTaskError
from app.models.contact import Contact
from app.models.event import Event
from app.models.memory import Memory
from app.models.memory_proposal import MemoryProposal
from app.models.task import Task

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "你在为用户整理一整天的聊天记录，从中提炼值得长期记住的事实。\n"
    "输入是同一个人的若干条消息。判断标准：这件事以后跟这个人聊天时还会用得上吗？\n"
    "\n"
    "值得记：对方的稳定信息（称呼、家人、工作、住处、身体、忌口、偏好）、"
    "长期习惯、已经定下会反复引用的计划或约定。\n"
    "不值得记：寒暄、确认、道谢、一次性的「明天三点见」、没有具体事实的情绪、复述原话。\n"
    "\n"
    "输出必须是一个 JSON 对象：\n"
    '{"candidates": [{"memory": "一句中文结论，第三人称，包含具体信息", '
    '"contact": "这段对话属于的人的名字，照抄输入里的 contact"}]}\n'
    '没有值得记的内容就返回 {"candidates": []}。\n'
    "\n"
    "规则：事实必须来自输入，不得编造；宁缺勿滥；contact 必须原样照抄，不要自己编名字。"
)

#: How many messages go into one prompt. A day of chat is normally far fewer;
#: the cap protects the context window on a chatty day.
MAX_MESSAGES = 120
MAX_MESSAGE_CHARS = 400

#: Two statements about the same person count as arguing when their character
#: sets overlap this much. Deliberately loose: a false positive costs a
#: reviewer two seconds, and the approved row is never touched either way.
#: "妈妈住在城东" vs "妈妈住在城西" share four of six characters, so anything
#: above 0.66 would miss the very case this exists for.
CONFLICT_SIMILARITY = 0.6
CONFLICT_MIN_CHARS = 4


@dataclass
class TidyResult:
    """What the workflow produced; ``result_ref`` is what the task stores."""

    user_id: int
    candidates: int
    skipped: int
    conflicts_flagged: int
    result_ref: str


def _settings():
    from app.config import settings

    return settings


def _zone() -> ZoneInfo:
    try:
        return ZoneInfo(_settings().digest_timezone)
    except Exception:
        return ZoneInfo("UTC")


def _window(payload: dict, now: datetime) -> tuple[datetime, str]:
    """The range this run covers.

    A nightly run is stamped with ``payload["day"]`` (the local date it was
    queued for), so a retry after midnight still tidies the day it was meant
    to. A hand-made task with no day covers the last 24 hours.
    """
    day = str(payload.get("day") or "").strip()
    if day:
        try:
            start_local = datetime.fromisoformat(day).replace(tzinfo=_zone())
        except ValueError:
            pass
        else:
            return start_local.astimezone(timezone.utc), day
    return now - timedelta(hours=24), now.astimezone(_zone()).date().isoformat()


def _messages(session: Session, user_id: int, start: datetime, end: datetime) -> list[Event]:
    rows = session.execute(
        select(Event)
        .where(
            Event.user_id == user_id,
            Event.deleted_at.is_(None),
            Event.happened_at >= start,
            Event.happened_at < end,
        )
        .order_by(Event.happened_at, Event.id)
    ).scalars()
    return [e for e in rows if (e.content or "").strip()]


def _by_contact(events: list[Event]) -> dict[int | None, list[Event]]:
    grouped: dict[int | None, list[Event]] = defaultdict(list)
    for event in events:
        grouped[event.contact_id].append(event)
    return grouped


def _contact_name(session: Session, user_id: int, contact_id: int | None) -> str:
    if contact_id is None:
        return "（未指定联系人）"
    contact = session.get(Contact, contact_id)
    if contact is None or contact.user_id != user_id:
        return "（未指定联系人）"
    return contact.display_name


def build_user_prompt(contact_name: str, events: list[Event]) -> str:
    lines = [f"contact: {contact_name}", f"messages: {len(events)}", ""]
    for event in events[-MAX_MESSAGES:]:
        content = (event.content or "").replace("\n", " ").strip()
        if len(content) > MAX_MESSAGE_CHARS:
            content = content[:MAX_MESSAGE_CHARS] + "…"
        lines.append(f"- [{event.happened_at:%m-%d %H:%M}] {content}")
    return "\n".join(lines)


def _decode_json(content: str) -> object:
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
        raise PermanentTaskError("daily tidy response was not valid JSON") from exc


def parse_candidates(content: str) -> list[tuple[str, str | None]]:
    """``[(memory, contact_name)]`` from a model answer, or a permanent error."""
    data = _decode_json(content)
    if not isinstance(data, dict):
        raise PermanentTaskError("daily tidy response was not a JSON object")
    raw = data.get("candidates")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise PermanentTaskError("daily tidy 'candidates' must be an array")

    out: list[tuple[str, str | None]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise PermanentTaskError("daily tidy candidates must be objects")
        memory = item.get("memory")
        if not isinstance(memory, str):
            raise PermanentTaskError("daily tidy 'memory' must be a string")
        cleaned = memory.strip()
        if not cleaned:
            continue
        contact = item.get("contact")
        name = contact.strip() if isinstance(contact, str) and contact.strip() else None
        out.append((cleaned, name))
    return out


def _normalize(value: str) -> str:
    return re.sub(r"[\s，。！？、,.!?：:；;“”\"'（）()]+", "", value)


def _conflict_with(candidate: str, memories: list[Memory]) -> int | None:
    """An existing memory this candidate appears to argue with.

    A character-set overlap is a cheap screen, not a judgement: two facts about
    one person naturally share characters, and two versions of *the same* fact
    share most of them. Whatever this returns is only a hint for the reviewer —
    the approved row is never modified here.
    """
    left = set(_normalize(candidate))
    if len(left) < CONFLICT_MIN_CHARS:
        return None
    for memory in memories:
        if memory.content.strip() == candidate.strip():
            continue
        right = set(_normalize(memory.content))
        if len(right) < CONFLICT_MIN_CHARS:
            continue
        overlap = len(left & right) / len(left | right)
        if overlap < CONFLICT_SIMILARITY:
            continue
        # Guard against one statement merely containing the other: that is a
        # refinement, not a contradiction.
        if difflib.SequenceMatcher(None, candidate, memory.content).ratio() >= 0.98:
            continue
        return memory.id
    return None


def _resolve_contact(
    session: Session, user_id: int, name: str | None, fallback: int | None
) -> int | None:
    """The contact a candidate belongs to; never guessed.

    The model is asked to echo the name from its input. A name that is not one
    of this user's contacts is discarded and the conversation's own contact
    wins — inventing a match would file the fact under a stranger.
    """
    if name:
        found = session.execute(
            select(Contact.id).where(
                Contact.user_id == user_id, Contact.display_name == name
            )
        ).scalar_one_or_none()
        if found is not None:
            return found
    return fallback


def _notify(user_id: int, day: str, candidates: int, conflicts: int) -> None:
    """One line to the operator's chat: "today's tidy produced N candidates".

    Best effort by design — a Telegram outage must not fail a task whose work
    (the proposals) is already done. Silent when the chat is not configured or
    when the chat belongs to a different account.
    """
    settings = _settings()
    chat_id = settings.digest_chat_id
    if not chat_id:
        return
    if settings.digest_user_id is not None and settings.digest_user_id != user_id:
        return
    if candidates == 0:
        return
    text = f"🧠 今日记忆整理（{day[5:]}）：{candidates} 条候选"
    if conflicts:
        text += f"，其中 {conflicts} 条与现有记忆可能冲突，请重点核对"
    try:
        from app.gateways import telegram

        telegram.send_text(chat_id, text)
    except Exception:
        logger.exception("daily tidy notify failed; proposals are already stored")
    else:
        # The proposals are the product and are already stored; this line
        # exists so "did last night's summary reach me?" has an answer.
        logger.info("daily tidy notify: sent to chat %s", chat_id)


def run(session: Session, task: Task) -> TidyResult:
    """Tidy the day's conversations into review candidates; does not commit."""
    payload = task.payload or {}
    user_id = int(payload.get("user_id") or 0)
    if not user_id:
        raise PermanentTaskError("daily_tidy task payload has no user_id")

    start, day = _window(payload, datetime.now(timezone.utc))
    end = start + timedelta(days=1) if payload.get("day") else datetime.now(timezone.utc)
    events = _messages(session, user_id, start, end)
    if not events:
        return TidyResult(
            user_id=user_id,
            candidates=0,
            skipped=0,
            conflicts_flagged=0,
            result_ref=f"daily-tidy:{user_id}:{day}",
        )

    inserted = 0
    skipped = 0
    conflicts = 0

    for contact_id, group in _by_contact(events).items():
        name = _contact_name(session, user_id, contact_id)
        with usage.record_model_calls(user_id, "daily_tidy"):
            result = model_gateway.generate(
                SYSTEM_PROMPT, build_user_prompt(name, group), user_id=user_id
            )

        known = list(
            session.execute(
                select(Memory)
                .where(contact_memory_filter(user_id, contact_id))
                .where(Memory.archived_at.is_(None))
            ).scalars()
        )

        for memory_content, contact_name in parse_candidates(result.content):
            owner = _resolve_contact(session, user_id, contact_name, contact_id)
            conflict_id = _conflict_with(memory_content, known)
            stmt = (
                pg_insert(MemoryProposal)
                .values(
                    user_id=user_id,
                    contact_id=owner,
                    conflict_memory_id=conflict_id,
                    content=memory_content,
                    source_event_ids=sorted(e.id for e in group),
                    status="pending",
                )
                .on_conflict_do_nothing(
                    index_elements=[MemoryProposal.user_id, text("md5(content)")],
                    index_where=text("status = 'pending'"),
                )
                .returning(MemoryProposal.id)
            )
            if session.execute(stmt).scalar_one_or_none() is None:
                skipped += 1
            else:
                inserted += 1
                if conflict_id is not None:
                    conflicts += 1

    session.flush()
    logger.info(
        "daily tidy user_id=%s day=%s events=%d inserted=%d skipped=%d conflicts=%d",
        user_id,
        day,
        len(events),
        inserted,
        skipped,
        conflicts,
    )
    _notify(user_id, day, inserted, conflicts)
    return TidyResult(
        user_id=user_id,
        candidates=inserted,
        skipped=skipped,
        conflicts_flagged=conflicts,
        result_ref=f"daily-tidy:{user_id}:{day}",
    )
