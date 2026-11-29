"""Integration tests for PostgreSQL repository operations."""

from datetime import timezone

import pytest
import sqlalchemy as sa

from core.job import JobState
from core.repository import RepositoryConflictError
from service.db_models import job_history, jobs
from tests.postgres_helpers import make_job


def test_get_missing_job(repository):
    assert repository.get("missing") is None


def test_create_and_get_job(repository):
    job = make_job()

    result = repository.create_if_absent(job)

    assert result.created is True
    assert result.record.job.id == job.id
    assert result.record.job.state is JobState.CREATED

    stored = repository.get(job.id)

    assert stored is not None
    assert stored.job.id == job.id
    assert stored.job.operation == job.operation
    assert stored.job.params == job.params
    assert stored.job.idempotency_key == job.idempotency_key
    assert stored.job.state is JobState.CREATED
    assert stored.job.commit_sha is None
    assert stored.job.report is None
    assert stored.job.error is None
    assert stored.job.history == ((None, JobState.CREATED),)

    assert len(stored.history_timestamps) == 1
    assert stored.created_at == stored.updated_at
    assert stored.created_at.tzinfo is timezone.utc


def test_create_persists_job_and_history(repository, migrated_db):
    _, engine = migrated_db
    job = make_job()

    repository.create_if_absent(job)

    with engine.connect() as conn:
        job_row = conn.execute(
            sa.select(jobs)
        ).mappings().one()

        history_row = conn.execute(
            sa.select(job_history)
        ).mappings().one()

    assert job_row["id"] == job.id
    assert job_row["state"] == "created"
    assert history_row["job_id"] == job.id
    assert history_row["sequence"] == 0
    assert history_row["from_state"] is None
    assert history_row["to_state"] == "created"
    assert history_row["created_at"] == job_row["created_at"]
    assert job_row["created_at"] == job_row["updated_at"]


def test_idempotent_create_returns_existing_job(repository):
    first = repository.create_if_absent(make_job())
    second = repository.create_if_absent(make_job())

    assert first.created is True
    assert second.created is False
    assert second.record.job.id == first.record.job.id
    assert second.record.history_timestamps == first.record.history_timestamps

    assert len(repository.list_by_state(JobState.CREATED)) == 1


def test_idempotent_create_does_not_overwrite_params(repository):
    first = repository.create_if_absent(make_job(profile="basic"))
    second = repository.create_if_absent(make_job(profile="other"))

    assert second.created is False
    assert second.record.job.id == first.record.job.id
    assert second.record.job.params == {"profile": "basic"}

    stored = repository.get(first.record.job.id)
    assert stored.job.params == {"profile": "basic"}


def test_create_without_idempotency_key(repository):
    first = repository.create_if_absent(make_job(key=None))
    second = repository.create_if_absent(make_job(key=None))

    assert first.created is True
    assert second.created is True
    assert first.record.job.id != second.record.job.id

    assert len(repository.list_by_state(JobState.CREATED)) == 2


def test_duplicate_job_id_rejected(repository):
    repository.create_if_absent(
        make_job(key="key-1", job_id="same-id")
    )

    with pytest.raises(RepositoryConflictError):
        repository.create_if_absent(
            make_job(key="key-2", job_id="same-id")
        )

    assert len(repository.list_by_state(JobState.CREATED)) == 1


def test_non_created_job_cannot_be_inserted(repository):
    job = make_job()
    job.start("a" * 40)

    with pytest.raises(ValueError):
        repository.create_if_absent(job)

    assert repository.get(job.id) is None


def test_save_running_job(repository):
    job = make_job()
    created = repository.create_if_absent(job).record

    job.start("a" * 40)
    saved = repository.save(
        job, expected_state=JobState.CREATED
    )

    assert saved.job.state is JobState.RUNNING
    assert saved.job.commit_sha == "a" * 40
    assert saved.job.history == (
        (None, JobState.CREATED),
        (JobState.CREATED, JobState.RUNNING),
    )

    assert len(saved.history_timestamps) == 2
    assert saved.created_at == created.created_at
    assert saved.updated_at >= created.updated_at

    stored = repository.get(job.id)
    assert stored.job.state is JobState.RUNNING
    assert stored.job.commit_sha == "a" * 40
    assert stored.history_timestamps == saved.history_timestamps


def test_save_done_job_with_report(repository):
    job = make_job()
    repository.create_if_absent(job)

    job.start("a" * 40)
    repository.save(job, expected_state=JobState.CREATED)

    report = {"compliant": False, "violations": ["README missing"]}
    job.finish(report)

    repository.save(job, expected_state=JobState.RUNNING)

    stored = repository.get(job.id)

    assert stored.job.state is JobState.DONE
    assert stored.job.report == report
    assert stored.job.commit_sha == "a" * 40
    assert stored.job.error is None
    assert stored.job.history == (
        (None, JobState.CREATED),
        (JobState.CREATED, JobState.RUNNING),
        (JobState.RUNNING, JobState.DONE),
    )
    assert len(stored.history_timestamps) == 3


def test_save_failed_job_before_running(repository):
    job = make_job()
    repository.create_if_absent(job)

    error = {"code": "technical_error"}
    job.fail(error)

    repository.save(job, expected_state=JobState.CREATED)

    stored = repository.get(job.id)

    assert stored.job.state is JobState.FAILED
    assert stored.job.error == error
    assert stored.job.commit_sha is None
    assert stored.job.report is None
    assert stored.job.history == (
        (None, JobState.CREATED),
        (JobState.CREATED, JobState.FAILED),
    )


def test_save_failed_running_job(repository):
    job = make_job()
    repository.create_if_absent(job)

    job.start("a" * 40)
    repository.save(job, expected_state=JobState.CREATED)

    job.fail({"code": "technical_error"})
    repository.save(job, expected_state=JobState.RUNNING)

    stored = repository.get(job.id)

    assert stored.job.state is JobState.FAILED
    assert stored.job.commit_sha == "a" * 40
    assert stored.job.error == {"code": "technical_error"}
    assert stored.job.report is None
    assert stored.job.history == (
        (None, JobState.CREATED),
        (JobState.CREATED, JobState.RUNNING),
        (JobState.RUNNING, JobState.FAILED),
    )


def test_save_missing_job_rejected(repository):
    job = make_job()
    job.start("a" * 40)

    with pytest.raises(KeyError):
        repository.save(job, expected_state=JobState.CREATED)


def test_save_without_transition_rejected(repository):
    job = make_job()
    created = repository.create_if_absent(job).record

    with pytest.raises(RepositoryConflictError):
        repository.save(job, expected_state=JobState.CREATED)

    stored = repository.get(job.id)
    assert stored.job.state is JobState.CREATED
    assert stored.history_timestamps == created.history_timestamps


def test_save_skipped_transition_rejected(repository):
    job = make_job()
    repository.create_if_absent(job)

    job.start("a" * 40)
    job.finish({"compliant": True})

    with pytest.raises(RepositoryConflictError):
        repository.save(job, expected_state=JobState.CREATED)

    stored = repository.get(job.id)
    assert stored.job.state is JobState.CREATED
    assert stored.job.commit_sha is None
    assert stored.job.report is None
    assert len(stored.job.history) == 1


def test_save_stale_state_rejected(repository):
    job = make_job()
    repository.create_if_absent(job)

    stale = repository.get(job.id).job

    job.start("a" * 40)
    repository.save(job, expected_state=JobState.CREATED)

    stale.start("b" * 40)

    with pytest.raises(RepositoryConflictError):
        repository.save(stale, expected_state=JobState.CREATED)

    stored = repository.get(job.id)
    assert stored.job.state is JobState.RUNNING
    assert stored.job.commit_sha == "a" * 40
    assert len(stored.job.history) == 2


def test_save_rewritten_params_rejected(repository):
    job = make_job(profile="basic")
    repository.create_if_absent(job)

    replacement = make_job(
        job_id=job.id,
        profile="other",
    )
    replacement.start("a" * 40)

    with pytest.raises(RepositoryConflictError):
        repository.save(
            replacement, expected_state=JobState.CREATED
        )

    stored = repository.get(job.id)
    assert stored.job.params == {"profile": "basic"}
    assert stored.job.state is JobState.CREATED
    assert len(stored.job.history) == 1


def test_save_rewritten_sha_rejected(repository):
    job = make_job()
    repository.create_if_absent(job)

    job.start("a" * 40)
    repository.save(job, expected_state=JobState.CREATED)

    replacement = make_job(job_id=job.id)
    replacement.start("b" * 40)
    replacement.finish({"compliant": True})

    with pytest.raises(RepositoryConflictError):
        repository.save(
            replacement, expected_state=JobState.RUNNING
        )

    stored = repository.get(job.id)
    assert stored.job.commit_sha == "a" * 40
    assert stored.job.state is JobState.RUNNING
    assert stored.job.report is None


def test_saved_report_cannot_be_rewritten(repository):
    job = make_job()
    repository.create_if_absent(job)

    job.start("a" * 40)
    repository.save(job, expected_state=JobState.CREATED)

    job.finish({"compliant": False})
    saved = repository.save(
        job, expected_state=JobState.RUNNING
    )

    replacement = make_job(job_id=job.id)
    replacement.start("a" * 40)
    replacement.finish({"compliant": True})

    with pytest.raises(RepositoryConflictError):
        repository.save(
            replacement, expected_state=JobState.DONE
        )

    stored = repository.get(job.id)
    assert stored.job.state is JobState.DONE
    assert stored.job.report == {"compliant": False}
    assert stored.history_timestamps == saved.history_timestamps


def test_repository_returns_detached_job(repository):
    job = make_job()
    result = repository.create_if_absent(job)

    result.record.job.start("a" * 40)

    stored = repository.get(job.id)
    assert stored.job.state is JobState.CREATED
    assert stored.job.commit_sha is None

    stored.job.start("b" * 40)

    fresh = repository.get(job.id)
    assert fresh.job.state is JobState.CREATED
    assert fresh.job.commit_sha is None
    assert len(fresh.job.history) == 1


def test_list_by_state_filters_jobs(repository):
    created = make_job(key="created")
    running = make_job(key="running")
    done = make_job(key="done")
    failed = make_job(key="failed")

    for job in (created, running, done, failed):
        repository.create_if_absent(job)

    running.start("a" * 40)
    repository.save(
        running, expected_state=JobState.CREATED
    )

    done.start("b" * 40)
    repository.save(done, expected_state=JobState.CREATED)
    done.finish({"compliant": True})
    repository.save(done, expected_state=JobState.RUNNING)

    failed.fail({"code": "technical_error"})
    repository.save(
        failed, expected_state=JobState.CREATED
    )

    for state, job in (
        (JobState.CREATED, created),
        (JobState.RUNNING, running),
        (JobState.DONE, done),
        (JobState.FAILED, failed),
    ):
        records = repository.list_by_state(state)
        assert len(records) == 1
        assert records[0].job.id == job.id
        assert records[0].job.state is state


def test_list_by_state_order(repository, migrated_db):
    _, engine = migrated_db

    first = make_job(key=None, job_id="job-z")
    second = make_job(key=None, job_id="job-a")

    created = repository.create_if_absent(first).record
    repository.create_if_absent(second)

    with engine.begin() as conn:
        conn.execute(
            jobs.update()
            .where(jobs.c.id == second.id)
            .values(
                created_at=created.created_at,
                updated_at=created.created_at,
            )
        )
        conn.execute(
            job_history.update()
            .where(job_history.c.job_id == second.id)
            .values(created_at=created.created_at)
        )

    records = repository.list_by_state(JobState.CREATED)

    assert [record.job.id for record in records] == [
        "job-a",
        "job-z",
    ]
