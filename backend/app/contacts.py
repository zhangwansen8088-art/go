"""Resolve a message's sender to a contact, and scope memories by contact.

Two lookups, both cheap and deterministic:

* :func:`contact_for_event` — does ``(user, platform, sender)`` belong to a
  contact? The platform comes from the event's data source. Unresolved senders
  return ``None``; nothing breaks, the message simply has no profile.
* :func:`contact_memory_filter` — the SQL condition for "memories that apply to
  this contact": its own memories plus the global ones that apply everywhere.
  Global (``contact_id IS NULL``) memories are never hidden from anybody.

Resolution is a read, never a write: mapping a sender to a contact is the
operator's decision (via the contacts API), not something the assistant infers.
Guessing here would quietly put a stranger's facts into a client's replies.
"""

from __future__ import annotations

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models.contact import Contact, ContactAccount
from app.models.event import Event
from app.models.source import DataSource


def contact_for_event(session: Session, event: Event) -> int | None:
    """The contact id behind ``event``'s sender, or ``None``."""
    if event is None:
        return None
    source = session.get(DataSource, event.source_id)
    platform = source.kind if source is not None else None
    if not platform:
        return None
    return session.execute(
        select(ContactAccount.contact_id).where(
            ContactAccount.user_id == event.user_id,
            ContactAccount.platform == platform,
            ContactAccount.handle == event.sender,
        )
    ).scalar_one_or_none()


def contact_memory_filter(user_id: int, contact_id: int | None):
    """SQL condition for the memories that apply in this conversation.

    With no contact, only global memories apply; with one, its own memories come
    too. Ownership is always part of the condition — the contact id alone is
    not proof the caller may read those rows.
    """
    from app.models.memory import Memory

    ownership = Memory.user_id == user_id
    if contact_id is None:
        return ownership & Memory.contact_id.is_(None)
    return ownership & or_(Memory.contact_id.is_(None), Memory.contact_id == contact_id)


def contacts_for_user(session: Session, user_id: int) -> list[Contact]:
    return list(
        session.execute(
            select(Contact).where(Contact.user_id == user_id).order_by(Contact.display_name)
        ).scalars()
    )


def accounts_for(session: Session, user_id: int, contact_ids: list[int]) -> dict[int, list[ContactAccount]]:
    if not contact_ids:
        return {}
    rows = session.execute(
        select(ContactAccount)
        .where(
            ContactAccount.user_id == user_id,
            ContactAccount.contact_id.in_(contact_ids),
        )
        .order_by(ContactAccount.platform, ContactAccount.handle)
    ).scalars()
    out: dict[int, list[ContactAccount]] = {cid: [] for cid in contact_ids}
    for row in rows:
        out.setdefault(row.contact_id, []).append(row)
    return out