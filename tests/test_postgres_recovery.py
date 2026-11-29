"""Integration tests for PostgreSQL persistence and recovery."""

import pytest
import sqlalchemy as sa

from core.job import Job, JobState
from core.repository import RepositoryConflictError
from service.postgres_repository import PostgresJobRepository
from tests.postgres_helpers import make_job


def test_job_persists_after_repository_restart(
    repository, migrated_db
):
    _, engine = migrated_db

    repository_url = "https://github.com/example/coursework"
    commit_sha = "a" * 40

    job = Job(
        operation="check_repository",
        params={
            "repository_url": repository_url,
            "profile": "basic",
        },
        idempotency_key="key-1",
    )

    repository.create_if_absent(job)

    job.start(commit_sha)
    repository.save(
        job, expected_state=JobState.CREATED
    )

    report = {
        "repository_url": repository_url,
        "profile": "basic",
        "commit_sha": commit_sha,
        "compliant": False,
        "results": [
            {
                "check_name": "file:README.md",
                "status": True,
                "details": "Файл README.md найден.",
            },
            {
                "check_name": "file:CONTRIBUTING.md",
                "status": False,
                "details": "Файл CONTRIBUTING.md отсутствует.",
            },
            {
                "check_name": "section:README.md:Описание проекта",
                "status": True,
                "details": "Раздел найден.",
            },
            {
                "check_name": "section:README.md:Запуск",
                "status": False,
                "details": "Раздел отсутствует.",
            },
            {
                "check_name": "section:README.md:Тестирование",
                "status": True,
                "details": "Раздел найден.",
            },
        ],
    }

    job.finish(report)

    saved = repository.save(
        job, expected_state=JobState.RUNNING
    )

    engine.dispose()

    new_engine = sa.create_engine(engine.url)

    try:
        restarted = PostgresJobRepository(new_engine)
        stored = restarted.get(job.id)

        assert stored is not None
        assert stored.job.id == job.id
        assert stored.job.operation == job.operation
        assert stored.job.state is JobState.DONE
        assert stored.job.commit_sha == commit_sha
        assert stored.job.report == report
        assert stored.job.error is None
        assert stored.job.params == job.params
        assert stored.job.idempotency_key == job.idempotency_key

        assert len(stored.job.report["results"]) == 5
        assert stored.job.report["compliant"] is False

        assert stored.job.history == saved.job.history
        assert stored.history_timestamps == saved.history_timestamps
        assert stored.created_at == saved.created_at
        assert stored.updated_at == saved.updated_at

        repeated = restarted.create_if_absent(
            Job(
                operation=job.operation,
                params=job.params,
                idempotency_key=job.idempotency_key,
            )
        )

        assert repeated.created is False
        assert repeated.record.job.id == job.id
        assert repeated.record.job.state is JobState.DONE
        assert repeated.record.job.report == report
        assert repeated.record.history_timestamps == saved.history_timestamps

        assert len(restarted.list_by_state(JobState.DONE)) == 1
        assert restarted.list_by_state(JobState.CREATED) == []

    finally:
        new_engine.dispose()


def test_recover_interrupted_jobs_after_restart(
    repository, migrated_db
):
    _, engine = migrated_db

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
    repository.save(
        done, expected_state=JobState.CREATED
    )
    done.finish({"compliant": True})
    repository.save(
        done, expected_state=JobState.RUNNING
    )

    failed.fail({"code": "technical_error"})
    repository.save(
        failed, expected_state=JobState.CREATED
    )

    engine.dispose()

    new_engine = sa.create_engine(engine.url)

    try:
        restarted = PostgresJobRepository(new_engine)

        interrupted = restarted.list_by_state(
            JobState.RUNNING
        )

        assert len(interrupted) == 1
        assert interrupted[0].job.id == running.id

        for record in interrupted:
            record.job.recover_after_restart()

            restarted.save(
                record.job,
                expected_state=JobState.RUNNING,
            )

        recovered = restarted.get(running.id)

        assert recovered.job.state is JobState.FAILED
        assert recovered.job.error["code"] == "interrupted"
        assert recovered.job.commit_sha == "a" * 40
        assert recovered.job.report is None

        assert recovered.job.history == (
            (None, JobState.CREATED),
            (JobState.CREATED, JobState.RUNNING),
            (JobState.RUNNING, JobState.FAILED),
        )

        assert restarted.get(created.id).job.state is JobState.CREATED

        completed = restarted.get(done.id).job
        assert completed.state is JobState.DONE
        assert completed.report == {"compliant": True}

        previously_failed = restarted.get(failed.id).job
        assert previously_failed.state is JobState.FAILED
        assert previously_failed.error == {
            "code": "technical_error"
        }

        assert restarted.list_by_state(JobState.RUNNING) == []

    finally:
        new_engine.dispose()


def test_failed_job_persists_after_repository_restart(
    repository, migrated_db
):
    _, engine = migrated_db

    job = Job(
        operation="check_repository",
        params={
            "repository_url": "https://github.com/example/coursework",
            "profile": "basic",
        },
        idempotency_key="failed-key",
    )

    repository.create_if_absent(job)

    error = {
        "code": "github_unavailable",
        "message": "GitHub API is unavailable.",
    }

    job.fail(error)

    saved = repository.save(
        job, expected_state=JobState.CREATED
    )

    engine.dispose()

    new_engine = sa.create_engine(engine.url)

    try:
        restarted = PostgresJobRepository(new_engine)
        stored = restarted.get(job.id)

        assert stored is not None
        assert stored.job.id == job.id
        assert stored.job.operation == job.operation
        assert stored.job.state is JobState.FAILED
        assert stored.job.error == error
        assert stored.job.report is None
        assert stored.job.commit_sha is None
        assert stored.job.params == job.params
        assert stored.job.idempotency_key == job.idempotency_key

        assert stored.job.history == (
            (None, JobState.CREATED),
            (JobState.CREATED, JobState.FAILED),
        )

        assert stored.history_timestamps == saved.history_timestamps
        assert stored.created_at == saved.created_at
        assert stored.updated_at == saved.updated_at

        repeated = restarted.create_if_absent(
            Job(
                operation=job.operation,
                params=job.params,
                idempotency_key=job.idempotency_key,
            )
        )

        assert repeated.created is False
        assert repeated.record.job.id == job.id
        assert repeated.record.job.state is JobState.FAILED
        assert repeated.record.job.error == error

        replacement = Job(
            operation=job.operation,
            params=job.params,
            idempotency_key=job.idempotency_key,
            job_id=job.id,
        )

        replacement.fail({
            "code": "repository_not_found",
            "message": "Repository was not found.",
        })

        with pytest.raises(RepositoryConflictError):
            restarted.save(
                replacement,
                expected_state=JobState.FAILED,
            )

        final = restarted.get(job.id)

        assert final.job.state is JobState.FAILED
        assert final.job.error == error
        assert final.history_timestamps == saved.history_timestamps

        assert len(restarted.list_by_state(JobState.FAILED)) == 1
        assert restarted.list_by_state(JobState.CREATED) == []

        with restarted.claim_created(job.id) as claimed:
            assert claimed is None

    finally:
        new_engine.dispose()
