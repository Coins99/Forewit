"""Keep the latest deadline confirmation per action and source thread."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261231_0046"
down_revision: str | None = "20261231_0045"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "action_sources", sa.Column("deadline_confirmed_at_utc", sa.DateTime(timezone=True))
    )


def downgrade() -> None:
    op.drop_column("action_sources", "deadline_confirmed_at_utc")
