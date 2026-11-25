"""Contact CRUD: who is this person, and which accounts are theirs.

The operator decides the mapping. Nothing here infers a contact from message
text — a wrong guess would put one person's facts into another's replies, and
that is exactly the failure this layer exists to prevent.

Identity rules:
* ``(user_id, display_name)`` is unique — two contacts with one name would make
  every later choice ambiguous.
* ``(user_id, platform, handle)`` is unique — one platform identity belongs to
  one contact, so resolving a sender is a single lookup with no tie-breaking.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import auth, contacts
from app.db import get_session
from app.models.contact import Contact, ContactAccount
from app.models.memory import Memory
from app.models.user import User

router = APIRouter(prefix="/api/contacts", tags=["contacts"])


class AccountIn(BaseModel):
    platform: str = Field(max_length=32)
    handle: str = Field(max_length=128)


class CreateContactRequest(BaseModel):
    user_id: int
    display_name: str = Field(max_length=80)
    relation: str | None = Field(default=None, max_length=32)
    note: str | None = Field(default=None, max_length=500)
    auto_reply_level: int = Field(default=0, ge=0, le=2)
    accounts: list[AccountIn] = Field(default_factory=list)


class UpdateContactRequest(BaseModel):
    user_id: int
    display_name: str | None = Field(default=None, max_length=80)
    relation: str | None = Field(default=None, max_length=32)
    note: str | None = Field(default=None, max_length=500)
    auto_reply_level: int | None = Field(default=None, ge=0, le=2)


def _serialize(contact: Contact, accounts: list[ContactAccount]) -> dict[str, object]:
    return {
        "id": contact.id,
        "display_name": contact.display_name,
        "relation": contact.relation,
        "note": contact.note,
        "auto_reply_level": contact.auto_reply_level,
        "created_at": contact.created_at,
        "accounts": [
            {"platform": a.platform, "handle": a.handle} for a in accounts
        ],
    }


def _load_owned(session: Session, contact_id: int, user_id: int) -> Contact:
    contact = session.get(Contact, contact_id)
    # Another account's contact is indistinguishable from a missing one.
    if contact is None or contact.user_id != user_id:
        raise HTTPException(status_code=404, detail="contact not found")
    return contact


def _attach_account(session: Session, user_id: int, contact: Contact, body: AccountIn) -> None:
    platform = body.platform.strip().lower()
    handle = body.handle.strip()
    if not platform or not handle:
        raise HTTPException(status_code=422, detail="platform and handle are required")
    taken = session.execute(
        select(ContactAccount.contact_id).where(
            ContactAccount.user_id == user_id,
            ContactAccount.platform == platform,
            ContactAccount.handle == handle,
        )
    ).scalar_one_or_none()
    if taken is not None and taken != contact.id:
        raise HTTPException(
            status_code=409, detail="this account already belongs to another contact"
        )
    if taken is None:
        session.add(
            ContactAccount(
                user_id=user_id,
                contact_id=contact.id,
                platform=platform,
                handle=handle,
            )
        )


@router.get("")
def list_contacts(
    user_id: int, session: Session = Depends(get_session)
) -> list[dict[str, object]]:
    rows = contacts.contacts_for_user(session, user_id)
    accounts = contacts.accounts_for(session, user_id, [c.id for c in rows])
    return [_serialize(c, accounts.get(c.id, [])) for c in rows]


@router.post("", status_code=201)
def create_contact(
    body: CreateContactRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    auth.ensure_self(body.user_id, request)
    name = body.display_name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="display_name must not be empty")

    contact = Contact(
        user_id=body.user_id,
        display_name=name,
        relation=(body.relation or "").strip() or None,
        note=(body.note or "").strip() or None,
        auto_reply_level=body.auto_reply_level,
    )
    try:
        with session.begin_nested():
            session.add(contact)
            session.flush()
    except IntegrityError:
        raise HTTPException(
            status_code=409, detail="a contact with this name already exists"
        ) from None

    for account in body.accounts:
        _attach_account(session, body.user_id, contact, account)
    session.commit()
    accounts = contacts.accounts_for(session, body.user_id, [contact.id])
    return _serialize(contact, accounts.get(contact.id, []))


@router.patch("/{contact_id}")
def update_contact(
    contact_id: int,
    body: UpdateContactRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    auth.ensure_self(body.user_id, request)
    contact = _load_owned(session, contact_id, body.user_id)
    if body.display_name is not None:
        name = body.display_name.strip()
        if not name:
            raise HTTPException(status_code=422, detail="display_name must not be empty")
        contact.display_name = name
    if body.relation is not None:
        contact.relation = body.relation.strip() or None
    if body.note is not None:
        contact.note = body.note.strip() or None
    if body.auto_reply_level is not None:
        contact.auto_reply_level = body.auto_reply_level
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(
            status_code=409, detail="a contact with this name already exists"
        ) from None
    accounts = contacts.accounts_for(session, body.user_id, [contact.id])
    return _serialize(contact, accounts.get(contact.id, []))


@router.post("/{contact_id}/accounts")
def add_account(
    contact_id: int,
    body: AccountIn,
    request: Request,
    user_id: int = Query(...),
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Attach another platform identity to an existing contact."""
    auth.ensure_self(user_id, request)
    contact = _load_owned(session, contact_id, user_id)
    _attach_account(session, user_id, contact, body)
    session.commit()
    accounts = contacts.accounts_for(session, user_id, [contact.id])
    return _serialize(contact, accounts.get(contact.id, []))


@router.get("/{contact_id}")
def get_contact(
    contact_id: int,
    user_id: int,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    contact = _load_owned(session, contact_id, user_id)
    accounts = contacts.accounts_for(session, user_id, [contact.id])

    memory_count = session.execute(
        select(Memory.id).where(
            Memory.user_id == user_id, Memory.contact_id == contact.id
        )
    ).scalars().all()
    payload = _serialize(contact, accounts.get(contact.id, []))
    payload["memory_count"] = len(memory_count)
    return payload


@router.delete("/{contact_id}")
def delete_contact(
    contact_id: int,
    user_id: int,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Unlink a contact: its memories become global, its messages anonymous.

    The rows survive on purpose. Deleting the person should not silently delete
    what was learned about them, and it certainly must not delete the messages
    they sent — both stay, detached, so the operator can decide next.
    """
    auth.ensure_self(user_id, request)
    contact = _load_owned(session, contact_id, user_id)

    for memory in session.execute(
        select(Memory).where(
            Memory.user_id == user_id, Memory.contact_id == contact.id
        )
    ).scalars():
        memory.contact_id = None
    from app.models.event import Event

    for event in session.execute(
        select(Event).where(Event.user_id == user_id, Event.contact_id == contact.id)
    ).scalars():
        event.contact_id = None
    for account in session.execute(
        select(ContactAccount).where(
            ContactAccount.user_id == user_id, ContactAccount.contact_id == contact.id
        )
    ).scalars():
        session.delete(account)
    session.delete(contact)
    session.commit()
    return {"deleted": True, "contact_id": contact_id}


def resolve_user(session: Session, user_id: int) -> User | None:
    return session.get(User, user_id)