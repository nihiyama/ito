"""review perspectives"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "2207fa620bf2"
down_revision: str | Sequence[str] | None = "c2ffcf1020c7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE SEQUENCE perspective_versions_number_seq")
    op.drop_constraint("evaluations_contract_limit", "evaluations", type_="check")
    op.drop_constraint("evaluations_contract_version_check", "evaluations", type_="check")
    op.drop_constraint("worker_contexts_purpose_check", "worker_contexts", type_="check")
    op.drop_constraint("reply_run_target", "worker_runs", type_="check")
    op.drop_constraint("worker_runs_purpose_check", "worker_runs", type_="check")
    op.drop_index("worker_one_active", table_name="worker_runs")
    op.create_table(
        "perspective_deletions",
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("phase", sa.TEXT(), nullable=False),
        sa.Column(
            "plan", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
        sa.Column("reason", sa.TEXT(), server_default=sa.text("''"), nullable=False),
        sa.Column(
            "updated_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("case_id", name="perspective_deletions_pkey"),
    )
    op.create_table(
        "perspective_scopes",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("evaluation_id", sa.UUID(), nullable=False),
        sa.Column("reviewer_id", sa.TEXT(), nullable=False),
        sa.Column("corpus", sa.TEXT(), server_default=sa.text("'main'"), nullable=False),
        sa.Column("generation", sa.BIGINT(), server_default=sa.text("0"), nullable=False),
        sa.ForeignKeyConstraint(
            ["evaluation_id"],
            ["evaluations.id"],
            name="perspective_scopes_evaluation_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="perspective_scopes_pkey"),
        sa.UniqueConstraint(
            "evaluation_id",
            "reviewer_id",
            "corpus",
            name="perspective_scopes_evaluation_id_reviewer_id_corpus_key",
        ),
    )
    op.create_table(
        "perspective_nodes",
        sa.Column("scope_id", sa.UUID(), nullable=False),
        sa.Column("id", sa.TEXT(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("kind", sa.TEXT(), nullable=False),
        sa.Column("version", sa.INTEGER(), nullable=False),
        sa.Column(
            "metadata", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
        sa.Column("confirmation", sa.TEXT(), nullable=False),
        sa.Column(
            "valid_from",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("valid_to", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "recorded_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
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
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.id"], name="perspective_nodes_case_id_fkey", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["scope_id"], ["perspective_scopes.id"], name="perspective_nodes_scope_id_fkey"
        ),
        sa.PrimaryKeyConstraint("scope_id", "id", name="perspective_nodes_pkey"),
    )
    op.create_table(
        "perspective_source_invalidations",
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("reason", sa.TEXT(), nullable=False),
        sa.Column("redacted", sa.BOOLEAN(), nullable=False),
        sa.Column("changed_post", sa.TEXT(), nullable=True),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["cases.id"],
            name="perspective_source_invalidations_case_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("case_id", name="perspective_source_invalidations_pkey"),
    )
    op.create_table(
        "perspective_relations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("scope_id", sa.UUID(), nullable=False),
        sa.Column("source", sa.TEXT(), nullable=False),
        sa.Column("target", sa.TEXT(), nullable=False),
        sa.Column("kind", sa.TEXT(), nullable=False),
        sa.Column("reason", sa.TEXT(), server_default=sa.text("''"), nullable=False),
        sa.Column(
            "evidence", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False
        ),
        sa.Column("confirmation", sa.TEXT(), nullable=False),
        sa.Column(
            "valid_from",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("valid_to", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "recorded_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "confirmation IN ('candidate', 'confirmed', 'observed', 'invalid')",
            name="perspective_relations_confirmation_check",
        ),
        sa.CheckConstraint(
            (
                "kind IN ('supports', 'requires-condition', 'has-exception', 'supersedes', "
                "'applied-in', 'evaluated-by', 'proposes-change', 'depends-on')"
            ),
            name="perspective_relations_kind_check",
        ),
        sa.CheckConstraint("source <> target", name="perspective_relations_check"),
        sa.ForeignKeyConstraint(
            ["scope_id", "source"],
            ["perspective_nodes.scope_id", "perspective_nodes.id"],
            name="perspective_relations_scope_id_source_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["scope_id", "target"],
            ["perspective_nodes.scope_id", "perspective_nodes.id"],
            name="perspective_relations_scope_id_target_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["scope_id"], ["perspective_scopes.id"], name="perspective_relations_scope_id_fkey"
        ),
        sa.PrimaryKeyConstraint("id", name="perspective_relations_pkey"),
        sa.UniqueConstraint(
            "scope_id",
            "source",
            "target",
            "kind",
            name="perspective_relations_scope_id_source_target_kind_key",
        ),
    )
    op.create_table(
        "perspective_versions",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column(
            "number",
            sa.BIGINT(),
            server_default=sa.text("nextval('perspective_versions_number_seq'::regclass)"),
            nullable=False,
        ),
        sa.Column("version", sa.INTEGER(), nullable=False),
        sa.Column("scope_id", sa.UUID(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("evidence", postgresql.JSONB(), nullable=False),
        sa.Column("roots", postgresql.JSONB(), nullable=False),
        sa.Column("preview_id", sa.UUID(), nullable=True),
        sa.Column("preview_body", sa.TEXT(), server_default=sa.text("''"), nullable=False),
        sa.Column("status", sa.TEXT(), nullable=False),
        sa.Column("reviewer_id", sa.TEXT(), nullable=False),
        sa.Column("confirmation_post", sa.TEXT(), nullable=False),
        sa.Column(
            "valid_from",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("valid_to", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "recorded_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('active', 'superseded', 'retired', 'invalid')",
            name="perspective_versions_status_check",
        ),
        sa.CheckConstraint("version > 0", name="perspective_versions_version_check"),
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.id"], name="perspective_versions_case_id_fkey"
        ),
        sa.ForeignKeyConstraint(
            ["preview_id"],
            ["outbox.id"],
            name="perspective_versions_preview_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["scope_id"], ["perspective_scopes.id"], name="perspective_versions_scope_id_fkey"
        ),
        sa.PrimaryKeyConstraint("id", name="perspective_versions_pkey"),
        sa.UniqueConstraint("number", "version", name="perspective_versions_number_version_key"),
    )
    op.create_index(
        "perspective_current",
        "perspective_versions",
        ["number"],
        unique=True,
        postgresql_where=sa.text("(status = 'active')"),
    )
    op.create_table(
        "perspective_candidates",
        sa.Column("id", sa.BIGINT(), autoincrement=True, nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("scope_id", sa.UUID(), nullable=False),
        sa.Column("version", sa.INTEGER(), server_default=sa.text("1"), nullable=False),
        sa.Column("kind", sa.TEXT(), nullable=False),
        sa.Column("base_id", sa.UUID(), nullable=True),
        sa.Column("series_id", sa.UUID(), nullable=False),
        sa.Column("rounds", sa.INTEGER(), server_default=sa.text("0"), nullable=False),
        sa.Column("status", sa.TEXT(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("evidence", postgresql.JSONB(), nullable=False),
        sa.Column("roots", postgresql.JSONB(), nullable=False),
        sa.Column("preview_id", sa.UUID(), nullable=True),
        sa.Column("preview_body", sa.TEXT(), server_default=sa.text("''"), nullable=False),
        sa.Column(
            "trial", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
        sa.Column("trial_preview_id", sa.UUID(), nullable=True),
        sa.Column("trial_body", sa.TEXT(), server_default=sa.text("''"), nullable=False),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('new', 'revise', 'procedure')", name="perspective_candidates_kind_check"
        ),
        sa.CheckConstraint(
            (
                "status IN ('pending', 'needs_input', 'trial', 'reevaluated', 'adopted', "
                "'rejected', 'invalid')"
            ),
            name="perspective_candidates_status_check",
        ),
        sa.CheckConstraint(
            "rounds >= 0 AND rounds <= 3", name="perspective_candidates_rounds_check"
        ),
        sa.ForeignKeyConstraint(
            ["base_id"], ["perspective_versions.id"], name="perspective_candidates_base_id_fkey"
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["cases.id"],
            name="perspective_candidates_case_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["preview_id"],
            ["outbox.id"],
            name="perspective_candidates_preview_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["scope_id"], ["perspective_scopes.id"], name="perspective_candidates_scope_id_fkey"
        ),
        sa.ForeignKeyConstraint(
            ["trial_preview_id"],
            ["outbox.id"],
            name="perspective_candidates_trial_preview_id_fkey",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="perspective_candidates_pkey"),
    )
    op.create_table(
        "perspective_dependencies",
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("perspective_id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["cases.id"],
            name="perspective_dependencies_case_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["perspective_id"],
            ["perspective_versions.id"],
            name="perspective_dependencies_perspective_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["worker_runs.id"],
            name="perspective_dependencies_run_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "case_id", "perspective_id", "run_id", name="perspective_dependencies_pkey"
        ),
    )
    op.create_table(
        "perspective_invalidations",
        sa.Column("perspective_id", sa.UUID(), nullable=False),
        sa.Column("reason", sa.TEXT(), nullable=False),
        sa.Column("redacted", sa.BOOLEAN(), server_default=sa.text("false"), nullable=False),
        sa.Column("completed", sa.BOOLEAN(), server_default=sa.text("false"), nullable=False),
        sa.ForeignKeyConstraint(
            ["perspective_id"],
            ["perspective_versions.id"],
            name="perspective_invalidations_perspective_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("perspective_id", name="perspective_invalidations_pkey"),
    )
    op.create_table(
        "perspective_search",
        sa.Column("perspective_id", sa.UUID(), nullable=False),
        sa.Column("search_text", sa.TEXT(), nullable=False),
        sa.ForeignKeyConstraint(
            ["perspective_id"],
            ["perspective_versions.id"],
            name="perspective_search_perspective_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("perspective_id", name="perspective_search_pkey"),
    )
    op.create_table(
        "perspective_applications",
        sa.Column("id", sa.BIGINT(), autoincrement=True, nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("scope_id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=True),
        sa.Column("version", sa.INTEGER(), server_default=sa.text("1"), nullable=False),
        sa.Column("status", sa.TEXT(), server_default=sa.text("'active'"), nullable=False),
        sa.Column("bindings", postgresql.JSONB(), nullable=False),
        sa.Column("result", postgresql.JSONB(), nullable=False),
        sa.Column("evidence", postgresql.JSONB(), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("skill_version", sa.TEXT(), nullable=False),
        sa.Column("preview_id", sa.UUID(), nullable=True),
        sa.Column("preview_body", sa.TEXT(), server_default=sa.text("''"), nullable=False),
        sa.Column("trial_candidate_id", sa.BIGINT(), nullable=True),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('active', 'invalid')", name="perspective_applications_status_check"
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["cases.id"],
            name="perspective_applications_case_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["preview_id"],
            ["outbox.id"],
            name="perspective_applications_preview_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["worker_runs.id"],
            name="perspective_applications_run_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["scope_id"], ["perspective_scopes.id"], name="perspective_applications_scope_id_fkey"
        ),
        sa.ForeignKeyConstraint(
            ["trial_candidate_id"],
            ["perspective_candidates.id"],
            name="perspective_applications_trial_candidate_id_fkey",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="perspective_applications_pkey"),
    )
    op.create_table(
        "perspective_events",
        sa.Column("event_key", sa.TEXT(), nullable=False),
        sa.Column("case_id", sa.UUID(), nullable=False),
        sa.Column("approval_id", sa.UUID(), nullable=True),
        sa.Column("candidate_id", sa.BIGINT(), nullable=True),
        sa.Column("kind", sa.TEXT(), nullable=False),
        sa.Column("trigger_post", sa.TEXT(), nullable=False),
        sa.Column("instruction", sa.TEXT(), server_default=sa.text("''"), nullable=False),
        sa.Column("status", sa.TEXT(), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('extract', 'revise', 'improve', 'trial')",
            name="perspective_events_kind_check",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'queued', 'done', 'failed', 'stale')",
            name="perspective_events_status_check",
        ),
        sa.ForeignKeyConstraint(
            ["approval_id"],
            ["reply_approvals.id"],
            name="perspective_events_approval_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["candidate_id"],
            ["perspective_candidates.id"],
            name="perspective_events_candidate_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.id"], name="perspective_events_case_id_fkey", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["worker_runs.id"],
            name="perspective_events_run_id_fkey",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("event_key", name="perspective_events_pkey"),
    )
    op.create_table(
        "perspective_evaluations",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("application_id", sa.BIGINT(), nullable=False),
        sa.Column("version", sa.INTEGER(), nullable=False),
        sa.Column("reviewer_id", sa.TEXT(), nullable=False),
        sa.Column("post_id", sa.TEXT(), nullable=False),
        sa.Column("post_revision", sa.BIGINT(), nullable=False),
        sa.Column("outcome", sa.TEXT(), nullable=False),
        sa.Column("reason", sa.TEXT(), nullable=False),
        sa.Column(
            "scores", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False
        ),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "outcome IN ('有用', '不要', '条件違い')", name="perspective_evaluations_outcome_check"
        ),
        sa.ForeignKeyConstraint(
            ["application_id"],
            ["perspective_applications.id"],
            name="perspective_evaluations_application_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="perspective_evaluations_pkey"),
        sa.UniqueConstraint("post_id", name="perspective_evaluations_post_id_key"),
    )
    op.add_column("cases", sa.Column("perspective_scope_id", sa.UUID(), nullable=True))
    op.add_column(
        "cases",
        sa.Column("perspective_calls", sa.INTEGER(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "cases",
        sa.Column(
            "perspective_cost_nano", sa.BIGINT(), server_default=sa.text("0"), nullable=False
        ),
    )
    op.add_column(
        "cases",
        sa.Column(
            "perspective_evidence_generation",
            sa.BIGINT(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.create_foreign_key(
        "cases_perspective_scope_id_fkey",
        "cases",
        "perspective_scopes",
        ["perspective_scope_id"],
        ["id"],
    )
    op.add_column("outbox", sa.Column("perspective_candidate_id", sa.BIGINT(), nullable=True))
    op.add_column("outbox", sa.Column("perspective_version_id", sa.UUID(), nullable=True))
    op.add_column("outbox", sa.Column("perspective_application_id", sa.BIGINT(), nullable=True))
    op.create_foreign_key(
        "outbox_perspective_version_id_fkey",
        "outbox",
        "perspective_versions",
        ["perspective_version_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "outbox_perspective_application_id_fkey",
        "outbox",
        "perspective_applications",
        ["perspective_application_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "outbox_perspective_candidate_id_fkey",
        "outbox",
        "perspective_candidates",
        ["perspective_candidate_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "perspective_one_active",
        "worker_runs",
        ["case_id"],
        unique=True,
        postgresql_where=sa.text(
            "((status IN ('queued', 'running')) AND (purpose = 'perspective_extract'))"
        ),
    )
    op.create_check_constraint("cases_perspective_calls_check", "cases", "perspective_calls >= 0")
    op.create_check_constraint(
        "cases_perspective_cost_nano_check", "cases", "perspective_cost_nano >= 0"
    )
    op.create_check_constraint(
        "evaluations_check",
        "evaluations",
        (
            "limit_nano > 0 AND (contract_version = 'legacy-v1' AND limit_nano <= "
            "'5000000000' OR (contract_version IN ('source-review-v1', "
            "'review-perspectives-v1')) AND limit_nano <= '10000000000')"
        ),
    )
    op.create_check_constraint(
        "evaluations_contract_version_check",
        "evaluations",
        ("contract_version IN ('legacy-v1', 'source-review-v1', 'review-perspectives-v1')"),
    )
    op.create_check_constraint(
        "worker_contexts_purpose_check",
        "worker_contexts",
        "purpose IN ('general', 'reply_edit', 'source_prepare', 'perspective_extract')",
    )
    op.create_check_constraint(
        "reply_run_target",
        "worker_runs",
        (
            "purpose = 'reply_edit' AND reply_draft_id IS NOT NULL AND reply_version > 0 "
            "AND schema_version = 'reply_proposal/v1' OR purpose = 'general' AND "
            "reply_draft_id IS NULL AND reply_version IS NULL AND schema_version = "
            "'case_proposal/v1' OR purpose = 'source_prepare' AND reply_draft_id IS NULL "
            "AND reply_version IS NULL AND schema_version = 'source_proposal/v1' OR "
            "purpose = 'perspective_extract' AND reply_draft_id IS NULL AND "
            "reply_version IS NULL AND schema_version = 'perspective_proposal/v1'"
        ),
    )
    op.create_check_constraint(
        "worker_runs_purpose_check",
        "worker_runs",
        "purpose IN ('general', 'reply_edit', 'source_prepare', 'perspective_extract')",
    )
    op.execute(
        "ALTER SEQUENCE perspective_versions_number_seq OWNED BY perspective_versions.number"
    )
    op.create_index(
        "worker_one_active",
        "worker_runs",
        ["case_id"],
        unique=True,
        postgresql_where=sa.text(
            "((status IN ('queued', 'running')) AND (purpose <> 'perspective_extract'))"
        ),
    )


def downgrade() -> None:
    op.drop_constraint("cases_perspective_calls_check", "cases", type_="check")
    op.drop_constraint("cases_perspective_cost_nano_check", "cases", type_="check")
    op.drop_constraint("evaluations_check", "evaluations", type_="check")
    op.drop_constraint("evaluations_contract_version_check", "evaluations", type_="check")
    op.drop_constraint("worker_contexts_purpose_check", "worker_contexts", type_="check")
    op.drop_constraint("reply_run_target", "worker_runs", type_="check")
    op.drop_constraint("worker_runs_purpose_check", "worker_runs", type_="check")
    op.drop_index("worker_one_active", table_name="worker_runs")
    op.drop_index("perspective_one_active", table_name="worker_runs")
    op.drop_constraint("outbox_perspective_candidate_id_fkey", "outbox", type_="foreignkey")
    op.drop_constraint("outbox_perspective_application_id_fkey", "outbox", type_="foreignkey")
    op.drop_constraint("outbox_perspective_version_id_fkey", "outbox", type_="foreignkey")
    op.drop_column("outbox", "perspective_application_id")
    op.drop_column("outbox", "perspective_version_id")
    op.drop_column("outbox", "perspective_candidate_id")
    op.drop_constraint("cases_perspective_scope_id_fkey", "cases", type_="foreignkey")
    op.drop_column("cases", "perspective_evidence_generation")
    op.drop_column("cases", "perspective_cost_nano")
    op.drop_column("cases", "perspective_calls")
    op.drop_column("cases", "perspective_scope_id")
    op.drop_table("perspective_evaluations")
    op.drop_table("perspective_events")
    op.drop_table("perspective_applications")
    op.drop_table("perspective_search")
    op.drop_table("perspective_invalidations")
    op.drop_table("perspective_dependencies")
    op.drop_table("perspective_candidates")
    op.drop_index("perspective_current", table_name="perspective_versions")
    op.drop_table("perspective_versions")
    op.drop_table("perspective_relations")
    op.drop_table("perspective_source_invalidations")
    op.drop_table("perspective_nodes")
    op.drop_table("perspective_scopes")
    op.drop_table("perspective_deletions")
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
    op.create_index(
        "worker_one_active",
        "worker_runs",
        ["case_id"],
        unique=True,
        postgresql_where=sa.text("(status IN ('queued', 'running'))"),
    )
