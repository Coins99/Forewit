"""Distinguish a confirmed thread check from ordinary message observations."""

import sqlalchemy as sa
from alembic import op

revision = "20270102_0050"
down_revision = "20270101_0049"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing flags can come from inbox sync. Only a subsequent thread read can certify them.
    op.add_column(
        "thread_coverage",
        sa.Column("checked", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    # These receipts used the old object matching and incomplete MIME checks.
    op.execute("DELETE FROM reply_evidence")


def downgrade() -> None:
    op.drop_column("thread_coverage", "checked")
