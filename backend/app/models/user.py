from datetime import datetime

from sqlalchemy import BigInteger, ForeignKey, Integer, Text, TIMESTAMP, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    #: scrypt hash (see app.auth); NULL means "no password set yet" and can
    #: never authenticate.
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Generation embedded in each session cookie; a password change bumps it
    #: and every older cookie stops matching.
    session_version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    #: The persona snapshot the user chose to put in force; NULL means none.
    active_persona_version_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("persona_versions.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )
