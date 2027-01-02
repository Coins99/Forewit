"""Keep local, disposable two-source verification receipts, never message bodies."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20270101_0049"
down_revision: str | None = "20270101_0048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "reply_evidence",
        sa.Column(
            "action_id",
            sa.Integer(),
            sa.ForeignKey("actions.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "question_id",
            sa.Integer(),
            sa.ForeignKey("messages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "reply_id",
            sa.Integer(),
            sa.ForeignKey("messages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("question_version", sa.String(64), nullable=False),
        sa.Column("reply_version", sa.String(64), nullable=False),
        sa.Column("basis", sa.String(64), nullable=False),
    )
    op.create_index("ix_reply_evidence_question_id", "reply_evidence", ["question_id"])
    op.create_index("ix_reply_evidence_reply_id", "reply_evidence", ["reply_id"])


def downgrade() -> None:
    op.drop_table("reply_evidence")
