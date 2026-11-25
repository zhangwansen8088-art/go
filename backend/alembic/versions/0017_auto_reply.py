"""auto reply: a per-contact level, and the log of what was actually sent

``contacts.auto_reply_level`` says how far the assistant may go on its own
(0 off / 1 draft / 2 send). ``outbound_messages`` records every attempt, because
a message sent in the user's name cannot be unsent: the table is both the
audit trail and the input to the hourly cap.

Every existing contact starts at 0, so deploying this changes nothing until an
operator raises a level deliberately.

Revision ID: 0017
Revises: 0016
Create Date: 2026-11-26
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "contacts",
        sa.Column(
            "auto_reply_level",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_check_constraint(
        "ck_contacts_auto_reply_level",
        "contacts",
        "auto_reply_level IN (0, 1, 2)",
    )

    op.create_table(
        "outbound_messages",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "contact_id", sa.BigInteger(), sa.ForeignKey("contacts.id"), nullable=True
        ),
        sa.Column(
            "event_id", sa.BigInteger(), sa.ForeignKey("events.id"), nullable=True
        ),
        sa.Column(
            "candidate_id",
            sa.BigInteger(),
            sa.ForeignKey("reply_candidates.id"),
            nullable=True,
        ),
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("to_handle", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "status IN ('sent', 'failed')", name="ck_outbound_messages_status"
        ),
    )
    op.create_index(
        "idx_outbound_user_created", "outbound_messages", ["user_id", "created_at"]
    )
    op.create_index(
        "idx_outbound_contact_created",
        "outbound_messages",
        ["contact_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("idx_outbound_contact_created", table_name="outbound_messages")
    op.drop_index("idx_outbound_user_created", table_name="outbound_messages")
    op.drop_table("outbound_messages")
    op.drop_constraint("ck_contacts_auto_reply_level", "contacts", type_="check")
    op.drop_column("contacts", "auto_reply_level")
