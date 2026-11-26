"""channel_configs: per-account bot credentials, encrypted

Revision ID: 0019
Revises: 0018
Create Date: 2026-11-26

One set of tokens in ``.env`` means one bot for every account. This table lets
each account hold its own, encrypted under ``CREDENTIAL_KEY`` (which stays in
the environment, so a database dump alone reveals nothing).

No row means "not migrated": the gateway keeps using ``.env`` exactly as before.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "channel_configs",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("secret_blob", sa.Text(), nullable=True),
        sa.Column(
            "source_id", sa.BigInteger(), sa.ForeignKey("data_sources.id"), nullable=True
        ),
        sa.Column(
            "enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column("verified_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("last_verify_ok", sa.Boolean(), nullable=True),
        sa.Column("last_verify_detail", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "user_id", "platform", name="uq_channel_configs_user_platform"
        ),
        sa.CheckConstraint(
            "platform IN ('telegram', 'whatsapp', 'facebook')",
            name="ck_channel_configs_platform",
        ),
    )
    op.create_index("idx_channel_configs_user", "channel_configs", ["user_id"])


def downgrade() -> None:
    op.drop_index("idx_channel_configs_user", table_name="channel_configs")
    op.drop_table("channel_configs")