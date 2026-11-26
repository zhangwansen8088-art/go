"""model_configs: per-account model endpoint, key encrypted

Revision ID: 0019 → 0020
Create Date: 2026-11-26

``.env`` held one endpoint for the whole deployment. This lets each account use
its own OpenAI-compatible endpoint and key, which is what makes the console a
real place to configure the assistant rather than a viewer over a text file.

At most one default per account, enforced by a partial unique index: "two
defaults" is a state no caller should have to reason about.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "model_configs",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("secret_blob", sa.Text(), nullable=True),
        sa.Column("max_tokens", sa.Integer(), nullable=True),
        sa.Column(
            "is_default", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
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
        sa.UniqueConstraint("user_id", "label", name="uq_model_configs_user_label"),
    )
    op.create_index("idx_model_configs_user", "model_configs", ["user_id"])
    op.create_index(
        "uq_model_configs_one_default",
        "model_configs",
        ["user_id"],
        unique=True,
        postgresql_where=sa.text("is_default"),
    )


def downgrade() -> None:
    op.drop_index("uq_model_configs_one_default", table_name="model_configs")
    op.drop_index("idx_model_configs_user", table_name="model_configs")
    op.drop_table("model_configs")