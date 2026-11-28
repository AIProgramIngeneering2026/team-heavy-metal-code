"""Integration tests for PostgreSQL transaction guarantees."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
import sqlalchemy as sa

from core.job import JobState
from core.repository import RepositoryConflictError
from service.db_models import job_history, jobs
from service.postgres_repository import PostgresJobRepository
from tests.postgres_helpers import make_job


def test_create_rolls_back_when_history_insert_fails(
    repository, migrated_db
):
    _, engine = migrated_db
    job = make_job()

    with engine.begin() as conn:
        conn.execute(sa.text(
            "ALTER TABLE job_history "
            "ADD CONSTRAINT test_reject_created "
            "CHECK (to_state <> 'created')"
        ))

    with pytest.raises(sa.exc.IntegrityError):
        repository.create_if_absent(job)

    assert repository.get(job.id) is None

    with engine.connect() as conn:
        assert conn.execute(
            sa.select(sa.func.count()).select_from(jobs)
        ).scalar_one() == 0

        assert conn.execute(
            sa.select(sa.func.count()).select_from(job_history)
        ).scalar_one() == 0

    with engine.begin() as conn:
        conn.execute(sa.text(
            "ALTER TABLE job_history "
            "DROP CONSTRAINT test_reject_created"
        ))

    result = repository.create_if_absent(job)

    assert result.created is True
    assert result.record.job.id == job.id


def test_save_rolls_back_when_running_history_insert_fails(
    repository, migrated_db
):
    _, engine = migrated_db
    job = make_job()
    created = repository.create_if_absent(job).record

    with engine.begin() as conn:
        conn.execute(sa.text(
            "ALTER TABLE job_history "
            "ADD CONSTRAINT test_reject_running "
            "CHECK (to_state <> 'running')"
        ))

    job.start("a" * 40)

    with pytest.raises(sa.exc.IntegrityError):
        repository.save(job, expected_state=JobState.CREATED)

    stored = repository.get(job.id)

    assert stored.job.state is JobState.CREATED
    assert stored.job.commit_sha is None
    assert stored.job.history == ((None, JobState.CREATED),)
    assert stored.history_timestamps == created.history_timestamps
    assert stored.updated_at == created.updated_at

    with engine.begin() as conn:
        conn.execute(sa.text(
            "ALTER TABLE job_history "
            "DROP CONSTRAINT test_reject_running"
        ))

    saved = repository.save(
        job, expected_state=JobState.CREATED
    )

    assert saved.job.state is JobState.RUNNING
    assert saved.job.commit_sha == "a" * 40
    assert len(saved.job.history) == 2


def test_save_rolls_back_when_done_history_insert_fails(
    repository, migrated_db
):
    _, engine = migrated_db
    job = make_job()

    repository.create_if_absent(job)

    job.start("a" * 40)
    running = repository.save(
        job, expected_state=JobState.CREATED
    )

    with engine.begin() as conn:
        conn.execute(sa.text(
            "ALTER TABLE job_history "
            "ADD CONSTRAINT test_reject_done "
            "CHECK (to_state <> 'done')"
        ))

    report = {"compliant": True}
    job.finish(report)

    with pytest.raises(sa.exc.IntegrityError):
        repository.save(job, expected_state=JobState.RUNNING)

    stored = repository.get(job.id)

    assert stored.job.state is JobState.RUNNING
    assert stored.job.report is None
    assert stored.job.commit_sha == "a" * 40
    assert stored.job.history == (
        (None, JobState.CREATED),
        (JobState.CREATED, JobState.RUNNING),
    )
    assert stored.history_timestamps == running.history_timestamps
    assert stored.updated_at == running.updated_at

    with engine.begin() as conn:
        conn.execute(sa.text(
            "ALTER TABLE job_history "
            "DROP CONSTRAINT test_reject_done"
        ))

    saved = repository.save(
        job, expected_state=JobState.RUNNING
    )

    assert saved.job.state is JobState.DONE
    assert saved.job.report == report
    assert len(saved.job.history) == 3


def test_concurrent_create_with_same_key(migrated_db):
    _, engine = migrated_db
    workers = 8
    barrier = Barrier(workers)

    def create():
        repository = PostgresJobRepository(engine)
        job = make_job(key="shared-key")

        barrier.wait(timeout=10)

        return repository.create_if_absent(job)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(create)
            for _ in range(workers)
        ]
        results = [
            future.result(timeout=20)
            for future in futures
        ]

    assert sum(result.created for result in results) == 1

    assert len({
        result.record.job.id
        for result in results
    }) == 1

    repository = PostgresJobRepository(engine)
    assert len(repository.list_by_state(JobState.CREATED)) == 1

    with engine.connect() as conn:
        assert conn.execute(
            sa.select(sa.func.count()).select_from(jobs)
        ).scalar_one() == 1

        assert conn.execute(
            sa.select(sa.func.count()).select_from(job_history)
        ).scalar_one() == 1


def test_concurrent_save_only_one_transition_wins(
    repository, migrated_db
):
    _, engine = migrated_db

    job = make_job()
    repository.create_if_absent(job)

    barrier = Barrier(2)

    def save(sha):
        local_repository = PostgresJobRepository(engine)
        candidate = local_repository.get(job.id).job
        candidate.start(sha)

        barrier.wait(timeout=10)

        try:
            return local_repository.save(
                candidate,
                expected_state=JobState.CREATED,
            )
        except RepositoryConflictError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(save, "a" * 40)
        second = executor.submit(save, "b" * 40)

        results = [
            first.result(timeout=20),
            second.result(timeout=20),
        ]

    winners = [
        result
        for result in results
        if result is not None
    ]

    assert len(winners) == 1

    stored = repository.get(job.id)

    assert stored.job.state is JobState.RUNNING
    assert stored.job.commit_sha == winners[0].job.commit_sha
    assert stored.job.history == (
        (None, JobState.CREATED),
        (JobState.CREATED, JobState.RUNNING),
    )
    assert len(stored.history_timestamps) == 2


@pytest.mark.parametrize(
    "initial_state",
    [JobState.CREATED, JobState.RUNNING],
)
def test_save_rolls_back_when_failed_history_insert_fails(
    repository, migrated_db, initial_state
):
    _, engine = migrated_db
    job = make_job()

    before = repository.create_if_absent(job).record

    if initial_state is JobState.RUNNING:
        job.start("a" * 40)
        before = repository.save(
            job, expected_state=JobState.CREATED
        )

    with engine.begin() as conn:
        conn.execute(sa.text(
            "ALTER TABLE job_history "
            "ADD CONSTRAINT test_reject_failed "
            "CHECK (to_state <> 'failed')"
        ))

    error = {
        "code": "github_unavailable",
        "message": "GitHub API is unavailable.",
    }

    job.fail(error)

    with pytest.raises(sa.exc.IntegrityError):
        repository.save(
            job, expected_state=initial_state
        )

    stored = repository.get(job.id)

    assert stored is not None
    assert stored.job.state is initial_state
    assert stored.job.commit_sha == before.job.commit_sha
    assert stored.job.report is None
    assert stored.job.error is None
    assert stored.job.params == before.job.params
    assert stored.job.idempotency_key == before.job.idempotency_key
    assert stored.job.history == before.job.history
    assert stored.history_timestamps == before.history_timestamps
    assert stored.created_at == before.created_at
    assert stored.updated_at == before.updated_at

    with engine.begin() as conn:
        conn.execute(sa.text(
            "ALTER TABLE job_history "
            "DROP CONSTRAINT test_reject_failed"
        ))

    saved = repository.save(
        job, expected_state=initial_state
    )

    assert saved.job.state is JobState.FAILED
    assert saved.job.error == error
    assert saved.job.report is None
    assert saved.job.commit_sha == before.job.commit_sha

    assert saved.job.history == (
        *before.job.history,
        (initial_state, JobState.FAILED),
    )

    assert len(saved.history_timestamps) == (
        len(before.history_timestamps) + 1
    )
    assert saved.history_timestamps[:-1] == before.history_timestamps
    assert saved.updated_at >= before.updated_at

    final = repository.get(job.id)

    assert final.job.state is JobState.FAILED
    assert final.job.error == error
    assert final.history_timestamps == saved.history_timestamps
