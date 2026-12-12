from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from core.models.base import Base


class ReplyDraft(Base):
    __tablename__ = "reply_drafts"
    __table_args__ = (
        sa.CheckConstraint(
            "revisions >= 0 AND revisions <= 3", name="reply_drafts_revisions_check"
        ),
        sa.CheckConstraint(
            (
                "status IN ('composing', 'needs_input', 'awaiting_approval', "
                "'delivery_pending', 'delivered', 'discarded', 'stale', 'blocked')"
            ),
            name="reply_drafts_status_check",
        ),
        sa.CheckConstraint("version >= 0", name="reply_drafts_version_check"),
        sa.Index(
            "reply_one_active",
            "case_id",
            unique=True,
            postgresql_where=sa.text("(status NOT IN ('discarded', 'delivered'))"),
        ),
    )

    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    case_id: Mapped[UUID] = mapped_column(sa.ForeignKey("cases.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(server_default=sa.text("0"))
    revisions: Mapped[int] = mapped_column(server_default=sa.text("0"))
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'composing'"))
    reason: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )


class ReplyVersion(Base):
    __tablename__ = "reply_versions"
    __table_args__ = (sa.CheckConstraint("version > 0", name="reply_versions_version_check"),)

    draft_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.ForeignKey("reply_drafts.id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int] = mapped_column(primary_key=True)
    body: Mapped[str] = mapped_column(sa.Text)
    body_hash: Mapped[str] = mapped_column(sa.Text)
    questions: Mapped[Any] = mapped_column(JSONB, nullable=False)
    points: Mapped[Any] = mapped_column(JSONB, nullable=False)
    input_refs: Mapped[Any] = mapped_column(JSONB, nullable=False)
    input_hash: Mapped[str] = mapped_column(sa.Text)
    epoch: Mapped[int] = mapped_column(sa.BigInteger)
    generation: Mapped[int] = mapped_column(sa.BigInteger)
    run_id: Mapped[UUID | None] = mapped_column(sa.ForeignKey("worker_runs.id", ondelete="CASCADE"))
    preview_id: Mapped[UUID | None] = mapped_column(sa.ForeignKey("outbox.id", ondelete="SET NULL"))
    preview_body: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("''"))


class ReplyApproval(Base):
    __tablename__ = "reply_approvals"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["draft_id", "version"],
            ["reply_versions.draft_id", "reply_versions.version"],
            ondelete="CASCADE",
            name="reply_approvals_draft_id_version_fkey",
        ),
        sa.UniqueConstraint("draft_id", "version", name="reply_approvals_draft_id_version_key"),
        sa.UniqueConstraint("post_id", name="reply_approvals_post_id_key"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    draft_id: Mapped[int] = mapped_column(sa.BigInteger)
    version: Mapped[int]
    reviewer_id: Mapped[str] = mapped_column(sa.Text)
    post_id: Mapped[str] = mapped_column(sa.Text)
    post_revision: Mapped[int] = mapped_column(sa.BigInteger)
    body_hash: Mapped[str] = mapped_column(sa.Text)
    input_hash: Mapped[str] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.text("now()")
    )
