"""memory embeddings for vector retrieval

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-23

Retrieval vectors live next to the memory they describe rather than in a
separate table: one memory has at most one vector, and a nullable column says
"not embedded yet" as clearly as a missing row would. ``embedding_model``
records which model produced the vector, so switching models invalidates
stored vectors instead of silently comparing across spaces.

JSON rather than pgvector: at this scale (memories per user, not millions)
cosine in Python is fast enough, and it keeps the deployment on stock
``postgres:16`` with no extension to install.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("memories", sa.Column("embedding", sa.JSON(), nullable=True))
    op.add_column("memories", sa.Column("embedding_model", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("memories", "embedding_model")
    op.drop_column("memories", "embedding")
