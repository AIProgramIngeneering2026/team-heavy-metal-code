"""Storage port for Jobs; independent of SQL and HTTP."""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from .job import Job, JobState


class RepositoryConflictError(ValueError):
    """The stored Job no longer matches the requested write."""


@dataclass(frozen=True)
class StoredJob:
    """Detached Job with UTC persistence time for each history entry."""

    job: Job
    history_timestamps: tuple[datetime, ...]
    creation_correlation_id: str | None = None

    @property
    def created_at(self) -> datetime:
        return self.history_timestamps[0]

    @property
    def updated_at(self) -> datetime:
        return self.history_timestamps[-1]


@dataclass(frozen=True)
class CreateJobResult:
    record: StoredJob
    created: bool


class JobRepository(Protocol):
    def get(self, job_id: str) -> StoredJob | None:
        """Return detached data, or None if the Job is absent."""
        ...

    def create_if_absent(
        self, job: Job, *, creation_correlation_id: str | None = None,
    ) -> CreateJobResult:
        """Atomically insert a created Job or return the owner of its key.

        None means no idempotency key. A duplicate ID without a matching
        key raises RepositoryConflictError. Request comparison is done by
        the caller; this operation never modifies an existing Job.
        Reject non-created input with ValueError.
        """
        ...

    def save(self, job: Job, *, expected_state: JobState) -> StoredJob:
        """Persist exactly one transition and its history atomically.

        Raise KeyError if absent, RepositoryConflictError for stale state
        or changed stored identity, parameters, SHA or history prefix.
        Invalid transitions are rejected. No same-state writes.
        The caller must own the Job and not mutate it during the call.
        """
        ...

    def list_by_state(self, state: JobState) -> list[StoredJob]:
        """Return detached Jobs ordered by creation time, then ID."""
        ...

    def claim_created(self, job_id: str) -> AbstractContextManager[StoredJob | None]:
        """Try to claim a created Job exclusively among cooperating workers.

        Yield detached data, or None if absent, not created or already
        claimed. The claim does not change the stored state. Hold it while
        obtaining the SHA and saving created -> running/failed; release it
        before executing Tools. Leaving the context releases the claim even
        on exceptions. A process crash must also release persistent claims.
        Workers must claim before processing; save still checks stale state.
        """
        ...
