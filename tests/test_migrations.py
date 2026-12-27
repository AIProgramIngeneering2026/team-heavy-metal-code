from datetime import datetime, timezone
from typing import get_args

import pytest
import sqlalchemy as sa
from alembic import command
from fastapi.testclient import TestClient

from api.app import create_app
from api.models import CheckName
from application.job_service import RepositoryJobService
from core.job import Job, JobState
from service.db_models import job_history, jobs
from service.postgres_repository import PostgresJobRepository
from service.runtime import create_runtime_app


NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)


def job_row(**changes):
    return dict(
        id="job-1", operation="check_repository", params={"profile": "basic"},
        idempotency_key="key-1", state="created", created_at=NOW, updated_at=NOW,
    ) | changes


def test_upgrade_empty_database_and_repeat(migrated_db):
    config, engine = migrated_db
    inspector = sa.inspect(engine)

    assert set(inspector.get_table_names()) == {
        "alembic_version", "jobs", "job_history", "advice_proposals", "advice_decisions"
    }
    assert inspector.get_pk_constraint("jobs")[
        "constrained_columns"
    ] == ["id"]
    assert inspector.get_pk_constraint("job_history")[
        "constrained_columns"
    ] == ["job_id", "sequence"]
    assert any(
        c["column_names"] == ["idempotency_key"]
        for c in inspector.get_unique_constraints("jobs")
    )
    assert any(
        i["name"] == "ix_jobs_state_created_at"
        for i in inspector.get_indexes("jobs")
    )

    repository = PostgresJobRepository(engine)
    job = Job(
        operation="check_repository",
        params={
            "repository_url": "https://github.com/example/coursework",
            "profile": "basic",
        },
        idempotency_key="key-1",
        job_id="job-1",
    )

    repository.create_if_absent(job)

    job.start("a" * 40)
    repository.save(job, expected_state=JobState.CREATED)

    job.finish({"compliant": True})
    saved = repository.save(
        job, expected_state=JobState.RUNNING
    )

    command.upgrade(config, "head")

    restored = repository.get(job.id)

    assert restored is not None
    assert restored.job.id == job.id
    assert restored.job.operation == job.operation
    assert restored.job.params == job.params
    assert restored.job.idempotency_key == job.idempotency_key
    assert restored.job.state is JobState.DONE
    assert restored.job.commit_sha == job.commit_sha
    assert restored.job.report == job.report
    assert restored.job.error is None
    assert restored.job.history == job.history
    assert restored.history_timestamps == saved.history_timestamps
    assert restored.created_at == saved.created_at
    assert restored.updated_at == saved.updated_at

    with engine.connect() as conn:
        assert conn.execute(
            sa.text("SELECT version_num FROM alembic_version")
        ).scalar_one() == "0003"

    command.check(config)


@pytest.mark.parametrize("state", [JobState.DONE, JobState.FAILED])
def test_advice_migration_preserves_legacy_job_and_decision_across_restart(migrated_db, state):
    config, engine = migrated_db
    command.downgrade(config, "0002")
    repository = PostgresJobRepository(engine)
    job = Job(
        operation="check_repository",
        params={"repository_url": "https://github.com/example/coursework", "profile": "basic"},
        idempotency_key="legacy-job-key",
        job_id="legacy-job",
    )
    repository.create_if_absent(job)
    job.start("a" * 40)
    repository.save(job, expected_state=JobState.CREATED)
    if state is JobState.FAILED:
        job.fail({"code": "github_unavailable"})
    else:
        job.finish({
            "repository_url": job.params["repository_url"],
            "profile": job.params["profile"],
            "commit_sha": job.commit_sha,
            "compliant": True,
            "results": [
                {"check_name": name, "status": True, "details": "Passed"}
                for name in get_args(CheckName)
            ],
        })
    repository.save(job, expected_state=JobState.RUNNING)

    job_url = f"/jobs/{job.id}"
    advice_url = f"{job_url}/advice"
    with TestClient(create_app(RepositoryJobService(repository))) as client:
        legacy = client.get(job_url)
        assert legacy.status_code == 200

    command.upgrade(config, "head")

    with TestClient(create_runtime_app(engine.url)) as client:
        assert client.get(job_url).json() == legacy.json()
        assert client.get(advice_url).status_code == 404
        payload = {"choice": "accept", "comment": "Check the report manually"}
        assert client.post("/proposals/missing/decision", json=payload).status_code == 404

        analysis = client.post(advice_url)
        assert analysis.status_code == 200
        proposal = analysis.json()
        assert proposal["status"] == "pending"
        assert "decision" not in proposal
        if state is JobState.FAILED:
            assert legacy.json()["failure"]["code"] == "github_unavailable"
            assert proposal["advice"]["action"] == "check_github_access"
            assert {"field": "error_code", "value": "github_unavailable"} in proposal["advice"]["evidence"]
        decision_url = f"/proposals/{proposal['proposal_id']}/decision"
        assert client.post(decision_url, json={**payload, "comment": " \t\n"}).status_code == 422

        recorded = client.post(decision_url, json=payload)
        assert recorded.status_code == 200
        accepted = recorded.json()
        assert accepted["status"] == "accepted"
        assert accepted["advice"] == proposal["advice"]
        decision = accepted["decision"]
        assert {key: decision[key] for key in payload} == payload
        assert datetime.fromisoformat(decision["decided_at"]).utcoffset() is not None
        reanalysis = client.post(advice_url)
        assert reanalysis.status_code == 200
        assert reanalysis.json() == accepted

    with TestClient(create_runtime_app(engine.url)) as client:
        legacy_after_restart = client.get(job_url)
        assert legacy_after_restart.status_code == 200
        assert legacy_after_restart.json() == legacy.json()
        assert client.get(advice_url).json() == accepted
        assert client.post(decision_url, json=payload).json() == accepted
        for change in ({"choice": "reject"}, {"comment": "Different comment"}):
            assert client.post(decision_url, json={**payload, **change}).status_code == 409
        assert client.get(advice_url).json() == accepted


def test_downgrade_and_upgrade(migrated_db):
    config, engine = migrated_db
    command.downgrade(config, "base")
    assert not {"jobs", "job_history"} & set(sa.inspect(engine).get_table_names())
    command.upgrade(config, "head")
    assert {"jobs", "job_history"} <= set(sa.inspect(engine).get_table_names())


def test_upgrade_preserves_jobs_without_creation_correlation_id(migrated_db):
    config, engine = migrated_db
    command.downgrade(config, "0001")
    with engine.begin() as conn:
        conn.execute(jobs.insert().values(**job_row()))
        conn.execute(job_history.insert().values(
            job_id="job-1", sequence=0, to_state="created", created_at=NOW,
        ))

    command.upgrade(config, "head")

    record = PostgresJobRepository(engine).get("job-1")
    assert record.job.id == "job-1"
    assert record.creation_correlation_id is None


def test_unique_idempotency_key_and_optional_key(migrated_db):
    _, engine = migrated_db
    with engine.begin() as conn:
        conn.execute(jobs.insert().values(**job_row()))
        conn.execute(jobs.insert().values(**job_row(id="job-2", idempotency_key=None)))
        conn.execute(jobs.insert().values(**job_row(id="job-3", idempotency_key=None)))
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
        conn.execute(jobs.insert().values(**job_row(id="job-4")))
    with engine.connect() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(jobs)).scalar_one() == 3


@pytest.mark.parametrize("changes", [
    {"state": "unknown"},
    {"state": "running"},
    {"state": "done", "commit_sha": "abc"},
    {"state": "done", "commit_sha": "abc", "report": sa.JSON.NULL},
    {"state": "failed"},
    {"state": "failed", "error": sa.JSON.NULL},
])
def test_invalid_job_state_data_rejected_by_database(migrated_db, changes):
    _, engine = migrated_db
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
        conn.execute(jobs.insert().values(**job_row(**changes)))


def test_history_foreign_key(migrated_db):
    _, engine = migrated_db
    with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
        conn.execute(job_history.insert().values(
            job_id="missing", sequence=0, from_state=None, to_state="created", created_at=NOW,
        ))
