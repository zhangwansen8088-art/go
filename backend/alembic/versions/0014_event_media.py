"""events: where the original media file lives

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-26

OCR and ASR output is a derived reading; until now the image or voice note it
came from was downloaded, read and thrown away. These four nullable columns
record the object-storage reference (see app/media_store.py) so the original
stays auditable and a later cross-modal pass can use it.

NULL is the normal case: text messages have no media, and a deployment without
object storage keeps working exactly as before.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("events", sa.Column("media_bucket", sa.Text(), nullable=True))
    op.add_column("events", sa.Column("media_key", sa.Text(), nullable=True))
    op.add_column("events", sa.Column("media_type", sa.Text(), nullable=True))
    op.add_column("events", sa.Column("media_size", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("events", "media_size")
    op.drop_column("events", "media_type")
    op.drop_column("events", "media_key")
    op.drop_column("events", "media_bucket")
