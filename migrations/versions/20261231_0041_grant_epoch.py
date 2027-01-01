"""Version brief consent independently of the clock (ADR 0017)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261231_0041"
down_revision: str | None = "20261114_0040"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "ai_consents", sa.Column("grant_epoch", sa.Integer(), nullable=False, server_default="1")
    )


def downgrade() -> None:
    op.drop_column("ai_consents", "grant_epoch")
