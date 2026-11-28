import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timezone
from pathlib import Path
from threading import Barrier

import pytest
import sqlalchemy as sa

from core.job import Job, JobState
from core.repository import RepositoryConflictError
from service.db_models import job_history, jobs
from service.postgres_repository import PostgresJobRepository


@pytest.fixture
def repository(migrated_db):
    _, engine = migrated_db
    return PostgresJobRepository(engine)


def make_job(key="key-1", job_id=None, profile="basic"):
    return Job(
        operation="check_repository",
        params={"profile": profile},
        idempotency_key=key,
        job_id=job_id,
    )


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
