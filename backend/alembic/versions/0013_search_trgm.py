"""events: trigram indexes for content/sender search

Revision ID: 0013
Revises: 0012
Create Date: 2026-11-25

``GET /api/events?q=`` filters with ILIKE '%term%', which a btree cannot help;
once events number in the tens of thousands every search scans the user's whole
history. pg_trgm's GIN indexes turn that into an index lookup.

The extension ships with the postgres image (checked on the server: pg_trgm
1.6). Downgrade drops the indexes but leaves the extension — other objects are
free to depend on it.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.create_index(
        "idx_events_content_trgm",
        "events",
        ["content"],
        postgresql_using="gin",
        postgresql_ops={"content": "gin_trgm_ops"},
    )
    op.create_index(
        "idx_events_sender_trgm",
        "events",
        ["sender"],
        postgresql_using="gin",
        postgresql_ops={"sender": "gin_trgm_ops"},
    )


def downgrade() -> None:
    op.drop_index("idx_events_sender_trgm", table_name="events")
    op.drop_index("idx_events_content_trgm", table_name="events")
