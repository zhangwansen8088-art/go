"""Daily digest: one Telegram message about today's messages and memory queue.

Deliberately template-built rather than model-written: a summary of what
arrived today is a counting problem, and running a model for it would add
cost, latency and a failure mode for no gain. If the model is wanted later,
this is the one place to change.

Silence is the default on a quiet day — no events means no message, so the
digest never becomes noise.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.gateways import telegram
from app.models.event import Event
from app.models.memory import Memory
from app.models.memory_proposal import MemoryProposal
from app.models.task import Task

#: Telegram's limit is 4096 characters; leave room for the truncation marker.
MAX_CHARS = 3900
#: How many messages are quoted in the body.
PREVIEW_COUNT = 8
PREVIEW_CHARS = 60


@dataclass
class DigestResult:
    """What the workflow produced; ``result_ref`` is what the task stores."""

    user_id: int
    event_count: int
    sent: bool
    result_ref: str | None


def _send(chat_id: str, text: str) -> None:
    telegram.send_text(chat_id, text)


def _settings():
    # Imported lazily: this module is reachable from the worker's import
    # graph, and app.config must not be built before the test fixture sets
    # DATABASE_URL.
    from app.config import settings

    return settings


def _zone() -> ZoneInfo:
    try:
        return ZoneInfo(_settings().digest_timezone)
    except Exception:
        return ZoneInfo("UTC")


def _local_midnight_utc(now: datetime) -> tuple[datetime, str]:
    local = now.astimezone(_zone())
    start = datetime.combine(local.date(), time.min, tzinfo=_zone())
    return start.astimezone(timezone.utc), local.date().isoformat()


def _compose(day: str, events: list[Event], pending: int, new_memories: int) -> str:
    senders = Counter(event.sender for event in events)
    lines = [f"🌙 今日摘要（{day[5:]}）", f"今天有 {len(events)} 条新消息，来自 {len(senders)} 个发送人："]
    for sender, count in senders.most_common(5):
        lines.append(f"· {sender} {count} 条")

    lines.append("")
    lines.append("最近几条：")
    for event in events[-PREVIEW_COUNT:]:
        content = event.content.replace("\n", " ").strip()
        if len(content) > PREVIEW_CHARS:
            content = content[:PREVIEW_CHARS] + "…"
        lines.append(f"· {event.sender}：{content}")

    lines.append("")
    lines.append(f"待审核记忆 {pending} 条 · 今天新增记忆 {new_memories} 条")
    text = "\n".join(lines)
    if len(text) > MAX_CHARS:
        text = text[: MAX_CHARS - 1] + "…"
    return text


def run(session: Session, task: Task) -> DigestResult:
    """Send today's digest for the task's user; never fails on an empty day."""
    payload = task.payload or {}
    user_id = int(payload.get("user_id") or 0)
    chat_id = _settings().digest_chat_id
    if not user_id or not chat_id:
        return DigestResult(user_id=user_id, event_count=0, sent=False, result_ref=None)

    start, day = _local_midnight_utc(datetime.now(timezone.utc))
    events = list(
        session.execute(
            select(Event)
            .where(
                Event.user_id == user_id,
                Event.deleted_at.is_(None),
                Event.happened_at >= start,
            )
            .order_by(Event.happened_at, Event.id)
        ).scalars()
    )
    if not events:
        return DigestResult(user_id=user_id, event_count=0, sent=False, result_ref=None)

    pending = session.execute(
        select(func.count())
        .select_from(MemoryProposal)
        .where(MemoryProposal.user_id == user_id, MemoryProposal.status == "pending")
    ).scalar_one()
    new_memories = session.execute(
        select(func.count())
        .select_from(Memory)
        .where(
            Memory.user_id == user_id,
            Memory.archived_at.is_(None),
            Memory.approved_at >= start,
        )
    ).scalar_one()

    _send(chat_id, _compose(day, events, pending, new_memories))
    return DigestResult(
        user_id=user_id,
        event_count=len(events),
        sent=True,
        result_ref=f"daily-digest:{user_id}:{day}",
    )
