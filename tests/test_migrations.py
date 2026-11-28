from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from service.db_models import job_history, jobs

ROOT = Path(__file__).resolve().parents[1]
NOW = "2026-11-28T12:00:00.000000+00:00"


@pytest.fixture
def migrated_db(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    url = sa.URL.create("sqlite", database=str(path))
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))
    assert not path.exists()
    command.upgrade(config, "head")
    engine = sa.create_engine(url)
    # SQLite needs FK enforcement explicitly enabled on every connection.
    @sa.event.listens_for(engine, "connect")
    def enable_foreign_keys(dbapi_connection, _):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    try:
        yield config, engine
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
