"""One row per successful model call — the accounting source of truth.

Usage is recorded here, not read back out of business rows. The business-row
approach is wrong for reply generation: one generation call can store up to
three ``reply_candidates`` rows and each of them carries the *whole* call's
``input_tokens``/``output_tokens``, so a ``SUM`` over that table reports 3x
the real input tokens (a 23-token call producing 3 candidates sums to 69).
Persona distillation does not store tokens anywhere at all — it goes through
the same gateway but never writes a business row — so there was no single
place to aggregate from.

The gateway writes one row per provider response that carries usage
(:mod:`app.usage`), which makes this table immune to how many rows a workflow
happens to write: three candidates, one call, one row.

``user_id`` and ``task_type`` are supplied by the workflow through the
``usage.record_model_calls`` context, because the gateway itself has no idea
who is paying for the call. ``created_at`` is when the row was written (it
decides the day bucket); the timezone conversion to UTC is done by the
aggregation query, not stored here.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    ForeignKey,
    Index,
    Integer,
    Text,
    TIMESTAMP,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ModelCall(Base):
    """One successfully answered model call and its token usage."""

    __tablename__ = "model_calls"
    __table_args__ = (
        # The usage endpoint reads "this user's calls in a date range"; this
        # index makes that a range scan instead of a full table scan.
        Index("idx_model_calls_user_created", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False
    )
    #: The task type that made the call (``event_analysis``,
    #: ``reply_generation``, ``memory_proposal``, ``persona_distillation``).
    task_type: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    output_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )
