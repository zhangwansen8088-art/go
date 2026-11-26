"""One account's model provider settings.

Every account may point the assistant at a different OpenAI-compatible endpoint
— its own DeepSeek key, a local Ollama, a company gateway — without touching the
server. ``(user_id, label)`` is unique so an operator can keep several and pick
one as active, rather than overwriting a single row each time.

``secret_blob`` holds only the API key, encrypted; the endpoint and model name
are not secrets and stay readable so the console can show them and an operator
can see what a row points at without decrypting anything.

``is_default`` marks the row a call uses for this account. At most one per
account is guaranteed by a partial unique index rather than by application code,
so two rows cannot both be "the" default after a race.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    Text,
    TIMESTAMP,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ModelConfig(Base):
    """A model endpoint an account can use."""

    __tablename__ = "model_configs"
    __table_args__ = (
        UniqueConstraint("user_id", "label", name="uq_model_configs_user_label"),
        # At most one default per account. Enforced here, not in the handler:
        # "there are two defaults" is a state no caller should have to handle.
        Index(
            "uq_model_configs_one_default",
            "user_id",
            unique=True,
            postgresql_where=text("is_default"),
        ),
        Index("idx_model_configs_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False
    )
    #: Human label, e.g. "我的 DeepSeek". Unique per account.
    label: Mapped[str] = mapped_column(Text, nullable=False)
    #: OpenAI-compatible base URL, e.g. https://api.deepseek.com/v1
    base_url: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    #: Fernet ciphertext of the API key alone. NULL means "no key", which is
    #: legitimate for a local endpoint such as Ollama.
    secret_blob: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Per-call output cap. NULL means the gateway's default.
    max_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: The row a model call uses for this account.
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )