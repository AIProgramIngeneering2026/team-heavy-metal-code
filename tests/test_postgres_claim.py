"""Integration tests for exclusive PostgreSQL Job claims."""

import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from core.job import JobState
from service.postgres_repository import PostgresJobRepository
from tests.postgres_helpers import make_job


def test_claim_missing_job(repository):
    with repository.claim_created("missing") as claimed:
        assert claimed is None


@pytest.mark.parametrize("state", [
    JobState.RUNNING,
    JobState.DONE,
    JobState.FAILED,
])
def test_claim_non_created_job_rejected(repository, state):
    job = make_job()
    repository.create_if_absent(job)

    if state in (JobState.RUNNING, JobState.DONE):
        job.start("a" * 40)
        repository.save(
            job, expected_state=JobState.CREATED
        )

    if state is JobState.DONE:
        job.finish({"compliant": True})
        repository.save(
            job, expected_state=JobState.RUNNING
        )

    if state is JobState.FAILED:
        job.fail({"code": "technical_error"})
        repository.save(
            job, expected_state=JobState.CREATED
        )

    with repository.claim_created(job.id) as claimed:
        assert claimed is None


def test_claim_released_after_context_exit(repository):
    job = make_job()
    repository.create_if_absent(job)

    with repository.claim_created(job.id) as claimed:
        assert claimed is not None
        assert claimed.job.id == job.id
        assert claimed.job.state is JobState.CREATED

    with repository.claim_created(job.id) as claimed:
        assert claimed is not None

    stored = repository.get(job.id)
    assert stored.job.state is JobState.CREATED
    assert len(stored.job.history) == 1


def test_claim_released_after_exception(repository):
    job = make_job()
    repository.create_if_absent(job)

    with pytest.raises(RuntimeError, match="worker failure"):
        with repository.claim_created(job.id) as claimed:
            assert claimed is not None
            raise RuntimeError("worker failure")

    with repository.claim_created(job.id) as claimed:
        assert claimed is not None


def test_same_job_cannot_be_claimed_twice(
    repository, migrated_db
):
    _, engine = migrated_db
    other = PostgresJobRepository(engine)

    job = make_job()
    repository.create_if_absent(job)

    with repository.claim_created(job.id) as first:
        assert first is not None

        with other.claim_created(job.id) as second:
            assert second is None

    with other.claim_created(job.id) as claimed:
        assert claimed is not None


def test_different_jobs_can_be_claimed_independently(
    repository
):
    first = make_job(key="first")
    second = make_job(key="second")

    repository.create_if_absent(first)
    repository.create_if_absent(second)

    with repository.claim_created(first.id) as a:
        assert a is not None

        with repository.claim_created(second.id) as b:
            assert b is not None
            assert a.job.id != b.job.id


def test_save_transition_inside_claim(repository):
    job = make_job()
    repository.create_if_absent(job)

    with repository.claim_created(job.id) as claimed:
        assert claimed is not None

        claimed.job.start("a" * 40)

        saved = repository.save(
            claimed.job,
            expected_state=JobState.CREATED,
        )

        assert saved.job.state is JobState.RUNNING

        stored = repository.get(job.id)
        assert stored.job.state is JobState.RUNNING
        assert stored.job.commit_sha == "a" * 40

    with repository.claim_created(job.id) as claimed:
        assert claimed is None


def test_concurrent_claim_only_one_worker_wins(
    repository, migrated_db
):
    _, engine = migrated_db
    job = make_job()
    repository.create_if_absent(job)

    workers = 8
    start_barrier = Barrier(workers)
    finish_barrier = Barrier(workers)

    def claim():
        local_repository = PostgresJobRepository(engine)

        start_barrier.wait(timeout=10)

        with local_repository.claim_created(job.id) as record:
            acquired = record is not None

            finish_barrier.wait(timeout=10)

            return acquired

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(claim)
            for _ in range(workers)
        ]

        results = [
            future.result(timeout=20)
            for future in futures
        ]

    assert sum(results) == 1

    stored = repository.get(job.id)
    assert stored.job.state is JobState.CREATED
    assert len(stored.job.history) == 1

    with repository.claim_created(job.id) as claimed:
        assert claimed is not None


def test_claim_released_after_worker_process_crash(
    repository, tmp_path
):
    job = make_job()
    created = repository.create_if_absent(job).record

    ready_file = tmp_path / "worker_ready"

    worker_script = """
import os
import sys
from pathlib import Path

import sqlalchemy as sa

from service.postgres_repository import PostgresJobRepository

engine = sa.create_engine(os.environ["TEST_DATABASE_URL"])
repository = PostgresJobRepository(engine)

with repository.claim_created(sys.argv[1]) as claimed:
    if claimed is None:
        raise RuntimeError("Worker could not claim Job")

    Path(sys.argv[2]).touch()
    sys.stdin.read()
"""

    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            worker_script,
            job.id,
            str(ready_file),
        ],
        cwd=Path(__file__).resolve().parents[1],
        stdin=subprocess.PIPE,
    ) as process:
        try:
            deadline = time.monotonic() + 15

            while not ready_file.exists():
                assert process.poll() is None, (
                    "Worker exited before acquiring claim"
                )
                assert time.monotonic() < deadline, (
                    "Worker did not acquire claim in time"
                )
                time.sleep(0.05)

            with repository.claim_created(job.id) as claimed:
                assert claimed is None

            process.kill()
            process.wait(timeout=10)

        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)

    deadline = time.monotonic() + 10

    while True:
        with repository.claim_created(job.id) as claimed:
            if claimed is not None:
                assert claimed.job.id == job.id
                assert claimed.job.state is JobState.CREATED
                assert claimed.job.history == (
                    (None, JobState.CREATED),
                )
                assert (
                    claimed.history_timestamps
                    == created.history_timestamps
                )
                break

        assert time.monotonic() < deadline, (
            "Claim was not released after worker crash"
        )
        time.sleep(0.05)
