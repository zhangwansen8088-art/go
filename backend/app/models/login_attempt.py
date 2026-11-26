"""One row per sign-in attempt, successful or not.

Written by the login endpoint before it answers, so a failed attempt against an
email that does not exist is still visible. That asymmetry is the point: the
HTTP response deliberately says "email or password is wrong" for both cases, and
without this table an operator cannot tell a typo from a credential spray.

Deliberately absent: any column that could hold submitted text. There is no
password, no hash, no request body. A row says who tried, from where, with what
client, and whether it worked.

Rows are never updated. A successful login after failures is a new row, so the
sequence (fail, fail, success) stays readable in order.
"""

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, ForeignKey, Index, Text, TIMESTAMP, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

#: Longest user-agent kept. Real clients are far shorter; the cap stops a
#: caller from pushing megabytes through a header into the table.
MAX_USER_AGENT = 400


class LoginAttempt(Base):
    """One attempt to sign in."""

    __tablename__ = "login_attempts"
    __table_args__ = (
        # The console reads "my recent attempts", newest first.
        Index("idx_login_attempts_user_created", "user_id", "created_at"),
        # The operator reads "recent failures from this address".
        Index("idx_login_attempts_ip_created", "ip", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    #: ``NULL`` when the email matched no account. The submitted address is
    #: still recorded: that is what makes a spray visible.
    user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=True
    )
    #: The address as submitted (lowercased), not the account's current one.
    email: Mapped[str] = mapped_column(Text, nullable=False)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False)
    #: nginx's X-Real-IP when present, else the socket peer.
    ip: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )