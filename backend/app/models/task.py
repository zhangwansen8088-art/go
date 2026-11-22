"""Tasks (the single record of every unit of async work) and their outbox.

Schema mirrors design §5. ``tasks.idempotency_key`` is UNIQUE
(``uidx_tasks_idempotency_key``) — that index, not application code, is what
prevents duplicate work. ``outbox`` is written in the same transaction as the
task so "a task row exists" always implies "an outbox row exists".
"""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    ForeignKey,
    Index,
    Integer,
    Text,
    TIMESTAMP,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Task(Base):
    """One unit of asynchronous work; its row is the only source of truth."""

    __tablename__ = "tasks"
    __table_args__ = (
        # The duplicate-prevention foundation. UNIQUE is the whole mechanism,
        # so this must be a real unique index in the database.
        Index("uidx_tasks_idempotency_key", "idempotency_key", unique=True),
        # Workers poll "what can I claim now"; the partial predicate keeps
        # terminal rows out of that scan.
        Index(
            "idx_tasks_claimable",
            "status",
            "lease_until",
            postgresql_where=text("status IN ('queued', 'retrying')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    task_type: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    # queued | processing | succeeded | failed | retrying | cancelled
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'queued'")
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("3")
    )
    worker_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    # Supplier 429 wait; does not consume ``attempts``.
    rate_limited_until: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )
    started_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )


class Outbox(Base):
    """A pending delivery for a task; the relay drains unsent rows."""

    __tablename__ = "outbox"
    __table_args__ = (
        Index(
            "idx_outbox_unsent",
            "id",
            postgresql_where=text("sent_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("tasks.id"), nullable=False
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )
