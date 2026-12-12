"""model worker"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "1dd67d3fc36c"
down_revision: str | Sequence[str] | None = "28496560e29c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("cases_state_check", "cases", type_="check")
    op.create_table(
        "evaluations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("profile", sa.TEXT(), nullable=False),
        sa.Column("spent_nano", sa.BIGINT(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "limit_nano", sa.BIGINT(), server_default=sa.text("'5000000000'"), nullable=False
        ),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "limit_nano >= 1 AND limit_nano <= '5000000000'", name="evaluations_limit_nano_check"
        ),
        sa.CheckConstraint("profile IN ('mock', 'openai')", name="evaluations_profile_check"),
        sa.CheckConstraint("spent_nano >= 0", name="evaluations_spent_nano_check"),
        sa.PrimaryKeyConstraint("id", name="evaluations_pkey"),
    )
    op.create_table(
        "worker_contexts",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("input_refs", postgresql.JSONB(), nullable=False),
        sa.Column("input_hash", sa.TEXT(), nullable=False),
        sa.Column("skill_version", sa.TEXT(), nullable=False),
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.id"], name="worker_contexts_case_id_fkey", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name="worker_contexts_pkey"),
        sa.UniqueConstraint("case_id", name="worker_contexts_case_id_key"),
    )
    op.create_table(
        "worker_runs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("context_id", sa.UUID(), nullable=False),
        sa.Column("event_key", sa.TEXT(), nullable=False),
        sa.Column("trigger_post_id", sa.TEXT(), nullable=False),
        sa.Column("generation", sa.BIGINT(), nullable=False),
        sa.Column("epoch", sa.BIGINT(), nullable=False),
        sa.Column("input_hash", sa.TEXT(), nullable=False),
        sa.Column("input_refs", postgresql.JSONB(), nullable=False),
        sa.Column("skill_version", sa.TEXT(), nullable=False),
        sa.Column("profile", sa.TEXT(), nullable=False),
        sa.Column("model", sa.TEXT(), nullable=False),
        sa.Column("status", sa.TEXT(), server_default=sa.text("'queued'"), nullable=False),
        sa.Column("lease_until", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("proposal", postgresql.JSONB(), nullable=True),
        sa.Column("reason", sa.TEXT(), server_default=sa.text("''"), nullable=False),
        sa.Column("calls", sa.INTEGER(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'accepted', 'failed', 'stale')",
            name="worker_runs_status_check",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.id"], name="worker_runs_case_id_fkey", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["context_id"],
            ["worker_contexts.id"],
            name="worker_runs_context_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="worker_runs_pkey"),
        sa.UniqueConstraint("event_key", name="worker_runs_event_key_key"),
    )
    op.create_index(
        "worker_one_active",
        "worker_runs",
        ["case_id"],
        unique=True,
        postgresql_where=sa.text("(status IN ('queued', 'running'))"),
    )
    op.create_table(
        "model_calls",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("sequence", sa.INTEGER(), nullable=False),
        sa.Column("status", sa.TEXT(), nullable=False),
        sa.Column("reserved_nano", sa.BIGINT(), nullable=False),
        sa.Column("charged_nano", sa.BIGINT(), nullable=False),
        sa.Column("input_bound", sa.BIGINT(), nullable=False),
        sa.Column("input_tokens", sa.BIGINT(), nullable=True),
        sa.Column("output_tokens", sa.BIGINT(), nullable=True),
        sa.Column("price_version", sa.TEXT(), nullable=False),
        sa.CheckConstraint(
            "status IN ('sending', 'completed', 'unknown')", name="model_calls_status_check"
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["worker_runs.id"], name="model_calls_run_id_fkey", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name="model_calls_pkey"),
        sa.UniqueConstraint("run_id", "sequence", name="model_calls_run_id_sequence_key"),
    )
    op.add_column(
        "cases",
        sa.Column("response_mode", sa.TEXT(), server_default=sa.text("'relay'"), nullable=False),
    )
    op.add_column(
        "cases",
        sa.Column("model_profile", sa.TEXT(), server_default=sa.text("'disabled'"), nullable=False),
    )
    op.add_column(
        "cases", sa.Column("model_name", sa.TEXT(), server_default=sa.text("''"), nullable=False)
    )
    op.add_column("cases", sa.Column("evaluation_id", sa.UUID(), nullable=True))
    op.add_column("cases", sa.Column("context_id", sa.UUID(), nullable=True))
    op.add_column(
        "cases",
        sa.Column(
            "automation_generation", sa.BIGINT(), server_default=sa.text("0"), nullable=False
        ),
    )
    op.add_column(
        "cases",
        sa.Column("review_pending", sa.BOOLEAN(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column(
        "cases",
        sa.Column("clarification_count", sa.INTEGER(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "cases", sa.Column("model_calls", sa.INTEGER(), server_default=sa.text("0"), nullable=False)
    )
    op.add_column(
        "cases",
        sa.Column("model_cost_nano", sa.BIGINT(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "cases",
        sa.Column("model_blocked", sa.BOOLEAN(), server_default=sa.text("false"), nullable=False),
    )
    op.create_foreign_key(
        "cases_evaluation_id_fkey", "cases", "evaluations", ["evaluation_id"], ["id"]
    )
    op.add_column("outbox", sa.Column("worker_run_id", sa.UUID(), nullable=True))
    op.add_column("outbox", sa.Column("automation_generation", sa.BIGINT(), nullable=True))
    op.add_column("outbox", sa.Column("depends_on", sa.UUID(), nullable=True))
    op.create_index(
        "worker_delivery_once",
        "outbox",
        ["worker_run_id", "kind"],
        unique=True,
        postgresql_where=sa.text("(worker_run_id IS NOT NULL)"),
    )
    op.create_foreign_key(
        "outbox_worker_run_id_fkey",
        "outbox",
        "worker_runs",
        ["worker_run_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "outbox_depends_on_fkey", "outbox", "outbox", ["depends_on"], ["id"], ondelete="CASCADE"
    )
    op.create_check_constraint(
        "cases_response_mode_check", "cases", "response_mode IN ('relay', 'model')"
    )
    op.create_check_constraint(
        "cases_state_check",
        "cases",
        (
            "state IN ('review_pending', 'reply_pending', 'answered', "
            "'delivery_blocked', 'archived', 'bot_pending', 'awaiting_user')"
        ),
    )


def downgrade() -> None:
    op.drop_constraint("cases_response_mode_check", "cases", type_="check")
    op.drop_constraint("cases_state_check", "cases", type_="check")
    op.drop_constraint("outbox_depends_on_fkey", "outbox", type_="foreignkey")
    op.drop_constraint("outbox_worker_run_id_fkey", "outbox", type_="foreignkey")
    op.drop_index("worker_delivery_once", table_name="outbox")
    op.drop_column("outbox", "depends_on")
    op.drop_column("outbox", "automation_generation")
    op.drop_column("outbox", "worker_run_id")
    op.drop_constraint("cases_evaluation_id_fkey", "cases", type_="foreignkey")
    op.drop_column("cases", "model_blocked")
    op.drop_column("cases", "model_cost_nano")
    op.drop_column("cases", "model_calls")
    op.drop_column("cases", "clarification_count")
    op.drop_column("cases", "review_pending")
    op.drop_column("cases", "automation_generation")
    op.drop_column("cases", "context_id")
    op.drop_column("cases", "evaluation_id")
    op.drop_column("cases", "model_name")
    op.drop_column("cases", "model_profile")
    op.drop_column("cases", "response_mode")
    op.drop_table("model_calls")
    op.drop_index("worker_one_active", table_name="worker_runs")
    op.drop_table("worker_runs")
    op.drop_table("worker_contexts")
    op.drop_table("evaluations")
    op.create_check_constraint(
        "cases_state_check",
        "cases",
        (
            "state IN ('review_pending', 'reply_pending', 'answered', "
            "'delivery_blocked', 'archived')"
        ),
    )
