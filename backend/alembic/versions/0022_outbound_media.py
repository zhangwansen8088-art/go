"""outbound_messages: the picture, when a message carried one

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-27

A picture sent from the console was stored as the text "（图片）" and nothing
else, so a thread could say a message went out but could not show what went
out. These three columns hold the copy taken at send time.

A copy, not a pointer into the library: an entry can be removed from the
library afterwards, and a message already delivered should keep showing what
was sent. Every column is nullable — every row that exists today has no
picture, and storage being unavailable must not stop a message from going out.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("outbound_messages", sa.Column("media_bucket", sa.Text(), nullable=True))
    op.add_column("outbound_messages", sa.Column("media_key", sa.Text(), nullable=True))
    op.add_column("outbound_messages", sa.Column("media_type", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("outbound_messages", "media_type")
    op.drop_column("outbound_messages", "media_key")
    op.drop_column("outbound_messages", "media_bucket")
