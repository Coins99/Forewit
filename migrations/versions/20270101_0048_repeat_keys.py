"""Retain alternate references to a single proposal across owner decisions."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20270101_0048"
down_revision: str | None = "20270101_0047"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("action_proposals", sa.Column("repeat_keys", sa.JSON(none_as_null=True)))


def downgrade() -> None:
    op.drop_column("action_proposals", "repeat_keys")
