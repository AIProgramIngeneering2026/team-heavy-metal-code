"""Store proposals and operator decisions for completed Jobs.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "advice_proposals",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("job_id", sa.String, sa.ForeignKey("jobs.id"), nullable=False, unique=True),
        sa.Column("advice", sa.JSON(none_as_null=True), nullable=False),
    )
    op.create_table(
        "advice_decisions",
        sa.Column("proposal_id", sa.String, sa.ForeignKey("advice_proposals.id"), primary_key=True),
        sa.Column("choice", sa.String, nullable=False),
        sa.Column("comment", sa.Text, nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("choice IN ('accept', 'reject')", name="ck_advice_decisions_choice"),
        sa.CheckConstraint("comment ~ '[^[:space:]]'", name="ck_advice_decisions_comment"),
    )


def downgrade() -> None:
    op.drop_table("advice_decisions")
    op.drop_table("advice_proposals")
