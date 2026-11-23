"""memory proposals and approved memories

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-23

V1 keeps memory extraction entirely human-in-the-loop: the workflow writes
``memory_proposals`` and only the review endpoint writes ``memories``.

The dedupe index is deliberately **partial** — a rejected proposal is not in
the ``status = 'pending'`` predicate, so the same content may be proposed
again later. Two pending identical proposals for one user still collide.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "memory_proposals",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id"),
            nullable=False,
        ),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "source_event_ids",
            postgresql.ARRAY(sa.BigInteger()),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "reviewed_at", sa.TIMESTAMP(timezone=True), nullable=True
        ),
        # A bogus status would be invisible to every list and unreviewable:
        # refuse it at the database level, not only in application code.
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')",
            name="ck_memory_proposals_status",
        ),
    )
    # Only pending rows are deduplicated: a rejected proposal must not block
    # the same content from being proposed (and reviewed) again.
    op.execute(
        "CREATE UNIQUE INDEX uq_memory_pending "
        "ON memory_proposals (user_id, md5(content)) "
        "WHERE status = 'pending'"
    )
    op.create_index(
        "idx_memory_proposals_pending",
        "memory_proposals",
        ["user_id", "id"],
        postgresql_where=sa.text("status = 'pending'"),
    )

    op.create_table(
        "memories",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id"),
            nullable=False,
        ),
        sa.Column(
            "proposal_id",
            sa.BigInteger(),
            sa.ForeignKey("memory_proposals.id"),
            nullable=True,
        ),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "source_event_ids",
            postgresql.ARRAY(sa.BigInteger()),
            nullable=False,
        ),
        sa.Column(
            "approved_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
        ),
        sa.Column(
            "archived_at", sa.TIMESTAMP(timezone=True), nullable=True
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "idx_memories_user",
        "memories",
        ["user_id"],
        postgresql_where=sa.text("archived_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("memories")
    op.drop_table("memory_proposals")
