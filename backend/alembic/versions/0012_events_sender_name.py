"""events: the sender's display name, when the platform tells us

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-25

``sender`` stays the identity (a Telegram user id, a phone number) because
dedupe and gateway replies need the stable id. The display name is a separate
fact: Telegram sends ``first_name``/``last_name`` and Meta sends a contact
profile name, both of which were parsed and then dropped. The console and the
instant notice can now show "张三" instead of "6291943220".

NULL is normal: older events never had it, and not every platform sends one.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("events", sa.Column("sender_name", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("events", "sender_name")
