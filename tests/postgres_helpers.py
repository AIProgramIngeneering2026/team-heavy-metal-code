
"""Shared helpers for PostgreSQL repository tests."""

from core.job import Job


def make_job(key="key-1", job_id=None, profile="basic"):
    return Job(
        operation="check_repository",
        params={"profile": profile},
        idempotency_key=key,
        job_id=job_id,
    )
