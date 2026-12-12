from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from core.models.base import Base


class Inbox(Base):
    __tablename__ = "inbox"
    __table_args__ = (
        sa.Index("inbox_pending", "received_at", postgresql_where=sa.text("(NOT processed)")),
    )

    event_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    post_id: Mapped[str] = mapped_column(sa.Text)
    kind: Mapped[str] = mapped_column(sa.Text)
    revision_ms: Mapped[int] = mapped_column(sa.BigInteger)
    channel_id: Mapped[str] = mapped_column(sa.Text)
    root_id: Mapped[str] = mapped_column(sa.Text)
    case_id: Mapped[UUID | None] = mapped_column(sa.ForeignKey("cases.id", ondelete="CASCADE"))
    payload: Mapped[Any] = mapped_column(JSONB, nullable=False)
    processed: Mapped[bool] = mapped_column(server_default=sa.text("false"))
    received_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )
    context_floor_ms: Mapped[int] = mapped_column(sa.BigInteger, server_default=sa.text("0"))


class Outbox(Base):
    __tablename__ = "outbox"
    __table_args__ = (
        sa.CheckConstraint(
            (
                "status IN ('ready', 'sending', 'sent', 'retry_wait', 'failed', 'unknown', "
                "'canceled')"
            ),
            name="outbox_status_check",
        ),
        sa.Index(
            "outbox_pending",
            "available_at",
            "created_at",
            postgresql_where=sa.text("(status IN ('ready', 'retry_wait'))"),
        ),
        sa.Index(
            "reply_delivery_once",
            "reply_approval_id",
            unique=True,
            postgresql_where=sa.text("(reply_approval_id IS NOT NULL)"),
        ),
        sa.Index(
            "worker_delivery_once",
            "worker_run_id",
            "kind",
            unique=True,
            postgresql_where=sa.text("(worker_run_id IS NOT NULL)"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    case_id: Mapped[UUID | None] = mapped_column(sa.ForeignKey("cases.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(sa.Text)
    channel_id: Mapped[str] = mapped_column(sa.Text)
    root_id: Mapped[str | None] = mapped_column(sa.Text)
    body: Mapped[str] = mapped_column(sa.Text)
    source_post_id: Mapped[str | None] = mapped_column(sa.Text)
    source_revision: Mapped[int | None] = mapped_column(sa.BigInteger)
    epoch: Mapped[int | None] = mapped_column(sa.BigInteger)
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'ready'"))
    attempts: Mapped[int] = mapped_column(server_default=sa.text("0"))
    external_post_id: Mapped[str | None] = mapped_column(sa.Text)
    reason: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))
    available_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )
    worker_run_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("worker_runs.id", ondelete="CASCADE")
    )
    automation_generation: Mapped[int | None] = mapped_column(sa.BigInteger)
    depends_on: Mapped[UUID | None] = mapped_column(sa.ForeignKey("outbox.id", ondelete="CASCADE"))
    reply_approval_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey(
            "reply_approvals.id",
            ondelete="CASCADE",
            use_alter=True,
            name="outbox_reply_approval_id_fkey",
        )
    )
    perspective_candidate_id: Mapped[int | None] = mapped_column(
        sa.BigInteger,
        sa.ForeignKey(
            "perspective_candidates.id",
            ondelete="SET NULL",
            use_alter=True,
            name="outbox_perspective_candidate_id_fkey",
        ),
    )
    perspective_version_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey(
            "perspective_versions.id",
            ondelete="SET NULL",
            use_alter=True,
            name="outbox_perspective_version_id_fkey",
        )
    )
    perspective_application_id: Mapped[int | None] = mapped_column(
        sa.BigInteger,
        sa.ForeignKey(
            "perspective_applications.id",
            ondelete="SET NULL",
            use_alter=True,
            name="outbox_perspective_application_id_fkey",
        ),
    )
