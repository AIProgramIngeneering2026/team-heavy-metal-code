import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from service.postgres_repository import PostgresJobRepository


ROOT = Path(__file__).resolve().parents[1]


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

@pytest.fixture
def repository(migrated_db):
    _, engine = migrated_db
    return PostgresJobRepository(engine)