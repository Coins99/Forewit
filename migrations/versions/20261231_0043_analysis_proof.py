"""Allow exact results to carry a scoped verification proof."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261231_0043"
down_revision: str | None = "20261231_0042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("analyses", sa.Column("verification", sa.String(64)))


def downgrade() -> None:
    op.drop_column("analyses", "verification")
