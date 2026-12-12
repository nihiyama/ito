"""fixed channels"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "2e221737ffcb"
down_revision: str | Sequence[str] | None = "d9cf357c8173"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("evaluations_profile_check", "evaluations", type_="check")
    op.add_column("relay_config", sa.Column("review_channel", sa.TEXT(), nullable=True))
    op.add_column("relay_config", sa.Column("bot_id", sa.TEXT(), nullable=True))
    op.add_column("relay_config", sa.Column("reviewer_id", sa.TEXT(), nullable=True))
    op.create_check_constraint(
        "evaluations_profile_check", "evaluations", "profile IN ('mock', 'openai', 'litellm')"
    )
    op.create_check_constraint(
        "relay_config_check", "relay_config", "review_channel <> reviewer_channel"
    )


def downgrade() -> None:
    op.drop_constraint("evaluations_profile_check", "evaluations", type_="check")
    op.drop_constraint("relay_config_check", "relay_config", type_="check")
    op.drop_column("relay_config", "reviewer_id")
    op.drop_column("relay_config", "bot_id")
    op.drop_column("relay_config", "review_channel")
    op.create_check_constraint(
        "evaluations_profile_check", "evaluations", "profile IN ('mock', 'openai')"
    )
