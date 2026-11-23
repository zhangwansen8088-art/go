"""model calls: one row per successful provider response

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-23

Usage must be counted per **call**, not per business row. ``reply_candidates``
stores up to three rows per generation call, each carrying the whole call's
token counts, and persona distillation stores no tokens at all — so summing
business rows either triples a reply call's input tokens or silently drops
distillation. This table is written once per answered call by the gateway
(:mod:`app.usage`), which is what lets ``GET /api/usage`` report calls.

``idx_model_calls_user_created`` matches the endpoint's only query shape:
one user, one date range.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "model_calls",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id"),
            nullable=False,
        ),
        sa.Column("task_type", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column(
            "input_tokens",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "output_tokens",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "idx_model_calls_user_created",
        "model_calls",
        ["user_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("idx_model_calls_user_created", table_name="model_calls")
    op.drop_table("model_calls")
