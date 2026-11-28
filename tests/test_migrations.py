import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from service.db_models import job_history, jobs

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def migrated_db():
    test_url = os.environ.get("TEST_DATABASE_URL")
    if not test_url:
        pytest.fail("TEST_DATABASE_URL is not configured")

    url = sa.engine.make_url(test_url)

    if url.get_backend_name() != "postgresql":
        pytest.fail("Tests require PostgreSQL")

    if not url.database or not url.database.endswith("_test"):
        pytest.fail("Tests require a separate database ending in _test")

    main_url = os.environ.get("DATABASE_URL")
    if main_url:
        if sa.engine.make_url(main_url).database == url.database:
            pytest.fail("Test database must differ from the application database")

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option(
        "sqlalchemy.url",
        url.render_as_string(hide_password=False).replace("%", "%%"),
    )

    engine = sa.create_engine(url)

    try:
        with engine.connect() as conn:
            actual_database = conn.execute(
                sa.text("SELECT current_database()")
            ).scalar_one()

            if actual_database != url.database:
                pytest.fail("Unexpected database connection")

            tables = set(sa.inspect(conn).get_table_names())

            if tables - {"alembic_version"}:
                pytest.fail("Test database must be empty")

            if "alembic_version" in tables:
                version_count = conn.execute(
                    sa.text("SELECT COUNT(*) FROM alembic_version")
                ).scalar_one()

                if version_count:
                    pytest.fail("Test database already has applied migrations")

        command.upgrade(config, "head")

        try:
            yield config, engine
        finally:
            command.downgrade(config, "base")
    finally:
        engine.dispose()


def job_row(**changes):
    return dict(
        id="job-1", operation="check_repository", params={"profile": "basic"},
        idempotency_key="key-1", state="created", created_at=NOW, updated_at=NOW,
    ) | changes


def test_upgrade_empty_database_and_repeat(migrated_db):
    config, engine = migrated_db
    inspector = sa.inspect(engine)
    assert set(inspector.get_table_names()) == {"alembic_version", "jobs", "job_history"}
    assert inspector.get_pk_constraint("jobs")["constrained_columns"] == ["id"]
    assert inspector.get_pk_constraint("job_history")["constrained_columns"] == ["job_id", "sequence"]
    assert any(c["column_names"] == ["idempotency_key"] for c in inspector.get_unique_constraints("jobs"))
    assert any(i["name"] == "ix_jobs_state_created_at" for i in inspector.get_indexes("jobs"))
    with engine.begin() as conn:
        conn.execute(jobs.insert().values(**job_row()))
    command.upgrade(config, "head")
    with engine.connect() as conn:
        assert conn.execute(sa.select(jobs.c.id)).scalar_one() == "job-1"
        assert conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one() == "0001"
    command.check(config)


def test_downgrade_and_upgrade(migrated_db):
    config, engine = migrated_db
    command.downgrade(config, "base")
    assert not {"jobs", "job_history"} & set(sa.inspect(engine).get_table_names())
    command.upgrade(config, "head")
    assert {"jobs", "job_history"} <= set(sa.inspect(engine).get_table_names())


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
