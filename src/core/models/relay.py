from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from core.models.base import Base


class RelayConfig(Base):
    __tablename__ = "relay_config"
    __table_args__ = (
        sa.CheckConstraint("review_channel <> reviewer_channel", name="relay_config_check"),
        sa.CheckConstraint("singleton", name="relay_config_singleton_check"),
    )

    singleton: Mapped[bool] = mapped_column(primary_key=True, server_default=sa.text("true"))
    server_url: Mapped[str] = mapped_column(sa.Text)
    reviewer_channel: Mapped[str] = mapped_column(sa.Text)
    review_channel: Mapped[str | None] = mapped_column(sa.Text)
    bot_id: Mapped[str | None] = mapped_column(sa.Text)
    reviewer_id: Mapped[str | None] = mapped_column(sa.Text)


class ChannelSync(Base):
    __tablename__ = "channel_sync"

    channel_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    active: Mapped[bool] = mapped_column(server_default=sa.text("true"))
    complete: Mapped[bool] = mapped_column(server_default=sa.text("false"))
    cursor_ms: Mapped[int] = mapped_column(sa.BigInteger)
    accept_after_ms: Mapped[int] = mapped_column(sa.BigInteger)
    context_after_ms: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))
    issue: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))


class Case(Base):
    __tablename__ = "cases"
    __table_args__ = (
        sa.CheckConstraint("edit_calls >= 0", name="cases_edit_calls_check"),
        sa.CheckConstraint("edit_cost_nano >= 0", name="cases_edit_cost_nano_check"),
        sa.CheckConstraint("perspective_calls >= 0", name="cases_perspective_calls_check"),
        sa.CheckConstraint("perspective_cost_nano >= 0", name="cases_perspective_cost_nano_check"),
        sa.CheckConstraint("response_mode IN ('relay', 'model')", name="cases_response_mode_check"),
        sa.UniqueConstraint(
            "reviewer_channel", "reviewer_root", name="cases_reviewer_channel_reviewer_root_key"
        ),
        sa.CheckConstraint("source_calls >= 0", name="cases_source_calls_check"),
        sa.UniqueConstraint(
            "source_channel", "source_root", name="cases_source_channel_source_root_key"
        ),
        sa.CheckConstraint(
            "source_contract_version IN ('', 'source-review-v1')",
            name="cases_source_contract_version_check",
        ),
        sa.CheckConstraint("source_cost_nano >= 0", name="cases_source_cost_nano_check"),
        sa.CheckConstraint(
            (
                "state IN ('review_pending', 'reply_pending', 'answered', "
                "'delivery_blocked', 'archived', 'bot_pending', 'awaiting_user')"
            ),
            name="cases_state_check",
        ),
        sa.CheckConstraint(
            "waiting IN ('reviewer', 'requester', 'bot', 'none')", name="cases_waiting_check"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    requester_id: Mapped[str] = mapped_column(sa.Text)
    reviewer_id: Mapped[str] = mapped_column(sa.Text)
    source_channel: Mapped[str] = mapped_column(sa.Text, sa.ForeignKey("channel_sync.channel_id"))
    source_root: Mapped[str] = mapped_column(sa.Text)
    reviewer_channel: Mapped[str] = mapped_column(sa.Text)
    reviewer_root: Mapped[str | None] = mapped_column(sa.Text)
    state: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'review_pending'"))
    waiting: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'reviewer'"))
    next_action: Mapped[str] = mapped_column(
        sa.Text, server_default=sa.text("'確認・レビュー・送信指示'")
    )
    version: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("1"))
    epoch: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("1"))
    context_complete: Mapped[bool] = mapped_column(server_default=sa.text("false"))
    context_floor_ms: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))
    end_reason: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )
    response_mode: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'relay'"))
    model_profile: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'disabled'"))
    model_name: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))
    evaluation_id: Mapped[UUID | None] = mapped_column(sa.ForeignKey("evaluations.id"))
    context_id: Mapped[UUID | None]
    automation_generation: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))
    review_pending: Mapped[bool] = mapped_column(server_default=sa.text("false"))
    clarification_count: Mapped[int] = mapped_column(server_default=sa.text("0"))
    model_calls: Mapped[int] = mapped_column(server_default=sa.text("0"))
    model_cost_nano: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))
    model_blocked: Mapped[bool] = mapped_column(server_default=sa.text("false"))
    edit_calls: Mapped[int] = mapped_column(server_default=sa.text("0"))
    edit_cost_nano: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))
    source_contract_version: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))
    source_generation: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))
    source_calls: Mapped[int] = mapped_column(server_default=sa.text("0"))
    source_cost_nano: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))
    source_next_id: Mapped[int] = mapped_column(server_default=sa.text("1"))
    source_deleting: Mapped[bool] = mapped_column(server_default=sa.text("false"))
    source_storage_id: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))
    perspective_scope_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("perspective_scopes.id")
    )
    perspective_calls: Mapped[int] = mapped_column(server_default=sa.text("0"))
    perspective_cost_nano: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))
    perspective_evidence_generation: Mapped[int] = mapped_column(
        sa.BigInteger, server_default=sa.text("0")
    )


class CasePost(Base):
    __tablename__ = "case_posts"

    post_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    case_id: Mapped[UUID] = mapped_column(sa.ForeignKey("cases.id", ondelete="CASCADE"))
    channel_id: Mapped[str] = mapped_column(sa.Text)
    root_id: Mapped[str] = mapped_column(sa.Text)
    user_id: Mapped[str] = mapped_column(sa.Text)
    message: Mapped[str] = mapped_column(sa.Text)
    create_ms: Mapped[int] = mapped_column(sa.BigInteger)
    revision_ms: Mapped[int] = mapped_column(sa.BigInteger)
    deleted: Mapped[bool] = mapped_column(server_default=sa.text("false"))
    file_ids: Mapped[Any] = mapped_column(
        JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False
    )
