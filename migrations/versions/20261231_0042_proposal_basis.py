"""Persist original proposal basis, per-save recovery and output generations."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261231_0042"
down_revision: str | None = "20261231_0041"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "messages",
        sa.Column("follow_up_reviewed", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "analyses", sa.Column("output_version", sa.Integer, nullable=False, server_default="1")
    )
    op.add_column("digests", sa.Column("generation", sa.String(36)))
    op.add_column("digests", sa.Column("derivation_state", sa.String(16)))
    op.add_column("digests", sa.Column("derivation_json", sa.JSON(none_as_null=True)))
    op.add_column("action_proposals", sa.Column("basis_revision", sa.Integer))
    op.add_column("action_proposals", sa.Column("basis_policy", sa.String(32)))
    op.add_column("action_proposals", sa.Column("output_version", sa.Integer))
    op.add_column("action_proposals", sa.Column("basis_analysis_id", sa.Integer))
    op.add_column("action_proposals", sa.Column("superseded_by", sa.String(512)))
    op.add_column("action_proposals", sa.Column("blocked_by", sa.JSON(none_as_null=True)))
    op.add_column(
        "action_proposals",
        sa.Column("source_removed", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "action_proposals", sa.Column("row_version", sa.Integer, nullable=False, server_default="1")
    )


def downgrade() -> None:
    op.drop_column("action_proposals", "row_version")
    op.drop_column("action_proposals", "source_removed")
    op.drop_column("action_proposals", "blocked_by")
    op.drop_column("action_proposals", "superseded_by")
    op.drop_column("action_proposals", "basis_analysis_id")
    op.drop_column("action_proposals", "output_version")
    op.drop_column("action_proposals", "basis_policy")
    op.drop_column("action_proposals", "basis_revision")
    op.drop_column("digests", "derivation_json")
    op.drop_column("digests", "derivation_state")
    op.drop_column("digests", "generation")
    op.drop_column("analyses", "output_version")
    op.drop_column("messages", "follow_up_reviewed")
