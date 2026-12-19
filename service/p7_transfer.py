"""Reproduce the transfer of one synthetic terminal Job from historical SQLite."""

import argparse
import os
from datetime import datetime, timezone
from pathlib import Path

import sqlalchemy as sa

from service.db_models import job_history, jobs

JOB_ID = "p7-sqlite-demo"


def seed(source):
    with source.begin() as conn:
        old = sa.MetaData()
        old.reflect(conn, only=["jobs", "job_history"])
        start = "2026-12-19T10:00:00+00:00"
        end = "2026-12-19T10:00:01+00:00"
        conn.execute(old.tables["jobs"].insert(), {
            "id": JOB_ID, "operation": "check_repository",
            "params": {"repository_url": "https://github.com/example/demo", "profile": "basic"},
            "idempotency_key": JOB_ID, "state": "failed",
            "error": {"code": "github_unavailable"},
            "created_at": start, "updated_at": end,
        })
        conn.execute(old.tables["job_history"].insert(), [
            {"job_id": JOB_ID, "sequence": 0, "from_state": None,
             "to_state": "created", "created_at": start},
            {"job_id": JOB_ID, "sequence": 1, "from_state": "created",
             "to_state": "failed", "created_at": end},
        ])


def read_demo(conn, jobs_table, history_table):
    row = conn.execute(sa.select(jobs_table).where(
        jobs_table.c.id == JOB_ID
    )).mappings().one()
    history = conn.execute(sa.select(history_table).where(
        history_table.c.job_id == JOB_ID
    ).order_by(history_table.c.sequence)).mappings()
    return dict(row), [dict(item) for item in history]


def validate_demo(row, events):
    """Reject an inconsistent synthetic Job before writing to PostgreSQL."""
    if (
        row["state"] != "failed"
        or row["commit_sha"] is not None
        or row["error"] != {"code": "github_unavailable"}
    ):
        raise ValueError("Unexpected demo Job")
    history = [
        (e["sequence"], e["from_state"], e["to_state"], e["created_at"])
        for e in events
    ]
    expected = [
        (0, None, "created", row["created_at"]),
        (1, "created", "failed", row["updated_at"]),
    ]
    if history != expected or row["created_at"] > row["updated_at"]:
        raise ValueError("Inconsistent demo history")


def transfer(source, target):
    if target.dialect.name != "postgresql":
        raise ValueError("Expected PostgreSQL")
    with source.connect() as conn:
        old = sa.MetaData()
        old.reflect(conn, only=["jobs", "job_history"])
        row, events = read_demo(conn, old.tables["jobs"], old.tables["job_history"])
    for record in [row, *events]:
        for key in ("created_at", "updated_at"):
            if key in record:
                value = datetime.fromisoformat(record[key])
                if value.tzinfo is None:
                    raise ValueError("Expected a timestamp with offset")
                record[key] = value.astimezone(timezone.utc)
    validate_demo(row, events)
    row["creation_correlation_id"] = None
    with target.begin() as conn:
        conn.execute(jobs.insert(), row)
        conn.execute(job_history.insert(), events)
        if read_demo(conn, jobs, job_history) != (row, events):
            raise ValueError("Transferred Job or history differs from SQLite")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["seed", "transfer"])
    parser.add_argument("database", type=Path)
    args = parser.parse_args(argv)
    path = args.database.resolve(strict=True)
    source = sa.create_engine(sa.URL.create("sqlite", database=str(path)))
    try:
        if args.action == "seed":
            seed(source)
        else:
            target = sa.create_engine(os.environ["DATABASE_URL"], hide_parameters=True)
            try:
                transfer(source, target)
            finally:
                target.dispose()
    finally:
        source.dispose()
    print(f"{args.action}: {JOB_ID}, history=2")


if __name__ == "__main__":
    main()
