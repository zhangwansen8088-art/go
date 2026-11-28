"""Resolve a message's sender to a contact, and scope memories by contact.

Three lookups, all cheap and deterministic:

* :func:`contact_for_event` — does ``(user, platform, sender)`` belong to a
  contact? The platform comes from the event's data source.
* :func:`contact_for_event_or_create` — the same lookup, except a private
  sender who has no contact yet gets one, so an incoming conversation always
  has a person to belong to.
* :func:`contact_memory_filter` — the SQL condition for "memories that apply to
  this contact": its own memories plus the global ones that apply everywhere.
  Global (``contact_id IS NULL``) memories are never hidden from anybody.

The contact is keyed by platform identity, never by the display name: two
people can both call themselves "阿明", and merging them would put one
stranger's facts into another's replies. A group message creates no contact —
a room is not a person.
"""

from __future__ import annotations

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.contact import Contact, ContactAccount
from app.models.event import Event
from app.models.source import DataSource

#: Matches the contacts API's cap; keeps a generated name displayable.
MAX_NAME_CHARS = 80


def contact_for_event(session: Session, event: Event) -> int | None:
    """The contact id behind ``event``'s sender, or ``None``. A read, never a write."""
    if event is None:
        return None
    identity = _platform_identity(session, event)
    if identity is None:
        return None
    return _lookup(session, *identity)


def _identity(session: Session, event: Event) -> tuple[int, str, str] | None:
    """``(user_id, platform, handle)`` a new contact can be created for.

    ``None`` for a group message: the room is stored, but a room is not a
    person, and one contact holding every member's facts is worse than none.
    """
    if event.chat_id or not event.sender:
        return None
    return _platform_identity(session, event)


def _platform_identity(session: Session, event: Event) -> tuple[int, str, str] | None:
    source = session.get(DataSource, event.source_id)
    platform = source.kind if source is not None else None
    if not platform:
        return None
    return event.user_id, platform, event.sender


def _lookup(session: Session, user_id: int, platform: str, handle: str) -> int | None:
    return session.execute(
        select(ContactAccount.contact_id).where(
            ContactAccount.user_id == user_id,
            ContactAccount.platform == platform,
            ContactAccount.handle == handle,
        )
    ).scalar_one_or_none()


def contact_for_event_or_create(session: Session, event: Event) -> int | None:
    """``contact_for_event``, creating the contact on a stranger's first message.

    The caller gets a contact for every private sender, so a reply and any
    memory learned from the exchange have a person to belong to.
    """
    if event is None:
        return None
    identity = _identity(session, event)
    if identity is None:
        return None
    user_id, platform, handle = identity
    return ensure_contact(session, user_id, platform, handle, event.sender_name)


def ensure_contact(
    session: Session,
    user_id: int,
    platform: str,
    handle: str,
    sender_name: str | None = None,
) -> int:
    """The contact for this platform identity, created if it does not exist.

    The single place contacts are ever created — both ingest and the backfill
    tool call it, so a name chosen today and one chosen for an old message
    cannot differ.

    A new contact starts at ``auto_reply_level`` 0: knowing who wrote does not
    mean the assistant may answer them.

    Concurrency: two deliveries from the same stranger can interleave. The
    account row is unique on ``(user_id, platform, handle)``, so the loser's
    insert fails and the winner's row is read instead — never a duplicate
    contact, never a shared one.
    """
    existing = _lookup(session, user_id, platform, handle)
    if existing is not None:
        return existing

    taken: list[str] = []
    for _ in range(3):
        try:
            with session.begin_nested():
                contact = Contact(
                    user_id=user_id,
                    display_name=_name_for(
                        session, user_id, handle, sender_name, taken
                    ),
                )
                session.add(contact)
                session.flush()
                session.add(
                    ContactAccount(
                        user_id=user_id,
                        contact_id=contact.id,
                        platform=platform,
                        handle=handle,
                    )
                )
                session.flush()
            return contact.id
        except IntegrityError:
            # Either another delivery created this identity first (return it),
            # or another contact took the name we picked (pick a new one).
            existing = _lookup(session, user_id, platform, handle)
            if existing is not None:
                return existing
            taken.append(_name_for(session, user_id, handle, sender_name, taken))
    raise RuntimeError(f"could not create a contact for handle {handle!r}")


def _name_for(
    session: Session, user_id: int, handle: str, sender_name: str | None, taken: list[str]
) -> str:
    """A display name for a stranger: their reported name, else their handle.

    ``uq_contacts_user_name`` is unique per account, so a second "阿明" would be
    rejected. On that collision the handle is appended — deterministic, and
    unique among contacts because an identity can only own one contact.
    """
    base = (sender_name or "").strip() or handle
    candidate = base
    if candidate in taken or _name_taken(session, user_id, candidate):
        candidate = f"{base}（{handle}）"
    if len(candidate) > MAX_NAME_CHARS:
        candidate = candidate[: MAX_NAME_CHARS - 1] + "…"
    return candidate


def _name_taken(session: Session, user_id: int, name: str) -> bool:
    return (
        session.execute(
            select(Contact.id).where(
                Contact.user_id == user_id, Contact.display_name == name
            )
        ).first()
        is not None
    )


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