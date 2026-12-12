"""inbox context"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "28496560e29c"
down_revision: str | Sequence[str] | None = "46e27f3c1cfe"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "inbox",
        sa.Column("context_floor_ms", sa.BIGINT(), server_default=sa.text("0"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("inbox", "context_floor_ms")
