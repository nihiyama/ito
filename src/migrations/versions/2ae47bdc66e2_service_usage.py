"""service usage"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "2ae47bdc66e2"
down_revision: str | Sequence[str] | None = "2e221737ffcb"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "evaluations",
        "limit_nano",
        existing_type=sa.BIGINT(),
        nullable=True,
        existing_server_default=sa.text("'5000000000'::bigint"),
    )


def downgrade() -> None:
    op.alter_column(
        "evaluations",
        "limit_nano",
        existing_type=sa.BIGINT(),
        nullable=False,
        existing_server_default=sa.text("'5000000000'::bigint"),
    )
