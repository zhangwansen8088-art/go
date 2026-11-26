"""Per-account channel credentials.

A deployment used to hold one set of bot tokens in ``.env``, which meant one
Telegram bot and one WhatsApp number for everybody. A personal assistant needs
the other direction: each account connects its own bot, and the console is where
that happens instead of a text editor on the server.

Two things this table is careful about:

* **Everything secret is one encrypted blob.** The individual fields differ per
  platform (a bot token, an app secret, a page token, a phone-number id), and
  giving each its own column would mean a schema change per platform. A JSON
  map, encrypted as a whole, keeps the schema stable and every field protected.
* **A missing row is not "off".** It means "this account has not moved this
  channel into the database", and the gateway then uses ``.env`` exactly as
  before. Deploying this changes nothing until an operator acts.

``enabled`` is the actual switch. A row that exists but is disabled means the
channel is deliberately off for that account — not a fallback.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Text,
    TIMESTAMP,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

#: Platforms the console can configure. Matches ``api/gateways/_PLATFORMS``.
PLATFORMS: tuple[str, ...] = ("telegram", "whatsapp", "facebook")

_PLATFORM_CHECK = "platform IN (" + ", ".join(f"'{p}'" for p in PLATFORMS) + ")"


class ChannelConfig(Base):
    """One account's credentials for one platform."""

    __tablename__ = "channel_configs"
    __table_args__ = (
        UniqueConstraint("user_id", "platform", name="uq_channel_configs_user_platform"),
        CheckConstraint(_PLATFORM_CHECK, name="ck_channel_configs_platform"),
        Index("idx_channel_configs_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False
    )
    #: telegram | whatsapp | facebook
    platform: Mapped[str] = mapped_column(Text, nullable=False)
    #: Fernet ciphertext of a JSON map. See app/channel_secrets.py.
    secret_blob: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Which data source inbound messages land on. NULL means the platform's
    #: `.env` value, and a fresh one is created on first use if that is unset.
    source_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("data_sources.id"), nullable=True
    )
    #: The actual on/off switch for this account's channel.
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    #: Last verification attempt: when, and whether the platform accepted it.
    verified_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    last_verify_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    #: Short human-readable result of the last verification, shown in the
    #: console. Never contains a credential.
    last_verify_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )