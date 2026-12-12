"""initial"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "46e27f3c1cfe"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "channel_sync",
        sa.Column("channel_id", sa.TEXT(), nullable=False),
        sa.Column("active", sa.BOOLEAN(), server_default=sa.text("true"), nullable=False),
        sa.Column("complete", sa.BOOLEAN(), server_default=sa.text("false"), nullable=False),
        sa.Column("cursor_ms", sa.BIGINT(), nullable=False),
        sa.Column("accept_after_ms", sa.BIGINT(), nullable=False),
        sa.Column("context_after_ms", sa.BIGINT(), server_default=sa.text("0"), nullable=False),
        sa.Column("issue", sa.TEXT(), server_default=sa.text("''"), nullable=False),
        sa.PrimaryKeyConstraint("channel_id", name="channel_sync_pkey"),
    )
    op.create_table(
        "relay_config",
        sa.Column("singleton", sa.BOOLEAN(), server_default=sa.text("true"), nullable=False),
        sa.Column("server_url", sa.TEXT(), nullable=False),
        sa.Column("reviewer_channel", sa.TEXT(), nullable=False),
        sa.CheckConstraint("singleton", name="relay_config_singleton_check"),
        sa.PrimaryKeyConstraint("singleton", name="relay_config_pkey"),
    )
    op.create_table(
        "cases",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("requester_id", sa.TEXT(), nullable=False),
        sa.Column("reviewer_id", sa.TEXT(), nullable=False),
        sa.Column("source_channel", sa.TEXT(), nullable=False),
        sa.Column("source_root", sa.TEXT(), nullable=False),
        sa.Column("reviewer_channel", sa.TEXT(), nullable=False),
        sa.Column("reviewer_root", sa.TEXT(), nullable=True),
        sa.Column("state", sa.TEXT(), server_default=sa.text("'review_pending'"), nullable=False),
        sa.Column("waiting", sa.TEXT(), server_default=sa.text("'reviewer'"), nullable=False),
        sa.Column(
            "next_action",
            sa.TEXT(),
            server_default=sa.text("'確認・レビュー・送信指示'"),
            nullable=False,
        ),
        sa.Column("version", sa.BIGINT(), server_default=sa.text("1"), nullable=False),
        sa.Column("epoch", sa.BIGINT(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "context_complete", sa.BOOLEAN(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("context_floor_ms", sa.BIGINT(), server_default=sa.text("0"), nullable=False),
        sa.Column("end_reason", sa.TEXT(), nullable=True),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            (
                "state IN ('review_pending', 'reply_pending', 'answered', "
                "'delivery_blocked', 'archived')"
            ),
            name="cases_state_check",
        ),
        sa.CheckConstraint(
            "waiting IN ('reviewer', 'requester', 'bot', 'none')", name="cases_waiting_check"
        ),
        sa.ForeignKeyConstraint(
            ["source_channel"], ["channel_sync.channel_id"], name="cases_source_channel_fkey"
        ),
        sa.PrimaryKeyConstraint("id", name="cases_pkey"),
        sa.UniqueConstraint(
            "reviewer_channel", "reviewer_root", name="cases_reviewer_channel_reviewer_root_key"
        ),
        sa.UniqueConstraint(
            "source_channel", "source_root", name="cases_source_channel_source_root_key"
        ),
    )
    op.create_table(
        "case_posts",
        sa.Column("post_id", sa.TEXT(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("channel_id", sa.TEXT(), nullable=False),
        sa.Column("root_id", sa.TEXT(), nullable=False),
        sa.Column("user_id", sa.TEXT(), nullable=False),
        sa.Column("message", sa.TEXT(), nullable=False),
        sa.Column("create_ms", sa.BIGINT(), nullable=False),
        sa.Column("revision_ms", sa.BIGINT(), nullable=False),
        sa.Column("deleted", sa.BOOLEAN(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "file_ids", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.id"], name="case_posts_case_id_fkey", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("post_id", name="case_posts_pkey"),
    )
    op.create_table(
        "inbox",
        sa.Column("event_key", sa.TEXT(), nullable=False),
        sa.Column("post_id", sa.TEXT(), nullable=False),
        sa.Column("kind", sa.TEXT(), nullable=False),
        sa.Column("revision_ms", sa.BIGINT(), nullable=False),
        sa.Column("channel_id", sa.TEXT(), nullable=False),
        sa.Column("root_id", sa.TEXT(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("processed", sa.BOOLEAN(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "received_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.id"], name="inbox_case_id_fkey", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("event_key", name="inbox_pkey"),
    )
    op.create_index(
        "inbox_pending",
        "inbox",
        ["received_at"],
        unique=False,
        postgresql_where=sa.text("(NOT processed)"),
    )
    op.create_table(
        "outbox",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=True),
        sa.Column("kind", sa.TEXT(), nullable=False),
        sa.Column("channel_id", sa.TEXT(), nullable=False),
        sa.Column("root_id", sa.TEXT(), nullable=True),
        sa.Column("body", sa.TEXT(), nullable=False),
        sa.Column("source_post_id", sa.TEXT(), nullable=True),
        sa.Column("source_revision", sa.BIGINT(), nullable=True),
        sa.Column("epoch", sa.BIGINT(), nullable=True),
        sa.Column("status", sa.TEXT(), server_default=sa.text("'ready'"), nullable=False),
        sa.Column("attempts", sa.INTEGER(), server_default=sa.text("0"), nullable=False),
        sa.Column("external_post_id", sa.TEXT(), nullable=True),
        sa.Column("reason", sa.TEXT(), server_default=sa.text("''"), nullable=False),
        sa.Column(
            "available_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            (
                "status IN ('ready', 'sending', 'sent', 'retry_wait', 'failed', 'unknown', "
                "'canceled')"
            ),
            name="outbox_status_check",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.id"], name="outbox_case_id_fkey", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name="outbox_pkey"),
    )
    op.create_index(
        "outbox_pending",
        "outbox",
        ["available_at", "created_at"],
        unique=False,
        postgresql_where=sa.text("(status IN ('ready', 'retry_wait'))"),
    )


def downgrade() -> None:
    op.drop_index("outbox_pending", table_name="outbox")
    op.drop_table("outbox")
    op.drop_index("inbox_pending", table_name="inbox")
    op.drop_table("inbox")
    op.drop_table("case_posts")
    op.drop_table("cases")
    op.drop_table("relay_config")
    op.drop_table("channel_sync")
