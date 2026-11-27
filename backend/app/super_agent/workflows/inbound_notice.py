"""Instant notice: tell the owner a gateway message just arrived.

Sends the platform, the sender, and the first part of the message. Quiet
hours are checked here, at send time, so a message that arrives at 23:30 does
not appear at 08:01 as a stale ping — it is simply not announced; the daily
digest still covers it.

Silence over noise: an unreadable event, a missing chat id or quiet hours all
mean "sent nothing", and none of them fail the task.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import Session

from app.gateways import telegram
from app.models.event import Event
from app.models.source import DataSource
from app.models.task import Task
from app.notify import platform_label

logger = logging.getLogger(__name__)

#: Telegram allows 4096; keep the notice short on purpose.
MAX_CHARS = 300


@dataclass
class NoticeResult:
    """What the workflow produced; ``result_ref`` is what the task stores."""

    event_id: int
    sent: bool
    result_ref: str | None


def _settings():
    from app.config import settings

    return settings


def _send(chat_id: str, text: str) -> None:
    """Hand the notice to Telegram, and record that we did.

    The task records ``sent=True`` as soon as this returns, so without these
    lines a Telegram outage produced a "succeeded" task, no message, and
    nothing anywhere saying why. The text is deliberately not logged: it is the
    user's message content, and log files get copied around.
    """
    logger.info("inbound notice: sending %d chars to chat %s", len(text), chat_id)
    try:
        telegram.send_text(chat_id, text)
    except Exception:
        logger.warning(
            "inbound notice: send to chat %s failed", chat_id, exc_info=True
        )
        raise
    logger.info("inbound notice: sent to chat %s", chat_id)


def _zone() -> ZoneInfo:
    try:
        return ZoneInfo(_settings().notify_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def is_quiet(now: datetime) -> bool:
    """Is ``now`` inside the configured local quiet window?

    A window like 23 → 8 wraps past midnight; start == end disables it.
    """
    settings = _settings()
    start, end = settings.notify_quiet_start, settings.notify_quiet_end
    if start == end:
        return False
    hour = now.astimezone(_zone()).hour
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def run(session: Session, task: Task) -> NoticeResult:
    settings = _settings()
    payload = task.payload or {}
    event_id = int(payload.get("event_id") or 0)
    if not event_id or not (settings.notify_enabled and settings.notify_chat_id):
        return NoticeResult(event_id=event_id, sent=False, result_ref=None)

    event = session.get(Event, event_id)
    if event is None or event.deleted_at is not None:
        return NoticeResult(event_id=event_id, sent=False, result_ref=None)

    # The chat belongs to one account; another account's traffic must not land
    # in it (unset keeps the single-user behaviour).
    if settings.notify_user_id is not None and event.user_id != settings.notify_user_id:
        return NoticeResult(event_id=event_id, sent=False, result_ref=None)

    if is_quiet(datetime.now(timezone.utc)):
        return NoticeResult(event_id=event_id, sent=False, result_ref=None)

    platform = payload.get("platform")
    if not platform:
        source = session.get(DataSource, event.source_id)
        platform = source.kind if source is not None else None

    content = event.content.replace("\n", " ").strip()
    if len(content) > MAX_CHARS:
        content = content[:MAX_CHARS] + "…"
    who = event.chat_title or event.sender_name or event.sender
    text = f"📩 新消息（{platform_label(platform)}）\n来自：{who}\n{content}"
    _send(settings.notify_chat_id, text)
    return NoticeResult(
        event_id=event_id,
        sent=True,
        result_ref=f"inbound-notice:{event_id}",
    )
