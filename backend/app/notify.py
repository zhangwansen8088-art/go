"""Enqueue an instant notice for one inbound gateway message.

Only an *enqueue* happens in the webhook's transaction: the platform must get
its 200 quickly, and a notice failing to send must never fail the delivery.
The worker sends it (see ``app.super_agent.workflows.inbound_notice``).

The key ``inbound-notice:{event_id}`` makes a redelivered webhook harmless:
``external_id`` dedupe skips the event itself, and even a double queue would
still be one task.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.models.event import Event
from app.models.task import Task
from app.tasks.create import create_task


def _settings():
    from app.config import settings

    return settings


def platform_label(platform: str | None) -> str:
    return {
        "telegram": "Telegram",
        "whatsapp": "WhatsApp",
        "facebook": "Messenger",
        "import": "导入",
    }.get(platform or "", platform or "未知来源")


def queue_notice(session: Session, event: Event, platform: str | None) -> Task | None:
    """Queue the notice for ``event`` if notices are switched on."""
    settings = _settings()
    if not (settings.notify_enabled and settings.notify_chat_id):
        return None
    return create_task(
        session,
        "inbound_notice",
        f"inbound-notice:{event.id}",
        {"event_id": event.id, "platform": platform},
    )
