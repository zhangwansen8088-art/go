"""Feedback: what the user did with a candidate.

V1 records the disposition only. ``final_content`` is meaningful for
``action == "edited"`` and is required there; other actions leave it null.
No memory is created by recording feedback — memory proposals are a later
task.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    ForeignKey,
    Index,
    Text,
    TIMESTAMP,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

#: The four dispositions V1 records. Kept here so the API and tests share one
#: definition; the API validates input against it.
ACTIONS: tuple[str, ...] = ("accepted", "edited", "rejected", "regenerated")


class ReplyFeedback(Base):
    """One user disposition of one candidate."""

    __tablename__ = "reply_feedback"
    __table_args__ = (
        Index("idx_reply_feedback_candidate", "candidate_id"),
        Index("idx_reply_feedback_event", "event_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    candidate_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("reply_candidates.id"), nullable=True
    )
    event_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("events.id"), nullable=False
    )
    action: Mapped[str] = mapped_column(Text, nullable=False)
    final_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )
