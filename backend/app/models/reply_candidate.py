"""Reply candidates: one row per candidate for one generation request.

``request_id`` groups the candidates produced by a single "generate" press.
The dedupe mechanism is the functional unique index
``uq_candidates_content (event_id, request_id, md5(content))``: the writer
uses ``ON CONFLICT DO NOTHING`` so a model that returns two identical
candidates stores one and moves on instead of failing the batch (design
§5.2/§8). There is deliberately no application-level pre-check — the index is
the contract.
"""

from datetime import datetime

from sqlalchemy import (
    ARRAY,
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


class ReplyCandidate(Base):
    """One candidate reply generated for an event under a request id."""

    __tablename__ = "reply_candidates"
    __table_args__ = (
        # ``md5(content)`` in the index keeps the key bounded regardless of
        # how long a candidate is; the writer's ON CONFLICT targets it.
        Index(
            "uq_candidates_content",
            "event_id",
            "request_id",
            text("md5(content)"),
            unique=True,
        ),
        Index(
            "idx_reply_candidates_event_created", "event_id", "created_at"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("events.id"), nullable=False
    )
    request_id: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    output_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    # Which approved memories the generation prompt actually carried. The
    # workflow records only the ids whose text was rendered (design §11.10),
    # so a memory the user approves before generating is traceable from the
    # candidate; an empty array means no memory was sent.
    used_memory_ids: Mapped[list[int]] = mapped_column(
        ARRAY(BigInteger),
        nullable=False,
        server_default=text("'{}'::bigint[]"),
        default=list,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )
