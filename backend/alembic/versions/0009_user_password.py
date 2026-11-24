"""users: password hash for login

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-25

V1 had no authentication at all: every request named its own ``user_id`` and
nginx put a single shared password in front. That is fine for one person and
untenable for anything else, so users get a password of their own.

``password_hash`` is nullable: the row created before this migration has no
password until one is set (``POST /api/auth/bootstrap`` or a reset). A NULL
hash can never authenticate — verifying against it always fails.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("password_hash", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "password_hash")
