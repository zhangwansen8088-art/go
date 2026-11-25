"""Approved long-term memories.

In V1 a row here is created **only** by the human review endpoint
(``POST /api/memories/proposals/{id}/review`` with ``action=approve``), in the
same transaction that marks the proposal approved. No workflow writes this
table, which is what keeps "the system never remembers anything on its own"
true. ``proposal_id`` records which review produced the row, so a memory can
always be audited back to its proposal (two approvals of the same content
after a reject/re-propose cycle stay distinguishable). ``archived_at`` is the
soft-delete marker reserved for a later task.
"""

from datetime import datetime

from sqlalchemy import (
    ARRAY,
    JSON,
    BigInteger,
    ForeignKey,
    Index,
    Text,
    TIMESTAMP,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Memory(Base):
    """One user-approved durable memory."""

    __tablename__ = "memories"
    __table_args__ = (
        Index(
            "idx_memories_user",
            "user_id",
            postgresql_where=text("archived_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False
    )
    # The proposal whose approval produced this memory (audit trail).
    proposal_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("memory_proposals.id"), nullable=True
    )
    #: NULL means a global fact that applies to every conversation. A value
    #: limits the memory to that person (see app/models/contact.py).
    contact_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("contacts.id"), nullable=True
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    source_event_ids: Mapped[list[int]] = mapped_column(
        ARRAY(BigInteger), nullable=False
    )
    approved_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    archived_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    #: Retrieval vector, filled lazily on first use and reused afterwards.
    #: Null means "not embedded yet" (or no embedding service configured).
    embedding: Mapped[list[float] | None] = mapped_column(JSON, nullable=True)
    #: Which model produced ``embedding``; a different configured model means
    #: the stored vector is stale and gets recomputed.
    embedding_model: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )
