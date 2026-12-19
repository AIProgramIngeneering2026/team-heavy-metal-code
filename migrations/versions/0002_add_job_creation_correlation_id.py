"""Store the originating HTTP request ID with each new Job.

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("creation_correlation_id", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("jobs", "creation_correlation_id")
