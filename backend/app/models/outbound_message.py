"""Every reply the assistant sent on the user's behalf, and what became of it.

The table exists for two reasons that both come from the same risk — a
message sent in someone's name cannot be unsent:

* **Audit.** Who was written to, from which incoming message, with which
  candidate, when, and through which platform.
* **Guard input.** The hourly cap counts this table's ``sent`` rows, so the
  rate limit is a fact about what actually went out rather than a counter in
  memory that a restart forgets.

``status`` is ``sent`` or ``failed``. A failed row is kept on purpose: it is
the record that one attempt was made, and the sender never retries, so the
row also guarantees the person did not get two messages.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    Text,
    TIMESTAMP,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

STATUSES: tuple[str, ...] = ("sent", "failed")

_STATUS_CHECK = "status IN (" + ", ".join(f"'{s}'" for s in STATUSES) + ")"


class OutboundMessage(Base):
    """One attempt to send one reply to one person."""

    __tablename__ = "outbound_messages"
    __table_args__ = (
        CheckConstraint(_STATUS_CHECK, name="ck_outbound_messages_status"),
        # The hourly cap is "this user's recent sends": index exactly that.
        Index("idx_outbound_user_created", "user_id", "created_at"),
        Index("idx_outbound_contact_created", "contact_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False
    )
    contact_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("contacts.id"), nullable=True
    )
    #: The incoming message this reply answers.
    event_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("events.id"), nullable=True
    )
    #: The candidate that was sent, so the text is auditable back to its source.
    candidate_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("reply_candidates.id"), nullable=True
    )
    platform: Mapped[str] = mapped_column(Text, nullable=False)
    #: The platform identity the message went to (the event's sender).
    to_handle: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    #: sent | failed
    status: Mapped[str] = mapped_column(Text, nullable=False)
    #: The picture, when this message carried one. A copy taken at send time,
    #: not a pointer into the library: a library entry can be removed later,
    #: and a message already delivered should keep showing what was sent.
    #: Null is the normal case — most messages are text.
    media_bucket: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Provider's error text when ``status`` is failed; never the message body.
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )
