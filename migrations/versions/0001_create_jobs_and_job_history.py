"""create jobs and job history

Revision ID: 0001
Revises:
"""
from alembic import op
import sqlalchemy as sa


revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('jobs',
        sa.Column('id', sa.String(), nullable=False),
        sa.Column('operation', sa.String(), nullable=False),
        sa.Column('params', sa.JSON(none_as_null=True), nullable=False),
        sa.Column('idempotency_key', sa.String(), nullable=True),
        sa.Column('state', sa.String(), nullable=False),
        sa.Column('commit_sha', sa.String(), nullable=True),
        sa.Column('report', sa.JSON(none_as_null=True), nullable=True),
        sa.Column('error', sa.JSON(none_as_null=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(state = 'done' AND report IS NOT NULL AND json_typeof(report) <> 'null') OR (state <> 'done' AND report IS NULL)",
            name='ck_jobs_report'),
        sa.CheckConstraint(
            "(state = 'failed' AND error IS NOT NULL AND json_typeof(error) <> 'null') OR (state <> 'failed' AND error IS NULL)",
            name='ck_jobs_error'),
        sa.CheckConstraint("(state NOT IN ('running', 'done') OR (commit_sha IS NOT NULL AND length(trim(commit_sha)) > 0)) AND (state <> 'created' OR commit_sha IS NULL)", name='ck_jobs_sha'),
        sa.CheckConstraint("state IN ('created', 'running', 'done', 'failed')", name='ck_jobs_state'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('idempotency_key', name='uq_jobs_idempotency_key')
    )
    op.create_index('ix_jobs_state_created_at', 'jobs', ['state', 'created_at', 'id'], unique=False)
    op.create_table('job_history',
        sa.Column('job_id', sa.String(), nullable=False),
        sa.Column('sequence', sa.Integer(), nullable=False),
        sa.Column('from_state', sa.String(), nullable=True),
        sa.Column('to_state', sa.String(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("(sequence = 0 AND from_state IS NULL AND to_state = 'created') OR (sequence > 0 AND from_state IS NOT NULL)", name='ck_job_history_initial'),
        sa.CheckConstraint("from_state IN ('created', 'running', 'done', 'failed')", name='ck_job_history_from_state'),
        sa.CheckConstraint("to_state IN ('created', 'running', 'done', 'failed')", name='ck_job_history_to_state'),
        sa.CheckConstraint('sequence >= 0', name='ck_job_history_sequence'),
        sa.ForeignKeyConstraint(['job_id'], ['jobs.id'], name='fk_job_history_job_id'),
        sa.PrimaryKeyConstraint('job_id', 'sequence')
    )


def downgrade() -> None:
    op.drop_table('job_history')
    op.drop_index('ix_jobs_state_created_at', table_name='jobs')
    op.drop_table('jobs')
