"""PostgreSQL integration checks for health probes and the p7 demo transfer."""

import os
import sqlite3
from contextlib import closing
from threading import Event
from unittest.mock import Mock

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from core.job import JobState
from api.app import create_app
from service.db_models import job_history, jobs
from service.p7_transfer import JOB_ID, main
from service.runtime import create_runtime_app


def test_database_outage_and_recovery(migrated_db):
    _, engine = migrated_db
    app = create_runtime_app(engine.url)
    with TestClient(app) as client:
        assert client.get("/readyz").status_code == 200
        original = app.state.engine
        unavailable = Mock()
        unavailable.connect.side_effect = OperationalError(None, None, Exception("private"))
        app.state.engine = unavailable
        live = client.get("/livez")
        assert live.status_code == 200
        assert live.json() == {"status": "alive"}
        unavailable.connect.assert_not_called()
        ready = client.get("/readyz")
        unavailable.connect.assert_called_once()
        assert ready.status_code == 503
        assert ready.json() == {
            "error": {"code": "not_ready", "message": "Job storage is not ready.", "details": []}
        }
        assert ready.headers["X-Correlation-ID"] != live.headers["X-Correlation-ID"]
        app.state.engine = original
        recovered = client.get("/readyz")
        assert recovered.status_code == 200
        assert recovered.json() == {"status": "ready"}


def test_readiness_detects_missing_column_and_recovers(migrated_db):
    _, engine = migrated_db
    app = create_runtime_app(engine.url)
    with TestClient(app) as client:
        assert set(app.openapi()["paths"]) == set(create_app().openapi()["paths"])
        with engine.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE jobs RENAME creation_correlation_id TO hidden_id")
        try:
            assert client.get("/readyz").status_code == 503
            assert client.get("/livez").status_code == 200
        finally:
            with engine.begin() as conn:
                conn.exec_driver_sql("ALTER TABLE jobs RENAME hidden_id TO creation_correlation_id")
        assert client.get("/readyz").status_code == 200
    with engine.connect() as conn:
        assert conn.execute(sa.select(jobs)).first() is None


def test_readiness_times_out_while_waiting_for_storage(migrated_db, monkeypatch):
    _, engine = migrated_db
    release = Event()
    monkeypatch.setattr("service.runtime.READINESS_TIMEOUT", 0.1)
    monkeypatch.setattr("service.runtime._check_storage", lambda engine: release.wait(3))
    with TestClient(create_runtime_app(engine.url)) as client:
        try:
            assert client.get("/readyz").status_code == 503
            assert client.get("/livez").status_code == 200
        finally:
            release.set()


@pytest.fixture
def demo(tmp_path, migrated_db, monkeypatch):
    """Only legacy columns are needed here. The manual run uses commit 9514222."""
    path = tmp_path / "jobs.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY, operation TEXT, params JSON, idempotency_key TEXT,
                state TEXT, commit_sha TEXT, report JSON, error JSON,
                created_at TEXT, updated_at TEXT
            );
            CREATE TABLE job_history (
                job_id TEXT, sequence INTEGER, from_state TEXT, to_state TEXT,
                created_at TEXT, PRIMARY KEY (job_id, sequence)
            );
        """)
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    main(["seed", str(path)])
    return str(path)


def test_transfer_preserves_history_and_is_readable_via_api(demo, migrated_db, repository):
    _, engine = migrated_db
    main(["transfer", demo])
    record = repository.get(JOB_ID)
    assert record.creation_correlation_id is None
    assert record.job.idempotency_key == JOB_ID
    assert record.job.history == (
        (None, JobState.CREATED), (JobState.CREATED, JobState.FAILED)
    )
    with TestClient(create_runtime_app(engine.url)) as client:
        response = client.get(f"/jobs/{JOB_ID}")
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == JOB_ID
    assert data["status"] == "failed"
    assert data["failure"]["code"] == "github_unavailable"
    assert data["created_at"] == "2026-12-19T10:00:00Z"
    assert data["updated_at"] == "2026-12-19T10:00:01Z"


def test_transfer_rolls_back_when_history_insert_fails(demo, migrated_db):
    _, engine = migrated_db
    with engine.begin() as conn:
        conn.execute(sa.text(
            "ALTER TABLE job_history ADD CONSTRAINT reject_second CHECK (sequence <> 1)"
        ))
    with pytest.raises(sa.exc.IntegrityError):
        main(["transfer", demo])
    with engine.connect() as conn:
        assert conn.execute(sa.select(jobs)).first() is None
        assert conn.execute(sa.select(job_history)).first() is None


def test_transfer_rejects_inconsistent_history(demo, repository):
    with closing(sqlite3.connect(demo)) as db:
        db.execute("UPDATE job_history SET to_state='running' WHERE sequence=1")
        db.commit()
    with pytest.raises(ValueError, match="Inconsistent demo history"):
        main(["transfer", demo])
    assert repository.get(JOB_ID) is None
