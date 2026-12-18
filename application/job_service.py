"""Application service for durable Job creation and retrieval."""

import re

from core.job import Job
from core.repository import JobRepository, StoredJob

from .contracts import CreationResult, JobView
from .errors import (
    IdempotencyConflictError,
    InvalidJobParametersError,
    JobNotFoundError,
)


OPERATION = "check_repository"

REPOSITORY_URL_PATTERN = (
    r"^https://github\.com/[A-Za-z0-9][A-Za-z0-9-]*/"
    r"[A-Za-z0-9_.-]*[A-Za-z0-9_-][A-Za-z0-9_.-]*/?$"
)


def _validate_request(
    repository_url: str,
    profile: str,
    idempotency_key: str,
) -> None:
    fields: list[str] = []

    if (
        not isinstance(repository_url, str)
        or not 1 <= len(repository_url) <= 2048
        or re.fullmatch(REPOSITORY_URL_PATTERN, repository_url) is None
    ):
        fields.append("repository_url")

    if profile != "basic":
        fields.append("profile")

    if (
        not isinstance(idempotency_key, str)
        or not 1 <= len(idempotency_key) <= 128
        or "\x00" in idempotency_key
        or not any(not char.isspace() for char in idempotency_key)
    ):
        fields.append("Idempotency-Key")

    if fields:
        raise InvalidJobParametersError(tuple(fields))


def _to_view(record: StoredJob) -> JobView:
    job = record.job

    return JobView(
        id=job.id,
        state=job.state,
        created_at=record.created_at,
        updated_at=record.updated_at,
        report=job.report,
        error=job.error,
    )


class RepositoryJobService:
    """Create and read Jobs through the storage contract."""

    def __init__(self, repository: JobRepository) -> None:
        self._repository = repository

    def create_job(
        self,
        *,
        repository_url: str,
        profile: str,
        idempotency_key: str,
        creation_correlation_id: str | None = None,
    ) -> CreationResult:
        _validate_request(repository_url, profile, idempotency_key)

        params = {
            "repository_url": repository_url,
            "profile": profile,
        }

        job = Job(
            operation=OPERATION,
            params=params,
            idempotency_key=idempotency_key,
        )

        result = self._repository.create_if_absent(
            job, creation_correlation_id=creation_correlation_id,
        )
        stored_job = result.record.job

        if not result.created and (
            stored_job.operation != OPERATION
            or stored_job.params != params
        ):
            raise IdempotencyConflictError()

        return CreationResult(
            job=_to_view(result.record),
            created=result.created,
        )

    def get_job(self, job_id: str) -> JobView:
        if "\x00" in job_id:
            raise JobNotFoundError(job_id)

        record = self._repository.get(job_id)

        if record is None:
            raise JobNotFoundError(job_id)

        return _to_view(record)
