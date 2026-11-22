"""One event's analysis result, keyed by pipeline version (design §5).

``UNIQUE (event_id, pipeline_version)`` is the duplicate-prevention mechanism:
the same event is analyzed at most once per pipeline version, and bumping
``idempotency.PIPELINE_VERSION`` allows a deliberate re-analysis. The writer
uses ``ON CONFLICT ... DO NOTHING`` so a concurrent duplicate delivery skips
instead of raising.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    ForeignKey,
    Integer,
    Text,
    TIMESTAMP,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class EventAnalysis(Base):
    """Summary and intent extracted from one event by one pipeline version."""

    __tablename__ = "event_analysis"
    __table_args__ = (
        UniqueConstraint(
            "event_id",
            "pipeline_version",
            name="uq_event_analysis_event_pipeline",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("events.id"), nullable=False
    )
    task_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("tasks.id"), nullable=False
    )
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    intent: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    output_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    pipeline_version: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )
