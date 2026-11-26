"""Images the assistant is allowed to send.

Every other media file in this system arrived *from* someone. This table is the
opposite: files the operator uploaded and described on purpose, so a reply can
attach one. The distinction is the whole safety story — an image that came in
from a customer must never go back out to a different chat, and the only
reliable way to guarantee that is to have a separate, curated set.

``description`` is what makes an entry usable: the model chooses by reading
descriptions, so an entry without one would be a picture it cannot reason
about. ``enabled`` is the operator's off switch, separate from deleting, so a
seasonal image (a price list from last month) can be retired without losing it.

The file itself lives in object storage like every other original; this row
keeps the reference and the words.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKey,
    Index,
    Text,
    TIMESTAMP,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ImageAsset(Base):
    """One image the assistant may attach to a reply."""

    __tablename__ = "image_assets"
    __table_args__ = (
        Index("idx_image_assets_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False
    )
    #: What the picture shows, in the operator's words. The model chooses from
    #: these; NULL means the entry is not usable yet.
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    media_bucket: Mapped[str] = mapped_column(Text, nullable=False)
    media_key: Mapped[str] = mapped_column(Text, nullable=False)
    media_type: Mapped[str] = mapped_column(Text, nullable=False)
    #: Off switch, separate from deletion: retire a seasonal image without
    #: losing it.
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )