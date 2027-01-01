"""Track the selected analysis and proposal generation for each reply."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20270101_0047"
down_revision: str | None = "20261231_0046"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Older jobs have no trustworthy message-level generation and require review.
    op.add_column("messages", sa.Column("proposal_generation", sa.String(36)))
    op.add_column("messages", sa.Column("latest_analysis_id", sa.Integer()))
    op.add_column(
        "messages",
        sa.Column("selection_revision", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "messages",
        sa.Column("follow_up_ambiguous", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("thread_coverage", sa.Column("retracted_at_utc", sa.DateTime(timezone=True)))
    op.add_column("action_proposals", sa.Column("object_text", sa.String(160)))
    op.add_column(
        "action_proposals",
        sa.Column("match_pending", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("action_proposals", "match_pending")
    op.drop_column("action_proposals", "object_text")
    op.drop_column("thread_coverage", "retracted_at_utc")
    op.drop_column("messages", "follow_up_ambiguous")
    op.drop_column("messages", "selection_revision")
    op.drop_column("messages", "latest_analysis_id")
    op.drop_column("messages", "proposal_generation")
