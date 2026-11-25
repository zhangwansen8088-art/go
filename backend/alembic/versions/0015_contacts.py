"""contacts, contact_accounts, and memories.contact_id

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-26

Every conversation was identified by a bare sender string and every memory
belonged to the account as a whole. A personal assistant needs two things that
layout cannot express: which real person a message is from (the same person
writes from two platforms), and which memories belong to that person rather
than to everyone.

``events.contact_id`` and ``memories.contact_id`` are nullable on purpose:
existing rows keep working, an unresolved sender simply has no contact, and a
memory with no contact is a global fact ("I live in Hangzhou") that applies
everywhere.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "contacts",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("relation", sa.Text(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("user_id", "display_name", name="uq_contacts_user_name"),
    )
    op.create_index("idx_contacts_user", "contacts", ["user_id"])

    op.create_table(
        "contact_accounts",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "contact_id", sa.BigInteger(), sa.ForeignKey("contacts.id"), nullable=False
        ),
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("handle", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "user_id", "platform", "handle", name="uq_contact_accounts_identity"
        ),
    )
    op.create_index(
        "idx_contact_accounts_contact", "contact_accounts", ["contact_id"]
    )

    op.add_column("events", sa.Column("contact_id", sa.BigInteger(), nullable=True))
    op.create_index(
        "idx_events_user_contact_link", "events", ["user_id", "contact_id"]
    )
    op.add_column("memories", sa.Column("contact_id", sa.BigInteger(), nullable=True))
    op.create_index(
        "idx_memories_user_contact", "memories", ["user_id", "contact_id"]
    )


def downgrade() -> None:
    op.drop_index("idx_memories_user_contact", table_name="memories")
    op.drop_column("memories", "contact_id")
    op.drop_index("idx_events_user_contact_link", table_name="events")
    op.drop_column("events", "contact_id")
    op.drop_index("idx_contact_accounts_contact", table_name="contact_accounts")
    op.drop_table("contact_accounts")
    op.drop_index("idx_contacts_user", table_name="contacts")
    op.drop_table("contacts")
