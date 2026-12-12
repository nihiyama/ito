from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from core.models.base import Base


class SourceMaterial(Base):
    __tablename__ = "source_materials"
    __table_args__ = (
        sa.UniqueConstraint("case_id", "number", name="source_materials_case_id_number_key"),
        sa.CheckConstraint(
            "kind IN ('markdown', 'pdf', 'git')", name="source_materials_kind_check"
        ),
        sa.CheckConstraint(
            "status IN ('active', 'excluded', 'unavailable')", name="source_materials_status_check"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    case_id: Mapped[UUID] = mapped_column(sa.ForeignKey("cases.id", ondelete="CASCADE"))
    number: Mapped[int]
    kind: Mapped[str] = mapped_column(sa.Text)
    name: Mapped[str] = mapped_column(sa.Text)
    origin_post: Mapped[str] = mapped_column(sa.Text)
    file_id: Mapped[str | None] = mapped_column(sa.Text)
    repo_alias: Mapped[str | None] = mapped_column(sa.Text)
    current_version: Mapped[int] = mapped_column(server_default=sa.text("0"))
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'active'"))


class SourceVersion(Base):
    __tablename__ = "source_versions"
    __table_args__ = (
        sa.UniqueConstraint(
            "material_id", "version", name="source_versions_material_id_version_key"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    material_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("source_materials.id", ondelete="CASCADE")
    )
    version: Mapped[int]
    content_hash: Mapped[str] = mapped_column(sa.Text)
    storage_key: Mapped[str] = mapped_column(sa.Text)
    metadata_: Mapped[Any] = mapped_column("metadata", JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )


class SourceRead(Base):
    __tablename__ = "source_reads"
    __table_args__ = (
        sa.UniqueConstraint("run_id", "citation", name="source_reads_run_id_citation_key"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    case_id: Mapped[UUID] = mapped_column(sa.ForeignKey("cases.id", ondelete="CASCADE"))
    run_id: Mapped[UUID] = mapped_column(sa.ForeignKey("worker_runs.id", ondelete="CASCADE"))
    material_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("source_materials.id", ondelete="CASCADE")
    )
    version: Mapped[int]
    citation: Mapped[str] = mapped_column(sa.Text)
    location: Mapped[Any] = mapped_column(JSONB, nullable=False)
    excerpt: Mapped[str] = mapped_column(sa.Text)
    visual: Mapped[bool] = mapped_column(server_default=sa.text("false"))


class SourcePreparation(Base):
    __tablename__ = "source_preparations"

    case_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("cases.id", ondelete="CASCADE"), primary_key=True
    )
    generation: Mapped[int] = mapped_column(sa.BigInteger)
    run_id: Mapped[UUID] = mapped_column(sa.ForeignKey("worker_runs.id", ondelete="CASCADE"))
    result: Mapped[Any] = mapped_column(JSONB, nullable=False)
    citations: Mapped[Any] = mapped_column(JSONB, nullable=False)


class SourceDeletion(Base):
    __tablename__ = "source_deletions"

    case_id: Mapped[UUID] = mapped_column(primary_key=True)
    phase: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'pending'"))
    reason: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )


class SourceCleanup(Base):
    __tablename__ = "source_cleanup"

    storage_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    case_id: Mapped[UUID] = mapped_column(sa.ForeignKey("cases.id", ondelete="CASCADE"))
