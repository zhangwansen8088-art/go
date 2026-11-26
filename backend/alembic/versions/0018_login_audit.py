"""login_attempts: who tried to sign in, from where, and whether it worked

Revision ID: 0018
Revises: 0017
Create Date: 2026-11-26

The login response deliberately cannot distinguish "no such email" from "wrong
password", which is right for the caller and useless for an operator: a spray
against real addresses looks exactly like noise against fake ones. This table is
where that distinction is kept.

No column can hold submitted text — no password, no hash, no body.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "login_attempts",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "user_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=True
        ),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("success", sa.Boolean(), nullable=False),
        sa.Column("ip", sa.Text(), nullable=True),
        sa.Column("user_agent", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "idx_login_attempts_user_created",
        "login_attempts",
        ["user_id", "created_at"],
    )
    op.create_index(
        "idx_login_attempts_ip_created",
        "login_attempts",
        ["ip", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("idx_login_attempts_ip_created", table_name="login_attempts")
    op.drop_index("idx_login_attempts_user_created", table_name="login_attempts")
    op.drop_table("login_attempts")