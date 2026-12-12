"""finding evidence"""

from collections.abc import Sequence

from alembic import op

revision: str = "d9cf357c8173"
down_revision: str | Sequence[str] | None = "2207fa620bf2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("perspective_relations_kind_check", "perspective_relations", type_="check")

    op.create_check_constraint(
        "perspective_relations_kind_check",
        "perspective_relations",
        (
            "kind IN ('supports', 'counters', 'requires-condition', 'has-exception', "
            "'supersedes', 'applied-in', 'evaluated-by', 'proposes-change', "
            "'depends-on')"
        ),
    )


def downgrade() -> None:
    op.drop_constraint("perspective_relations_kind_check", "perspective_relations", type_="check")

    op.create_check_constraint(
        "perspective_relations_kind_check",
        "perspective_relations",
        (
            "kind IN ('supports', 'requires-condition', 'has-exception', 'supersedes', "
            "'applied-in', 'evaluated-by', 'proposes-change', 'depends-on')"
        ),
    )
