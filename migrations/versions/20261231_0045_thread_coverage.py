"""Track scoped thread observation generations and incomplete provider reads."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261231_0045"
down_revision: str | None = "20261231_0044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "thread_coverage",
        sa.Column(
            "account_id",
            sa.Integer(),
            sa.ForeignKey("accounts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("thread_id", sa.String(512), primary_key=True),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("thread_coverage")
