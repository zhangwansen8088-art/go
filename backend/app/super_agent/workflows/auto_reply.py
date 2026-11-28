"""Automatic reply: one inbound message in, at most one message sent back.

This is the only workflow that can produce an outgoing message in the user's
name, so every guard lives here where the decision is made at execution time —
not at queueing time, when the situation may since have changed.

The flow:

1. Read the level again. ``0`` does nothing at all; ``1`` generates a draft and
   returns without sending; ``2`` may send.
2. Generate candidates through the same :mod:`generate_reply` code path the
   manual button uses, so a draft and an automatic message differ only in who
   pressed send.
3. Before sending, four guards, each of which downgrades to a draft rather
   than failing the task:

   * the message is from a group chat;
   * local time is inside the quiet window;
   * the user already had ``auto_reply_hourly_cap`` sends in the last hour;
   * the contact has a pending proposal that argues with an approved memory.

4. Send exactly once. A provider error is recorded as ``failed`` and **not
   retried** — a retry is a second message to the same person.

The task therefore always succeeds once the draft exists. A guard firing is not
an error: it is the feature working, and the user still gets the candidate in
the console.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import model_gateway, usage
from app.model_gateway import PermanentTaskError
from app.models.contact import Contact
from app.models.event import Event
from app.models.memory_proposal import MemoryProposal
from app.models.outbound_message import OutboundMessage
from app.models.task import Task
from app.super_agent.workflows import generate_reply

logger = logging.getLogger(__name__)


@dataclass
class AutoReplyResult:
    """What the workflow produced; ``result_ref`` is what the task stores."""

    user_id: int
    event_id: int
    sent: bool
    reason: str | None
    outbound_id: int | None
    candidate_ids: list[int]
    result_ref: str


def _settings():
    from app.config import settings

    return settings


def _now() -> datetime:
    """Indirection so a test can pin the clock."""
    return datetime.now(timezone.utc)


def _zone() -> ZoneInfo:
    try:
        return ZoneInfo(_settings().digest_timezone)
    except Exception:
        return ZoneInfo("UTC")


def _send(
    platform: str,
    to_handle: str,
    text: str,
    image: bytes | None = None,
    account=None,
) -> dict:
    """Send through the platform's gateway; raises on failure.

    A module-level indirection so tests can capture sends without a network.
    When ``image`` is given the text becomes its caption; Messenger has no
    image-with-caption form that this deployment relies on, so it is sent as
    the caption only when the image path is used there too.

    ``account`` is the resolved Meta credentials for this user. Omitting it
    falls back to ``.env``, which is the pre-existing behaviour and what an
    unconfigured deployment still needs.
    """
    if platform == "telegram":
        from app.gateways import telegram

        if image is not None:
            return telegram.send_photo(to_handle, image, text)
        return telegram.send_text(to_handle, text)
    if platform == "whatsapp":
        from app.gateways import meta

        if image is not None:
            return meta.send_whatsapp_photo(to_handle, image, text, account=account)
        return meta.send_whatsapp(to_handle, text, account=account)
    if platform == "facebook":
        from app.gateways import meta

        if image is not None:
            return meta.send_messenger_photo(to_handle, image, text, account=account)
        return meta.send_messenger(to_handle, text, account=account)
    raise RuntimeError(f"no sender for platform {platform!r}")


def _quiet_now(now: datetime) -> bool:
    """True when local time is inside the quiet window.

    ``start == end`` disables quiet hours, matching the notice setting.
    """
    settings = _settings()
    start, end = settings.auto_reply_quiet_start, settings.auto_reply_quiet_end
    if start == end:
        return False
    hour = now.astimezone(_zone()).hour
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end  # wraps past midnight


def _recent_sends(session: Session, user_id: int, now: datetime) -> int:
    return session.execute(
        select(func.count())
        .select_from(OutboundMessage)
        .where(
            OutboundMessage.user_id == user_id,
            OutboundMessage.status == "sent",
            OutboundMessage.created_at >= now - timedelta(hours=1),
        )
    ).scalar_one()


def _has_unresolved_conflict(session: Session, user_id: int, contact_id: int | None) -> bool:
    """A candidate for this person that argues with an approved memory.

    Sending on top of an unresolved disagreement would pick a side for the
    user in a message a real person reads. Draft instead.
    """
    return (
        session.execute(
            select(MemoryProposal.id)
            .where(
                MemoryProposal.user_id == user_id,
                MemoryProposal.contact_id == contact_id,
                MemoryProposal.conflict_memory_id.is_not(None),
                MemoryProposal.status == "pending",
            )
            .limit(1)
        ).scalar_one_or_none()
        is not None
    )


def _platform_of(session: Session, event: Event) -> str | None:
    from app.models.source import DataSource

    source = session.get(DataSource, event.source_id)
    return source.kind if source is not None else None


def run(session: Session, task: Task) -> AutoReplyResult:
    """Generate (and maybe send) one automatic reply; does not commit."""
    payload = task.payload or {}
    user_id = payload.get("user_id")
    event_id = payload.get("event_id")
    if not isinstance(user_id, int) or not isinstance(event_id, int):
        raise PermanentTaskError("auto_reply task payload needs user_id and event_id")

    event = session.get(Event, event_id)
    if event is None or event.deleted_at is not None:
        raise PermanentTaskError(f"event {event_id} does not exist")

    def done(sent: bool, reason: str | None, outbound_id: int | None = None,
             candidate_ids: list[int] | None = None) -> AutoReplyResult:
        return AutoReplyResult(
            user_id=user_id,
            event_id=event_id,
            sent=sent,
            reason=reason,
            outbound_id=outbound_id,
            candidate_ids=candidate_ids or [],
            result_ref=f"auto-reply:{event_id}",
        )

    # The switch and the level are read here, not trusted from queue time.
    settings = _settings()
    if not settings.auto_reply_enabled:
        return done(False, "disabled: AUTO_REPLY_ENABLED is off")
    contact = session.get(Contact, event.contact_id) if event.contact_id else None
    if contact is None or contact.user_id != user_id:
        return done(False, "no contact: this sender is not mapped to a person")
    level = contact.auto_reply_level
    if level < 1:
        return done(False, "level 0: automatic replies are off for this contact")

    # Level 1 stops here, but still produces a draft for the user to send.
    platform = _platform_of(session, event)

    generation = generate_reply.run(
        session,
        _synthetic_generation_task(event_id, f"auto-{task.id}"),
    )
    candidate_ids = list(generation.candidate_ids)
    if not candidate_ids:
        return done(False, "no candidate was generated", candidate_ids=[])

    if level < 2:
        return done(False, "level 1: draft only", candidate_ids=candidate_ids)

    now = _now()
    if (event.chat_id or "").strip():
        return done(False, "group: a room is never answered automatically",
                    candidate_ids=candidate_ids)
    if _quiet_now(now):
        return done(False, "quiet hours: holding the reply as a draft",
                    candidate_ids=candidate_ids)
    if _recent_sends(session, user_id, now) >= settings.auto_reply_hourly_cap:
        return done(False, "hourly cap reached: holding the reply as a draft",
                    candidate_ids=candidate_ids)
    if _has_unresolved_conflict(session, user_id, event.contact_id):
        return done(False, "conflict: an unresolved memory disagreement blocks sending",
                    candidate_ids=candidate_ids)
    if not platform:
        return done(False, "no platform: the message's source has no gateway",
                    candidate_ids=candidate_ids)

    from app.models.reply_candidate import ReplyCandidate

    candidate = session.get(ReplyCandidate, candidate_ids[0])
    text = (candidate.content or "").strip() if candidate is not None else ""
    if not text:
        return done(False, "empty candidate", candidate_ids=candidate_ids)

    # An image the operator uploaded may be attached when the message asks for
    # one. The library is a whitelist: only described, enabled entries are
    # candidates, and a chooser that fails leaves the text reply intact.
    image: bytes | None = None
    image_note = ""
    try:
        from app import image_library, media_store

        asset = image_library.choose_for_reply(
            session, user_id, event.content or text
        )
        if asset is not None:
            image = media_store.fetch_media(asset.media_bucket, asset.media_key)
            if image is None:
                image_note = " (image unreadable, sent text only)"
    except Exception:
        logger.warning(
            "auto reply image step failed event_id=%s; sending text only",
            event_id,
            exc_info=True,
        )
        image = None
        image_note = " (image step failed, sent text only)"

    #: The conversation this reply belongs to. Groups are never answered here
    #: (see the guard above), so this is the sender — but it is written the
    #: same way the thread keys a conversation, so the two always meet.
    row = OutboundMessage(
        user_id=user_id,
        contact_id=event.contact_id,
        event_id=event_id,
        candidate_id=candidate.id if candidate is not None else None,
        platform=platform,
        to_handle=event.chat_id or event.sender,
        content=text,
        status="sent",
    )
    try:
        from app.gateways import meta as meta_gateway

        acct = meta_gateway.account_for(session, user_id, platform)
        _send(platform, event.sender, text, image, account=acct)
    except Exception as exc:  # provider errors are data, not task failures
        row.status = "failed"
        # Provider text only: the message body is already in ``content``.
        row.error = str(exc)[:500]
        session.add(row)
        session.flush()
        logger.warning(
            "auto reply send failed event_id=%s platform=%s error=%s",
            event_id,
            platform,
            row.error,
        )
        return done(False, f"send failed: {row.error}", outbound_id=row.id,
                    candidate_ids=candidate_ids)

    session.add(row)
    session.flush()
    logger.info(
        "auto reply sent event_id=%s contact_id=%s platform=%s outbound_id=%s",
        event_id,
        event.contact_id,
        platform,
        row.id,
    )
    return done(True, None, outbound_id=row.id, candidate_ids=candidate_ids)


def _synthetic_generation_task(event_id: int, request_id: str) -> Task:
    """A transient task object for :func:`generate_reply.run`.

    The generation workflow reads only ``event_id`` and ``request_id`` from the
    payload, so this never touches the database — it is the same code path,
    not a second implementation of it.
    """
    return Task(
        task_type="reply_generation",
        idempotency_key=f"reply-generation:{event_id}:{request_id}",
        payload={"event_id": event_id, "request_id": request_id},
    )
