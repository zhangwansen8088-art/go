"""events: which conversation a message belongs to

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-25

``events.sender`` is *who spoke*. In a private chat that is also the
conversation, so V1 treated the two as the same thing — which made a group
message look like a private one from that person, and a reply would have gone
to their DM instead of the group.

``chat_id`` (and its display title) records the conversation separately. It is
NULL for private chats, where sender and conversation really are the same.
Events written before this migration keep NULL, which is correct for them.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("events", sa.Column("chat_id", sa.Text(), nullable=True))
    op.add_column("events", sa.Column("chat_title", sa.Text(), nullable=True))
    op.create_index(
        "idx_events_user_chat",
        "events",
        ["user_id", "chat_id"],
        postgresql_where=sa.text("chat_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("idx_events_user_chat", table_name="events")
    op.drop_column("events", "chat_title")
    op.drop_column("events", "chat_id")
