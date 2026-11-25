from datetime import datetime

from sqlalchemy import (
    BigInteger,
    ForeignKey,
    Index,
    Text,
    TIMESTAMP,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Event(Base):
    """One raw message imported from a data source."""

    __tablename__ = "events"
    __table_args__ = (
        UniqueConstraint(
            "source_id", "external_id", name="uq_events_source_external_id"
        ),
        Index(
            "idx_events_user_status",
            "user_id",
            "status",
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False
    )
    source_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("data_sources.id"), nullable=False
    )
    external_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    happened_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    sender: Mapped[str] = mapped_column(Text, nullable=False)
    #: Display name the platform reported (Telegram first/last name, a Meta
    #: contact name). ``sender`` stays the identity; this is for humans.
    sender_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The conversation this message belongs to when it is not the sender's
    #: private chat (a Telegram group, say). NULL means "sender is the chat".
    chat_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Human-readable name of that conversation (the group title).
    chat_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    #: Original media in object storage (app/media_store.py). NULL for text
    #: messages, and for any deployment without object storage configured.
    media_bucket: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    #: Resolved contact (app/contacts.py). NULL means the sender has not been
    #: mapped to a person yet — the thread still works, it just has no profile.
    contact_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("contacts.id"), nullable=True
    )
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'received'")
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )
