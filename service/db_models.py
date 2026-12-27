"""SQLAlchemy schema for the PostgreSQL storage adapter."""

import sqlalchemy as sa

metadata = sa.MetaData()

jobs = sa.Table(
    "jobs",
    metadata,
    sa.Column("id", sa.String, primary_key=True),
    sa.Column("operation", sa.String, nullable=False),
    sa.Column("params", sa.JSON(none_as_null=True), nullable=False),
    sa.Column("idempotency_key", sa.String, nullable=True),
    sa.Column("creation_correlation_id", sa.String(32), nullable=True),
    sa.Column("state", sa.String, nullable=False),
    sa.Column("commit_sha", sa.String, nullable=True),
    sa.Column("report", sa.JSON(none_as_null=True), nullable=True),
    sa.Column("error", sa.JSON(none_as_null=True), nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.UniqueConstraint("idempotency_key", name="uq_jobs_idempotency_key"),
    sa.CheckConstraint("state IN ('created', 'running', 'done', 'failed')", name="ck_jobs_state"),
    sa.CheckConstraint(
        "(state = 'done' AND report IS NOT NULL AND json_typeof(report) <> 'null') "
        "OR (state <> 'done' AND report IS NULL)",
        name="ck_jobs_report",
    ),
    sa.CheckConstraint(
        "(state = 'failed' AND error IS NOT NULL AND json_typeof(error) <> 'null') "
        "OR (state <> 'failed' AND error IS NULL)",
        name="ck_jobs_error",
    ),
    sa.CheckConstraint(
        "(state NOT IN ('running', 'done') OR (commit_sha IS NOT NULL AND length(trim(commit_sha)) > 0)) "
        "AND (state <> 'created' OR commit_sha IS NULL)",
        name="ck_jobs_sha",
    ),
)
sa.Index("ix_jobs_state_created_at", jobs.c.state, jobs.c.created_at, jobs.c.id)

advice_proposals = sa.Table(
    "advice_proposals",
    metadata,
    sa.Column("id", sa.String, primary_key=True),
    sa.Column("job_id", sa.String, sa.ForeignKey("jobs.id"), nullable=False, unique=True),
    sa.Column("advice", sa.JSON(none_as_null=True), nullable=False),
)

advice_decisions = sa.Table(
    "advice_decisions",
    metadata,
    sa.Column("proposal_id", sa.String, sa.ForeignKey("advice_proposals.id"), primary_key=True),
    sa.Column("choice", sa.String, nullable=False),
    sa.Column("comment", sa.Text, nullable=False),
    sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.CheckConstraint("choice IN ('accept', 'reject')", name="ck_advice_decisions_choice"),
    sa.CheckConstraint("comment ~ '[^[:space:]]'", name="ck_advice_decisions_comment"),
)

job_history = sa.Table(
    "job_history",
    metadata,
    sa.Column("job_id", sa.String, sa.ForeignKey("jobs.id", name="fk_job_history_job_id"), primary_key=True),
    sa.Column("sequence", sa.Integer, primary_key=True),
    sa.Column("from_state", sa.String, nullable=True),
    sa.Column("to_state", sa.String, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("sequence >= 0", name="ck_job_history_sequence"),
    sa.CheckConstraint(
        "(sequence = 0 AND from_state IS NULL AND to_state = 'created') "
        "OR (sequence > 0 AND from_state IS NOT NULL)",
        name="ck_job_history_initial",
    ),
    sa.CheckConstraint(
        "from_state IN ('created', 'running', 'done', 'failed')", name="ck_job_history_from_state"
    ),
    sa.CheckConstraint(
        "to_state IN ('created', 'running', 'done', 'failed')", name="ck_job_history_to_state"
    ),
)
