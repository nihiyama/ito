"""reviewed replies"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "cdcc80785083"
down_revision: str | Sequence[str] | None = "1dd67d3fc36c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM outbox WHERE kind='answer' AND status IN ('sending','unknown')) THEN
        RAISE EXCEPTION 'Reconcile legacy answers before migration';
    END IF;
END $$;""")
    op.create_table(
        "reply_drafts",
        sa.Column("id", sa.BIGINT(), autoincrement=True, nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("version", sa.INTEGER(), server_default=sa.text("0"), nullable=False),
        sa.Column("revisions", sa.INTEGER(), server_default=sa.text("0"), nullable=False),
        sa.Column("status", sa.TEXT(), server_default=sa.text("'composing'"), nullable=False),
        sa.Column("reason", sa.TEXT(), server_default=sa.text("''"), nullable=False),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            (
                "status IN ('composing', 'needs_input', 'awaiting_approval', "
                "'delivery_pending', 'delivered', 'discarded', 'stale', 'blocked')"
            ),
            name="reply_drafts_status_check",
        ),
        sa.CheckConstraint(
            "revisions >= 0 AND revisions <= 3", name="reply_drafts_revisions_check"
        ),
        sa.CheckConstraint("version >= 0", name="reply_drafts_version_check"),
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.id"], name="reply_drafts_case_id_fkey", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name="reply_drafts_pkey"),
    )
    op.create_index(
        "reply_one_active",
        "reply_drafts",
        ["case_id"],
        unique=True,
        postgresql_where=sa.text("(status NOT IN ('discarded', 'delivered'))"),
    )
    op.create_table(
        "reply_versions",
        sa.Column("draft_id", sa.BIGINT(), nullable=False),
        sa.Column("version", sa.INTEGER(), nullable=False),
        sa.Column("body", sa.TEXT(), nullable=False),
        sa.Column("body_hash", sa.TEXT(), nullable=False),
        sa.Column("questions", postgresql.JSONB(), nullable=False),
        sa.Column("points", postgresql.JSONB(), nullable=False),
        sa.Column("input_refs", postgresql.JSONB(), nullable=False),
        sa.Column("input_hash", sa.TEXT(), nullable=False),
        sa.Column("epoch", sa.BIGINT(), nullable=False),
        sa.Column("generation", sa.BIGINT(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=True),
        sa.Column("preview_id", sa.UUID(), nullable=True),
        sa.Column("preview_body", sa.TEXT(), server_default=sa.text("''"), nullable=False),
        sa.CheckConstraint("version > 0", name="reply_versions_version_check"),
        sa.ForeignKeyConstraint(
            ["draft_id"],
            ["reply_drafts.id"],
            name="reply_versions_draft_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["preview_id"],
            ["outbox.id"],
            name="reply_versions_preview_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["worker_runs.id"], name="reply_versions_run_id_fkey", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("draft_id", "version", name="reply_versions_pkey"),
    )
    op.create_table(
        "reply_approvals",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("draft_id", sa.BIGINT(), nullable=False),
        sa.Column("version", sa.INTEGER(), nullable=False),
        sa.Column("reviewer_id", sa.TEXT(), nullable=False),
        sa.Column("post_id", sa.TEXT(), nullable=False),
        sa.Column("post_revision", sa.BIGINT(), nullable=False),
        sa.Column("body_hash", sa.TEXT(), nullable=False),
        sa.Column("input_hash", sa.TEXT(), nullable=False),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["draft_id", "version"],
            ["reply_versions.draft_id", "reply_versions.version"],
            name="reply_approvals_draft_id_version_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="reply_approvals_pkey"),
        sa.UniqueConstraint("draft_id", "version", name="reply_approvals_draft_id_version_key"),
        sa.UniqueConstraint("post_id", name="reply_approvals_post_id_key"),
    )
    op.add_column(
        "cases", sa.Column("edit_calls", sa.INTEGER(), server_default=sa.text("0"), nullable=False)
    )
    op.add_column(
        "cases",
        sa.Column("edit_cost_nano", sa.BIGINT(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column("outbox", sa.Column("reply_approval_id", sa.UUID(), nullable=True))
    op.create_index(
        "reply_delivery_once",
        "outbox",
        ["reply_approval_id"],
        unique=True,
        postgresql_where=sa.text("(reply_approval_id IS NOT NULL)"),
    )
    op.create_foreign_key(
        "outbox_reply_approval_id_fkey",
        "outbox",
        "reply_approvals",
        ["reply_approval_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.add_column(
        "worker_contexts",
        sa.Column("purpose", sa.TEXT(), server_default=sa.text("'general'"), nullable=False),
    )
    op.drop_constraint(op.f("worker_contexts_case_id_key"), "worker_contexts", type_="unique")
    op.create_unique_constraint(
        "worker_contexts_case_id_purpose_key", "worker_contexts", ["case_id", "purpose"]
    )
    op.add_column(
        "worker_runs",
        sa.Column("purpose", sa.TEXT(), server_default=sa.text("'general'"), nullable=False),
    )
    op.add_column(
        "worker_runs",
        sa.Column(
            "schema_version",
            sa.TEXT(),
            server_default=sa.text("'case_proposal/v1'"),
            nullable=False,
        ),
    )
    op.add_column("worker_runs", sa.Column("reply_draft_id", sa.BIGINT(), nullable=True))
    op.add_column("worker_runs", sa.Column("reply_version", sa.INTEGER(), nullable=True))
    op.create_foreign_key(
        "worker_runs_reply_draft_id_fkey",
        "worker_runs",
        "reply_drafts",
        ["reply_draft_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_check_constraint("cases_edit_calls_check", "cases", "edit_calls >= 0")
    op.create_check_constraint("cases_edit_cost_nano_check", "cases", "edit_cost_nano >= 0")
    op.create_check_constraint(
        "worker_contexts_purpose_check", "worker_contexts", "purpose IN ('general', 'reply_edit')"
    )
    op.create_check_constraint(
        "reply_run_target",
        "worker_runs",
        (
            "purpose = 'general' AND reply_draft_id IS NULL AND reply_version IS NULL "
            "AND schema_version = 'case_proposal/v1' OR purpose = 'reply_edit' AND "
            "reply_draft_id IS NOT NULL AND reply_version > 0 AND schema_version = "
            "'reply_proposal/v1'"
        ),
    )
    op.create_check_constraint(
        "worker_runs_purpose_check", "worker_runs", "purpose IN ('general', 'reply_edit')"
    )
    op.execute("""WITH canceled AS (
    UPDATE outbox SET status='canceled',body='',reason='reply_migration'
    WHERE kind='answer' AND status IN ('ready','retry_wait') RETURNING case_id
)
INSERT INTO outbox(id,case_id,kind,channel_id,root_id,body,epoch)
SELECT gen_random_uuid(),c.id,'notice',c.reviewer_channel,c.reviewer_root,
    '回答の送信方式が変わりました。@ito と普通の文章で回答案を依頼し、'
    '表示された案ID・版で送信してください。',c.epoch
FROM cases c WHERE c.id IN (SELECT case_id FROM canceled);""")
    op.execute("""UPDATE cases SET state='review_pending',waiting='reviewer',
    next_action='回答案を作成・確認'
WHERE state<>'archived' AND id IN (
    SELECT case_id FROM outbox WHERE reason='reply_migration'
);""")


def downgrade() -> None:
    op.drop_constraint("cases_edit_calls_check", "cases", type_="check")
    op.drop_constraint("cases_edit_cost_nano_check", "cases", type_="check")
    op.drop_constraint("worker_contexts_purpose_check", "worker_contexts", type_="check")
    op.drop_constraint("reply_run_target", "worker_runs", type_="check")
    op.drop_constraint("worker_runs_purpose_check", "worker_runs", type_="check")
    op.drop_constraint("worker_runs_reply_draft_id_fkey", "worker_runs", type_="foreignkey")
    op.drop_column("worker_runs", "reply_version")
    op.drop_column("worker_runs", "reply_draft_id")
    op.drop_column("worker_runs", "schema_version")
    op.drop_column("worker_runs", "purpose")
    op.drop_constraint("worker_contexts_case_id_purpose_key", "worker_contexts", type_="unique")
    op.create_unique_constraint(op.f("worker_contexts_case_id_key"), "worker_contexts", ["case_id"])
    op.drop_column("worker_contexts", "purpose")
    op.drop_constraint("outbox_reply_approval_id_fkey", "outbox", type_="foreignkey")
    op.drop_index("reply_delivery_once", table_name="outbox")
    op.drop_column("outbox", "reply_approval_id")
    op.drop_column("cases", "edit_cost_nano")
    op.drop_column("cases", "edit_calls")
    op.drop_table("reply_approvals")
    op.drop_table("reply_versions")
    op.drop_index("reply_one_active", table_name="reply_drafts")
    op.drop_table("reply_drafts")
