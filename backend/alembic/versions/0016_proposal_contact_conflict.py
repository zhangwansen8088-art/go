"""memory_proposals: whose fact it is, and what it contradicts

A proposal produced from one conversation belongs to that conversation's
contact, exactly like the memory it becomes. Without the column, approving a
proposal would file a fact about a client into the account-wide pile and let
it surface in every other reply.

``conflict_memory_id`` records an approved memory the candidate argues with
("妈妈住在城西" against "妈妈住在城东"). It is advisory: the old row is never
touched, and a human decides at review time.

Revision ID: 0016
Revises: 0015
Create Date: 2026-11-26
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "memory_proposals", sa.Column("contact_id", sa.BigInteger(), nullable=True)
    )
    op.add_column(
        "memory_proposals",
        sa.Column("conflict_memory_id", sa.BigInteger(), nullable=True),
    )
    op.create_index(
        "idx_memory_proposals_contact", "memory_proposals", ["contact_id"]
    )


def downgrade() -> None:
    op.drop_index("idx_memory_proposals_contact", table_name="memory_proposals")
    op.drop_column("memory_proposals", "conflict_memory_id")
    op.drop_column("memory_proposals", "contact_id")
