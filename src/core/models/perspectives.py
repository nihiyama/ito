from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from core.models.base import Base


class PerspectiveScope(Base):
    __tablename__ = "perspective_scopes"
    __table_args__ = (
        sa.UniqueConstraint(
            "evaluation_id",
            "reviewer_id",
            "corpus",
            name="perspective_scopes_evaluation_id_reviewer_id_corpus_key",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    evaluation_id: Mapped[UUID] = mapped_column(sa.ForeignKey("evaluations.id", ondelete="CASCADE"))
    reviewer_id: Mapped[str] = mapped_column(sa.Text)
    corpus: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'main'"))
    generation: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))


class PerspectiveApplication(Base):
    __tablename__ = "perspective_applications"
    __table_args__ = (
        sa.CheckConstraint(
            "status IN ('active', 'invalid')", name="perspective_applications_status_check"
        ),
    )

    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    case_id: Mapped[UUID] = mapped_column(sa.ForeignKey("cases.id", ondelete="CASCADE"))
    scope_id: Mapped[UUID] = mapped_column(sa.ForeignKey("perspective_scopes.id"))
    run_id: Mapped[UUID | None] = mapped_column(sa.ForeignKey("worker_runs.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(server_default=sa.text("1"))
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'active'"))
    bindings: Mapped[Any] = mapped_column(JSONB, nullable=False)
    result: Mapped[Any] = mapped_column(JSONB, nullable=False)
    evidence: Mapped[Any] = mapped_column(JSONB, nullable=False)
    snapshot: Mapped[Any] = mapped_column(JSONB, nullable=False)
    skill_version: Mapped[str] = mapped_column(sa.Text)
    preview_id: Mapped[UUID | None] = mapped_column(sa.ForeignKey("outbox.id", ondelete="SET NULL"))
    preview_body: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))
    trial_candidate_id: Mapped[int | None] = mapped_column(
        sa.BigInteger, sa.ForeignKey("perspective_candidates.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )


class PerspectiveCandidate(Base):
    __tablename__ = "perspective_candidates"
    __table_args__ = (
        sa.CheckConstraint(
            "kind IN ('new', 'revise', 'procedure')", name="perspective_candidates_kind_check"
        ),
        sa.CheckConstraint(
            "rounds >= 0 AND rounds <= 3", name="perspective_candidates_rounds_check"
        ),
        sa.CheckConstraint(
            (
                "status IN ('pending', 'needs_input', 'trial', 'reevaluated', 'adopted', "
                "'rejected', 'invalid')"
            ),
            name="perspective_candidates_status_check",
        ),
    )

    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    case_id: Mapped[UUID] = mapped_column(sa.ForeignKey("cases.id", ondelete="CASCADE"))
    scope_id: Mapped[UUID] = mapped_column(sa.ForeignKey("perspective_scopes.id"))
    version: Mapped[int] = mapped_column(server_default=sa.text("1"))
    kind: Mapped[str] = mapped_column(sa.Text)
    base_id: Mapped[UUID | None] = mapped_column(sa.ForeignKey("perspective_versions.id"))
    series_id: Mapped[UUID]
    rounds: Mapped[int] = mapped_column(server_default=sa.text("0"))
    status: Mapped[str] = mapped_column(sa.Text)
    payload: Mapped[Any] = mapped_column(JSONB, nullable=False)
    evidence: Mapped[Any] = mapped_column(JSONB, nullable=False)
    roots: Mapped[Any] = mapped_column(JSONB, nullable=False)
    preview_id: Mapped[UUID | None] = mapped_column(sa.ForeignKey("outbox.id", ondelete="SET NULL"))
    preview_body: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))
    trial: Mapped[Any] = mapped_column(JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False)
    trial_preview_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("outbox.id", ondelete="SET NULL")
    )
    trial_body: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )


class PerspectiveVersion(Base):
    __tablename__ = "perspective_versions"
    __table_args__ = (
        sa.UniqueConstraint("number", "version", name="perspective_versions_number_version_key"),
        sa.CheckConstraint(
            "status IN ('active', 'superseded', 'retired', 'invalid')",
            name="perspective_versions_status_check",
        ),
        sa.CheckConstraint("version > 0", name="perspective_versions_version_check"),
        sa.Index(
            "perspective_current",
            "number",
            unique=True,
            postgresql_where=sa.text("(status = 'active')"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    number: Mapped[int] = mapped_column(
        sa.BigInteger,
        server_default=sa.text("nextval('perspective_versions_number_seq'::regclass)"),
    )
    version: Mapped[int]
    scope_id: Mapped[UUID] = mapped_column(sa.ForeignKey("perspective_scopes.id"))
    case_id: Mapped[UUID] = mapped_column(sa.ForeignKey("cases.id"))
    payload: Mapped[Any] = mapped_column(JSONB, nullable=False)
    evidence: Mapped[Any] = mapped_column(JSONB, nullable=False)
    roots: Mapped[Any] = mapped_column(JSONB, nullable=False)
    preview_id: Mapped[UUID | None] = mapped_column(sa.ForeignKey("outbox.id", ondelete="SET NULL"))
    preview_body: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))
    status: Mapped[str] = mapped_column(sa.Text)
    reviewer_id: Mapped[str] = mapped_column(sa.Text)
    confirmation_post: Mapped[str] = mapped_column(sa.Text)
    valid_from: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )
    valid_to: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )


class PerspectiveEvaluation(Base):
    __tablename__ = "perspective_evaluations"
    __table_args__ = (
        sa.CheckConstraint(
            "outcome IN ('有用', '不要', '条件違い')", name="perspective_evaluations_outcome_check"
        ),
        sa.UniqueConstraint("post_id", name="perspective_evaluations_post_id_key"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    application_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("perspective_applications.id", ondelete="CASCADE")
    )
    version: Mapped[int]
    reviewer_id: Mapped[str] = mapped_column(sa.Text)
    post_id: Mapped[str] = mapped_column(sa.Text)
    post_revision: Mapped[int] = mapped_column(sa.BigInteger)
    outcome: Mapped[str] = mapped_column(sa.Text)
    reason: Mapped[str] = mapped_column(sa.Text)
    scores: Mapped[Any] = mapped_column(
        JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )


class PerspectiveEvent(Base):
    __tablename__ = "perspective_events"
    __table_args__ = (
        sa.CheckConstraint(
            "kind IN ('extract', 'revise', 'improve', 'trial')",
            name="perspective_events_kind_check",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'queued', 'done', 'failed', 'stale')",
            name="perspective_events_status_check",
        ),
    )

    event_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    case_id: Mapped[UUID] = mapped_column(sa.ForeignKey("cases.id", ondelete="CASCADE"))
    approval_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("reply_approvals.id", ondelete="CASCADE")
    )
    candidate_id: Mapped[int | None] = mapped_column(
        sa.BigInteger, sa.ForeignKey("perspective_candidates.id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(sa.Text)
    trigger_post: Mapped[str] = mapped_column(sa.Text)
    instruction: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'pending'"))
    run_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("worker_runs.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )


class PerspectiveDependency(Base):
    __tablename__ = "perspective_dependencies"

    case_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("cases.id", ondelete="CASCADE"), primary_key=True
    )
    perspective_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("perspective_versions.id", ondelete="CASCADE"), primary_key=True
    )
    run_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("worker_runs.id", ondelete="CASCADE"), primary_key=True
    )


class PerspectiveNode(Base):
    __tablename__ = "perspective_nodes"
    __table_args__ = (
        sa.CheckConstraint(
            "confirmation IN ('candidate', 'confirmed', 'observed', 'invalid')",
            name="perspective_nodes_confirmation_check",
        ),
        sa.CheckConstraint(
            (
                "kind IN ('evidence', 'candidate', 'perspective', 'condition', 'exception', "
                "'application', 'evaluation', 'run')"
            ),
            name="perspective_nodes_kind_check",
        ),
        sa.CheckConstraint("version > 0", name="perspective_nodes_version_check"),
    )

    scope_id: Mapped[UUID] = mapped_column(sa.ForeignKey("perspective_scopes.id"), primary_key=True)
    id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    case_id: Mapped[UUID] = mapped_column(sa.ForeignKey("cases.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(sa.Text)
    version: Mapped[int]
    metadata_: Mapped[Any] = mapped_column(
        "metadata", JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False
    )
    confirmation: Mapped[str] = mapped_column(sa.Text)
    valid_from: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )
    valid_to: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )


class PerspectiveSearch(Base):
    __tablename__ = "perspective_search"

    perspective_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("perspective_versions.id", ondelete="CASCADE"), primary_key=True
    )
    search_text: Mapped[str] = mapped_column(sa.Text)


class PerspectiveDeletion(Base):
    __tablename__ = "perspective_deletions"

    case_id: Mapped[UUID] = mapped_column(primary_key=True)
    phase: Mapped[str] = mapped_column(sa.Text)
    plan: Mapped[Any] = mapped_column(JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False)
    reason: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )


class PerspectiveInvalidation(Base):
    __tablename__ = "perspective_invalidations"

    perspective_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("perspective_versions.id", ondelete="CASCADE"), primary_key=True
    )
    reason: Mapped[str] = mapped_column(sa.Text)
    redacted: Mapped[bool] = mapped_column(server_default=sa.text("false"))
    completed: Mapped[bool] = mapped_column(server_default=sa.text("false"))


class PerspectiveSourceInvalidation(Base):
    __tablename__ = "perspective_source_invalidations"

    case_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("cases.id", ondelete="CASCADE"), primary_key=True
    )
    reason: Mapped[str] = mapped_column(sa.Text)
    redacted: Mapped[bool]
    changed_post: Mapped[str | None] = mapped_column(sa.Text)


class PerspectiveRelation(Base):
    __tablename__ = "perspective_relations"
    __table_args__ = (
        sa.CheckConstraint("source <> target", name="perspective_relations_check"),
        sa.CheckConstraint(
            "confirmation IN ('candidate', 'confirmed', 'observed', 'invalid')",
            name="perspective_relations_confirmation_check",
        ),
        sa.CheckConstraint(
            (
                "kind IN ('supports', 'counters', 'requires-condition', 'has-exception', "
                "'supersedes', 'applied-in', 'evaluated-by', 'proposes-change', "
                "'depends-on')"
            ),
            name="perspective_relations_kind_check",
        ),
        sa.ForeignKeyConstraint(
            ["scope_id", "source"],
            ["perspective_nodes.scope_id", "perspective_nodes.id"],
            ondelete="CASCADE",
            name="perspective_relations_scope_id_source_fkey",
        ),
        sa.UniqueConstraint(
            "scope_id",
            "source",
            "target",
            "kind",
            name="perspective_relations_scope_id_source_target_kind_key",
        ),
        sa.ForeignKeyConstraint(
            ["scope_id", "target"],
            ["perspective_nodes.scope_id", "perspective_nodes.id"],
            ondelete="CASCADE",
            name="perspective_relations_scope_id_target_fkey",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    scope_id: Mapped[UUID] = mapped_column(sa.ForeignKey("perspective_scopes.id"))
    source: Mapped[str] = mapped_column(sa.Text)
    target: Mapped[str] = mapped_column(sa.Text)
    kind: Mapped[str] = mapped_column(sa.Text)
    reason: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))
    evidence: Mapped[Any] = mapped_column(
        JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False
    )
    confirmation: Mapped[str] = mapped_column(sa.Text)
    valid_from: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )
    valid_to: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )
