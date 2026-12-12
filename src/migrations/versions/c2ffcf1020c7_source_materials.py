"""source materials"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c2ffcf1020c7"
down_revision: str | Sequence[str] | None = "cdcc80785083"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("evaluations_limit_nano_check", "evaluations", type_="check")
    op.drop_constraint("worker_contexts_purpose_check", "worker_contexts", type_="check")
    op.drop_constraint("reply_run_target", "worker_runs", type_="check")
    op.drop_constraint("worker_runs_purpose_check", "worker_runs", type_="check")
    op.create_table(
        "source_deletions",
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("phase", sa.TEXT(), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("reason", sa.TEXT(), server_default=sa.text("''"), nullable=False),
        sa.Column(
            "updated_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("case_id", name="source_deletions_pkey"),
    )
    op.create_table(
        "source_cleanup",
        sa.Column("storage_key", sa.TEXT(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.id"], name="source_cleanup_case_id_fkey", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("storage_key", name="source_cleanup_pkey"),
    )
    op.create_table(
        "source_materials",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("number", sa.INTEGER(), nullable=False),
        sa.Column("kind", sa.TEXT(), nullable=False),
        sa.Column("name", sa.TEXT(), nullable=False),
        sa.Column("origin_post", sa.TEXT(), nullable=False),
        sa.Column("file_id", sa.TEXT(), nullable=True),
        sa.Column("repo_alias", sa.TEXT(), nullable=True),
        sa.Column("current_version", sa.INTEGER(), server_default=sa.text("0"), nullable=False),
        sa.Column("status", sa.TEXT(), server_default=sa.text("'active'"), nullable=False),
        sa.CheckConstraint(
            "kind IN ('markdown', 'pdf', 'git')", name="source_materials_kind_check"
        ),
        sa.CheckConstraint(
            "status IN ('active', 'excluded', 'unavailable')", name="source_materials_status_check"
        ),
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.id"], name="source_materials_case_id_fkey", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name="source_materials_pkey"),
        sa.UniqueConstraint("case_id", "number", name="source_materials_case_id_number_key"),
    )
    op.create_table(
        "source_versions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("material_id", sa.UUID(), nullable=False),
        sa.Column("version", sa.INTEGER(), nullable=False),
        sa.Column("content_hash", sa.TEXT(), nullable=False),
        sa.Column("storage_key", sa.TEXT(), nullable=False),
        sa.Column("metadata", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["material_id"],
            ["source_materials.id"],
            name="source_versions_material_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="source_versions_pkey"),
        sa.UniqueConstraint(
            "material_id", "version", name="source_versions_material_id_version_key"
        ),
    )
    op.create_table(
        "source_preparations",
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("generation", sa.BIGINT(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("result", postgresql.JSONB(), nullable=False),
        sa.Column("citations", postgresql.JSONB(), nullable=False),
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.id"], name="source_preparations_case_id_fkey", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["worker_runs.id"],
            name="source_preparations_run_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("case_id", name="source_preparations_pkey"),
    )
    op.create_table(
        "source_reads",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("material_id", sa.UUID(), nullable=False),
        sa.Column("version", sa.INTEGER(), nullable=False),
        sa.Column("citation", sa.TEXT(), nullable=False),
        sa.Column("location", postgresql.JSONB(), nullable=False),
        sa.Column("excerpt", sa.TEXT(), nullable=False),
        sa.Column("visual", sa.BOOLEAN(), server_default=sa.text("false"), nullable=False),
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.id"], name="source_reads_case_id_fkey", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["material_id"],
            ["source_materials.id"],
            name="source_reads_material_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["worker_runs.id"], name="source_reads_run_id_fkey", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name="source_reads_pkey"),
        sa.UniqueConstraint("run_id", "citation", name="source_reads_run_id_citation_key"),
    )
    op.add_column(
        "cases",
        sa.Column(
            "source_contract_version", sa.TEXT(), server_default=sa.text("''"), nullable=False
        ),
    )
    op.add_column(
        "cases",
        sa.Column("source_generation", sa.BIGINT(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "cases",
        sa.Column("source_calls", sa.INTEGER(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "cases",
        sa.Column("source_cost_nano", sa.BIGINT(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "cases",
        sa.Column("source_next_id", sa.INTEGER(), server_default=sa.text("1"), nullable=False),
    )
    op.add_column(
        "cases",
        sa.Column("source_deleting", sa.BOOLEAN(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column(
        "cases",
        sa.Column("source_storage_id", sa.TEXT(), server_default=sa.text("''"), nullable=False),
    )
    op.add_column(
        "evaluations",
        sa.Column(
            "contract_version", sa.TEXT(), server_default=sa.text("'legacy-v1'"), nullable=False
        ),
    )
    op.add_column(
        "model_calls",
        sa.Column("visual_input", sa.BOOLEAN(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column(
        "model_calls",
        sa.Column(
            "input_payload",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "worker_runs",
        sa.Column("source_generation", sa.BIGINT(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "worker_runs", sa.Column("deadline_at", postgresql.TIMESTAMP(timezone=True), nullable=True)
    )
    op.add_column(
        "worker_runs",
        sa.Column(
            "source_request",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.create_check_constraint("cases_source_calls_check", "cases", "source_calls >= 0")
    op.create_check_constraint(
        "cases_source_contract_version_check",
        "cases",
        "source_contract_version IN ('', 'source-review-v1')",
    )
    op.create_check_constraint("cases_source_cost_nano_check", "cases", "source_cost_nano >= 0")
    op.create_check_constraint(
        "evaluations_contract_limit",
        "evaluations",
        (
            "limit_nano > 0 AND (contract_version = 'legacy-v1' AND limit_nano <= "
            "'5000000000' OR contract_version = 'source-review-v1' AND limit_nano <= "
            "'10000000000')"
        ),
    )
    op.create_check_constraint(
        "evaluations_contract_version_check",
        "evaluations",
        "contract_version IN ('legacy-v1', 'source-review-v1')",
    )
    op.create_check_constraint(
        "worker_contexts_purpose_check",
        "worker_contexts",
        "purpose IN ('general', 'reply_edit', 'source_prepare')",
    )
    op.create_check_constraint(
        "reply_run_target",
        "worker_runs",
        (
            "purpose = 'reply_edit' AND reply_draft_id IS NOT NULL AND reply_version > 0 "
            "AND schema_version = 'reply_proposal/v1' OR purpose = 'general' AND "
            "reply_draft_id IS NULL AND reply_version IS NULL AND schema_version = "
            "'case_proposal/v1' OR purpose = 'source_prepare' AND reply_draft_id IS NULL "
            "AND reply_version IS NULL AND schema_version = 'source_proposal/v1'"
        ),
    )
    op.create_check_constraint(
        "worker_runs_purpose_check",
        "worker_runs",
        "purpose IN ('general', 'reply_edit', 'source_prepare')",
    )


def downgrade() -> None:
    op.drop_constraint("cases_source_calls_check", "cases", type_="check")
    op.drop_constraint("cases_source_contract_version_check", "cases", type_="check")
    op.drop_constraint("cases_source_cost_nano_check", "cases", type_="check")
    op.drop_constraint("evaluations_contract_limit", "evaluations", type_="check")
    op.drop_constraint("evaluations_contract_version_check", "evaluations", type_="check")
    op.drop_constraint("worker_contexts_purpose_check", "worker_contexts", type_="check")
    op.drop_constraint("reply_run_target", "worker_runs", type_="check")
    op.drop_constraint("worker_runs_purpose_check", "worker_runs", type_="check")
    op.drop_column("worker_runs", "source_request")
    op.drop_column("worker_runs", "deadline_at")
    op.drop_column("worker_runs", "source_generation")
    op.drop_column("model_calls", "input_payload")
    op.drop_column("model_calls", "visual_input")
    op.drop_column("evaluations", "contract_version")
    op.drop_column("cases", "source_storage_id")
    op.drop_column("cases", "source_deleting")
    op.drop_column("cases", "source_next_id")
    op.drop_column("cases", "source_cost_nano")
    op.drop_column("cases", "source_calls")
    op.drop_column("cases", "source_generation")
    op.drop_column("cases", "source_contract_version")
    op.drop_table("source_reads")
    op.drop_table("source_preparations")
    op.drop_table("source_versions")
    op.drop_table("source_materials")
    op.drop_table("source_cleanup")
    op.drop_table("source_deletions")
    op.create_check_constraint(
        "evaluations_limit_nano_check",
        "evaluations",
        "limit_nano >= 1 AND limit_nano <= '5000000000'",
    )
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
