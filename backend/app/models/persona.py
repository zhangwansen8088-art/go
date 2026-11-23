"""Persona snapshots: versions, claims, evidence and conflicts.

A ``persona_versions`` row is one distillation of a user's live material. It
starts ``building``, becomes ``ready`` on success or ``failed`` on error, and
is never edited afterwards (``ready``). ``users.active_persona_version_id``
is the user's explicit choice of which snapshot is in force; it may only point
at a ``ready`` version.

``UNIQUE (user_id, material_fingerprint)`` is the idempotency key: the same
material can only ever produce one version, so a double click is harmless.
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    TIMESTAMP,
    UniqueConstraint,
    text as sa_text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class PersonaVersion(Base):
    """One immutable persona snapshot for a user."""

    __tablename__ = "persona_versions"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "version", name="uq_persona_versions_user_version"
        ),
        CheckConstraint(
            "status IN ('building', 'ready', 'failed')",
            name="ck_persona_versions_status",
        ),
        Index(
            "uq_persona_versions_material",
            "user_id",
            "material_fingerprint",
            unique=True,
        ),
        Index("idx_persona_versions_user", "user_id", "version"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=sa_text("'building'")
    )
    material_fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    material_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=sa_text("0")
    )
    coverage: Mapped[Decimal | None] = mapped_column(Numeric(4, 3), nullable=True)
    pipeline_version: Mapped[str] = mapped_column(Text, nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The task whose attempt is building (or built) this version. A retried
    #: task may resume its own orphaned ``building`` row; another task may not.
    build_task_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("tasks.id"), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=sa_text("now()")
    )


class PersonaClaim(Base):
    """One distilled conclusion inside a version."""

    __tablename__ = "persona_claims"
    __table_args__ = (
        CheckConstraint(
            "dimension IN ('procedure', 'interaction', 'memory', 'personality')",
            name="ck_persona_claims_dimension",
        ),
        CheckConstraint(
            "evidence_level IN ('verbatim', 'artifact', 'impression')",
            name="ck_persona_claims_evidence_level",
        ),
        Index("idx_persona_claims_version", "version_id", "dimension"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    version_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("persona_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    dimension: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_level: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=sa_text("now()")
    )


class PersonaClaimEvidence(Base):
    """The event a claim's quote resolved to (evidence, never soft-deleted)."""

    __tablename__ = "persona_claim_evidence"
    __table_args__ = (
        Index("idx_persona_claim_evidence_event", "event_id"),
    )

    claim_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("persona_claims.id", ondelete="CASCADE"),
        primary_key=True,
    )
    event_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("events.id"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=sa_text("now()")
    )


class PersonaConflict(Base):
    """Two claims in one version that contradict each other."""

    __tablename__ = "persona_conflicts"
    __table_args__ = (
        CheckConstraint("a <> b", name="ck_persona_conflicts_distinct"),
        Index("idx_persona_conflicts_version", "version_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    version_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("persona_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    a: Mapped[str] = mapped_column(Text, nullable=False)
    b: Mapped[str] = mapped_column(Text, nullable=False)
    note: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=sa_text("''")
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=sa_text("now()")
    )
