"""Persist ordered events with parent-local evidence references."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261231_0044"
down_revision: str | None = "20261231_0043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("analyses", sa.Column("events_json", sa.JSON(none_as_null=True)))


def downgrade() -> None:
    op.drop_column("analyses", "events_json")
