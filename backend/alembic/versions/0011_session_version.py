"""users: session generation, so a password change ends old cookies

Revision ID: 0011
Revises: 0010
Create Date: 2026-11-25

The cookie is stateless — an HMAC over user id, generation and expiry — so
without a value that changes, a cookie stolen yesterday keeps working for 30
days even after the owner changes the password. ``session_version`` is that
value: it starts at 0, is embedded in every new cookie, and every password
change bumps it. A cookie whose generation no longer matches is refused.

Existing users start at 0, and cookies minted by the previous format (``v1``)
are read as generation 0 — so nobody is signed out by this migration; the
first password change does it.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "session_version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "session_version")
