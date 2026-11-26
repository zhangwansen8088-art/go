"""Daily digest: one Telegram message about today's messages and memory queue.

Deliberately template-built rather than model-written: a summary of what
arrived today is a counting problem, and running a model for it would add
cost, latency and a failure mode for no gain. If the model is wanted later,
this is the one place to change.

Silence is the default on a quiet day — no events means no message, so the
digest never becomes noise.
"""

from __future__ import annotations

import logging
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

logger = logging.getLogger(__name__)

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
    """Hand the digest to Telegram, and record that we did.

    The task row says ``succeeded`` whenever this workflow returned, so without
    these two lines "did my summary go out?" was only answerable by opening
    Telegram — and an outage looked the same as a quiet day.
    """
    logger.info("digest: sending %d chars to chat %s", len(text), chat_id)
    try:
        telegram.send_text(chat_id, text)
    except Exception:
        logger.warning("digest: send to chat %s failed", chat_id, exc_info=True)
        raise
    logger.info("digest: sent to chat %s", chat_id)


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


def _now() -> datetime:
    """Indirection so a test can pin the clock."""
    return datetime.now(timezone.utc)


def run(session: Session, task: Task) -> DigestResult:
    """Send the digest for the day the task was queued for.

    A retry or a backlog can land after local midnight; "today" at processing
    time would then silently skip the whole day the task was created for. The
    queue stamps ``payload["day"]`` (local date), and that day wins.
    """
    payload = task.payload or {}
    user_id = int(payload.get("user_id") or 0)
    chat_id = _settings().digest_chat_id
    if not user_id or not chat_id:
        return DigestResult(user_id=user_id, event_count=0, sent=False, result_ref=None)

    day_from_task = str(payload.get("day") or "").strip()
    if day_from_task:
        try:
            day_start = datetime.fromisoformat(day_from_task).replace(
                tzinfo=_zone()
            )
        except ValueError:
            day_start, _ = _local_midnight_utc(_now())
        else:
            start, day = day_start.astimezone(timezone.utc), day_from_task
    else:
        start, day = _local_midnight_utc(_now())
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
