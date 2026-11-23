"""persona versions, claims, evidence and conflicts

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-23

A persona version is an immutable snapshot produced by one distillation of a
user's *live* material. ``users.active_persona_version_id`` records which
snapshot is in force; the version rows themselves are never edited once
``ready`` (a new distillation creates the next ``version`` number).

``material_fingerprint`` is the sha256 (first 16 hex) of the sorted live
``ready`` event ids. ``UNIQUE (user_id, material_fingerprint)`` is what makes
"click update persona twice" harmless: the second request finds the existing
row instead of building a second version.

``persona_claim_evidence`` has one row per (claim, event): a claim with no
evidence never reaches this table, which is the database-level expression of
"no evidence, no claim".
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

def upgrade() -> None:
    op.create_table(
        "persona_versions",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'building'"),
        ),
        sa.Column("material_fingerprint", sa.Text(), nullable=False),
        sa.Column(
            "material_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("coverage", sa.Numeric(4, 3), nullable=True),
        sa.Column("pipeline_version", sa.Text(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        # Which task's attempt owns this build. A retried task (same id) may
        # resume its own orphaned ``building`` row; any other task must leave
        # an in-flight build alone.
        sa.Column(
            "build_task_id",
            sa.BigInteger(),
            sa.ForeignKey("tasks.id"),
            nullable=True,
        ),
        sa.Column("finished_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        # Version numbers are monotonic and never overwritten.
        sa.UniqueConstraint(
            "user_id", "version", name="uq_persona_versions_user_version"
        ),
        # A bad status would be a ghost row: invisible to lists and unusable
        # for activation. Refuse it in the database, not only in app code.
        sa.CheckConstraint(
            "status IN ('building', 'ready', 'failed')",
            name="ck_persona_versions_status",
        ),
    )
    # One snapshot per (user, material): a repeat request returns the existing
    # row instead of starting a second distillation. This is deliberately
    # *not* partial — a failed build is retried in place, not duplicated.
    op.create_index(
        "uq_persona_versions_material",
        "persona_versions",
        ["user_id", "material_fingerprint"],
        unique=True,
    )
    op.create_index(
        "idx_persona_versions_user",
        "persona_versions",
        ["user_id", "version"],
    )

    # Null means "no persona in force".
    op.add_column(
        "users",
        sa.Column(
            "active_persona_version_id",
            sa.BigInteger(),
            sa.ForeignKey("persona_versions.id"),
            nullable=True,
        ),
    )

    op.create_table(
        "persona_claims",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "version_id",
            sa.BigInteger(),
            sa.ForeignKey("persona_versions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("dimension", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("evidence_level", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "dimension IN ('procedure', 'interaction', 'memory', 'personality')",
            name="ck_persona_claims_dimension",
        ),
        sa.CheckConstraint(
            "evidence_level IN ('verbatim', 'artifact', 'impression')",
            name="ck_persona_claims_evidence_level",
        ),
    )
    op.create_index(
        "idx_persona_claims_version",
        "persona_claims",
        ["version_id", "dimension"],
    )

    op.create_table(
        "persona_claim_evidence",
        sa.Column(
            "claim_id",
            sa.BigInteger(),
            sa.ForeignKey("persona_claims.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "event_id",
            sa.BigInteger(),
            sa.ForeignKey("events.id"),
            primary_key=True,
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "idx_persona_claim_evidence_event",
        "persona_claim_evidence",
        ["event_id"],
    )

    op.create_table(
        "persona_conflicts",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "version_id",
            sa.BigInteger(),
            sa.ForeignKey("persona_versions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("a", sa.Text(), nullable=False),
        sa.Column("b", sa.Text(), nullable=False),
        sa.Column(
            "note",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("a <> b", name="ck_persona_conflicts_distinct"),
    )
    op.create_index(
        "idx_persona_conflicts_version",
        "persona_conflicts",
        ["version_id"],
    )


def downgrade() -> None:
    op.drop_table("persona_conflicts")
    op.drop_table("persona_claim_evidence")
    op.drop_table("persona_claims")
    op.drop_column("users", "active_persona_version_id")
    op.drop_table("persona_versions")
