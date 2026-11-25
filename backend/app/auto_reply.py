"""Decide whether an inbound message deserves an automatic-reply task.

Runs inside the webhook's transaction, right after the event is stored, so the
decision reads only what is already committed and never blocks the delivery:
the task is queued (or not) and the webhook returns 200 either way.

A message gets a task only when every one of these is true:

* ``AUTO_REPLY_ENABLED`` is on — the deployment-wide switch;
* the message resolves to a contact (``events.contact_id``);
* that contact's ``auto_reply_level`` is ≥ 1;
* the message is not from a group chat.

The level is re-checked by the workflow when the task runs. A contact demoted
between queueing and execution therefore drafts instead of sending, which is
the safe direction for a stale decision.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.models.contact import Contact
from app.models.event import Event
from app.models.task import Task
from app.tasks.create import create_task


def _settings():
    from app.config import settings

    return settings


def queue_if_eligible(session: Session, event: Event) -> Task | None:
    """Queue this event's automatic reply if every condition holds."""
    if not _settings().auto_reply_enabled:
        return None
    if event.contact_id is None:
        return None
    # A group chat is a room, not a person: any reply there is read by people
    # the memory scoping was never meant for.
    if (event.chat_id or "").strip():
        return None

    contact = session.get(Contact, event.contact_id)
    if contact is None or contact.user_id != event.user_id:
        return None
    if contact.auto_reply_level < 1:
        return None

    return create_task(
        session,
        "auto_reply",
        f"auto-reply:{event.id}",
        {"user_id": event.user_id, "event_id": event.id},
    )
