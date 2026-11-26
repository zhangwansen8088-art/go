"""image_assets: pictures the assistant is allowed to send

Revision ID: 0021
Revises: 0020
Create Date: 2026-11-26

Every other media row in this database arrived *from* someone. A reply that
attaches an image must draw from a separate, operator-curated set, or one
person's picture ends up in another person's chat. This table is that set.

``description`` is what makes an entry usable — the model chooses by reading it.
``enabled`` retires an entry without deleting it.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "image_assets",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("media_bucket", sa.Text(), nullable=False),
        sa.Column("media_key", sa.Text(), nullable=False),
        sa.Column("media_type", sa.Text(), nullable=False),
        sa.Column(
            "enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index("idx_image_assets_user", "image_assets", ["user_id"])


def downgrade() -> None:
    op.drop_index("idx_image_assets_user", table_name="image_assets")
    op.drop_table("image_assets")