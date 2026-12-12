from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from core.models.base import Base


class Evaluation(Base):
    __tablename__ = "evaluations"
    __table_args__ = (
        sa.CheckConstraint(
            (
                "limit_nano > 0 AND (contract_version = 'legacy-v1' AND limit_nano <= "
                "'5000000000' OR (contract_version IN ('source-review-v1', "
                "'review-perspectives-v1')) AND limit_nano <= '10000000000')"
            ),
            name="evaluations_check",
        ),
        sa.CheckConstraint(
            ("contract_version IN ('legacy-v1', 'source-review-v1', 'review-perspectives-v1')"),
            name="evaluations_contract_version_check",
        ),
        sa.CheckConstraint(
            "profile IN ('mock', 'openai', 'litellm')", name="evaluations_profile_check"
        ),
        sa.CheckConstraint("spent_nano >= 0", name="evaluations_spent_nano_check"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    profile: Mapped[str] = mapped_column(sa.Text)
    spent_nano: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))
    limit_nano: Mapped[int | None] = mapped_column(
        sa.BigInteger, server_default=sa.text("'5000000000'")
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )
    contract_version: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'legacy-v1'"))


class WorkerContext(Base):
    __tablename__ = "worker_contexts"
    __table_args__ = (
        sa.UniqueConstraint("case_id", "purpose", name="worker_contexts_case_id_purpose_key"),
        sa.CheckConstraint(
            "purpose IN ('general', 'reply_edit', 'source_prepare', 'perspective_extract')",
            name="worker_contexts_purpose_check",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    case_id: Mapped[UUID] = mapped_column(sa.ForeignKey("cases.id", ondelete="CASCADE"))
    snapshot: Mapped[Any] = mapped_column(JSONB, nullable=False)
    input_refs: Mapped[Any] = mapped_column(JSONB, nullable=False)
    input_hash: Mapped[str] = mapped_column(sa.Text)
    skill_version: Mapped[str] = mapped_column(sa.Text)
    purpose: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'general'"))


class WorkerRun(Base):
    __tablename__ = "worker_runs"
    __table_args__ = (
        sa.CheckConstraint(
            (
                "purpose = 'reply_edit' AND reply_draft_id IS NOT NULL AND reply_version > 0 "
                "AND schema_version = 'reply_proposal/v1' OR purpose = 'general' AND "
                "reply_draft_id IS NULL AND reply_version IS NULL AND schema_version = "
                "'case_proposal/v1' OR purpose = 'source_prepare' AND reply_draft_id IS NULL "
                "AND reply_version IS NULL AND schema_version = 'source_proposal/v1' OR "
                "purpose = 'perspective_extract' AND reply_draft_id IS NULL AND "
                "reply_version IS NULL AND schema_version = 'perspective_proposal/v1'"
            ),
            name="reply_run_target",
        ),
        sa.UniqueConstraint("event_key", name="worker_runs_event_key_key"),
        sa.CheckConstraint(
            "purpose IN ('general', 'reply_edit', 'source_prepare', 'perspective_extract')",
            name="worker_runs_purpose_check",
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'accepted', 'failed', 'stale')",
            name="worker_runs_status_check",
        ),
        sa.Index(
            "perspective_one_active",
            "case_id",
            unique=True,
            postgresql_where=sa.text(
                "((status IN ('queued', 'running')) AND (purpose = 'perspective_extract'))"
            ),
        ),
        sa.Index(
            "worker_one_active",
            "case_id",
            unique=True,
            postgresql_where=sa.text(
                "((status IN ('queued', 'running')) AND (purpose <> 'perspective_extract'))"
            ),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    case_id: Mapped[UUID] = mapped_column(sa.ForeignKey("cases.id", ondelete="CASCADE"))
    context_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("worker_contexts.id", ondelete="CASCADE")
    )
    event_key: Mapped[str] = mapped_column(sa.Text)
    trigger_post_id: Mapped[str] = mapped_column(sa.Text)
    generation: Mapped[int] = mapped_column(sa.BigInteger)
    epoch: Mapped[int] = mapped_column(sa.BigInteger)
    input_hash: Mapped[str] = mapped_column(sa.Text)
    input_refs: Mapped[Any] = mapped_column(JSONB, nullable=False)
    skill_version: Mapped[str] = mapped_column(sa.Text)
    profile: Mapped[str] = mapped_column(sa.Text)
    model: Mapped[str] = mapped_column(sa.Text)
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'queued'"))
    lease_until: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    proposal: Mapped[Any | None] = mapped_column(JSONB)
    reason: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))
    calls: Mapped[int] = mapped_column(server_default=sa.text("0"))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )
    purpose: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'general'"))
    schema_version: Mapped[str] = mapped_column(
        sa.Text, server_default=sa.text("'case_proposal/v1'")
    )
    reply_draft_id: Mapped[int | None] = mapped_column(
        sa.BigInteger, sa.ForeignKey("reply_drafts.id", ondelete="CASCADE")
    )
    reply_version: Mapped[int | None]
    source_generation: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))
    deadline_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    source_request: Mapped[Any] = mapped_column(
        JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False
    )


class ModelCall(Base):
    __tablename__ = "model_calls"
    __table_args__ = (
        sa.UniqueConstraint("run_id", "sequence", name="model_calls_run_id_sequence_key"),
        sa.CheckConstraint(
            "status IN ('sending', 'completed', 'unknown')", name="model_calls_status_check"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    run_id: Mapped[UUID] = mapped_column(sa.ForeignKey("worker_runs.id", ondelete="CASCADE"))
    sequence: Mapped[int]
    status: Mapped[str] = mapped_column(sa.Text)
    reserved_nano: Mapped[int] = mapped_column(sa.BigInteger)
    charged_nano: Mapped[int] = mapped_column(sa.BigInteger)
    input_bound: Mapped[int] = mapped_column(sa.BigInteger)
    input_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    price_version: Mapped[str] = mapped_column(sa.Text)
    visual_input: Mapped[bool] = mapped_column(server_default=sa.text("false"))
    input_payload: Mapped[Any] = mapped_column(
        JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False
    )
