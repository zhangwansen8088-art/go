"""Candidate memories: V1 stores them as proposals and never applies them.

The dedupe mechanism is the **partial** unique index
``uq_memory_pending (user_id, md5(content)) WHERE status = 'pending'``:

* two identical *pending* proposals for one user collide — the workflow
  inserts with ``ON CONFLICT DO NOTHING`` and simply skips the duplicate;
* a rejected (or approved) proposal is outside the predicate, so the same
  content may be proposed again later without tripping the index.

``md5(content)`` keeps the key bounded regardless of content length, exactly
as ``reply_candidates`` does.
"""

from datetime import datetime

from sqlalchemy import (
    ARRAY,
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

#: Proposal statuses. ``approved`` and ``rejected`` are terminal.
STATUSES: tuple[str, ...] = ("pending", "approved", "rejected")

#: Built from :data:`STATUSES` so the ORM and the API cannot drift; the
#: migration carries the same expression as a database-level CHECK.
_STATUS_CHECK = "status IN (" + ", ".join(f"'{s}'" for s in STATUSES) + ")"


class MemoryProposal(Base):
    """One candidate memory awaiting human review."""

    __tablename__ = "memory_proposals"
    __table_args__ = (
        CheckConstraint(_STATUS_CHECK, name="ck_memory_proposals_status"),
        # The partial predicate is the contract: only pending rows dedupe.
        Index(
            "uq_memory_pending",
            "user_id",
            text("md5(content)"),
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        # The list endpoint reads "this user's pending proposals" by id order.
        Index(
            "idx_memory_proposals_pending",
            "user_id",
            "id",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False
    )
    #: Whose fact this is. ``None`` means a global fact; approval copies it
    #: onto the memory so scoping survives the review step.
    contact_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("contacts.id"), nullable=True
    )
    #: An approved memory this candidate argues with. Advisory only — the old
    #: row is never modified, and review decides which one stands.
    conflict_memory_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("memories.id"), nullable=True
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # Events that support this proposal. Every id must belong to ``user_id``;
    # the workflow validates model-suggested ids and the reviewer endpoint
    # re-validates before approving.
    source_event_ids: Mapped[list[int]] = mapped_column(
        ARRAY(BigInteger), nullable=False
    )
    # pending | approved | rejected
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'pending'")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
