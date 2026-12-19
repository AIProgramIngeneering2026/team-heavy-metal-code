"""PostgreSQL implementation of the Job repository."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from itertools import groupby

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection, Engine, RowMapping
from sqlalchemy.sql.elements import ColumnElement

from core.job import Job, JobState
from core.job_snapshot import JobSnapshot
from core.repository import CreateJobResult, RepositoryConflictError, StoredJob
from service.db_models import job_history, jobs


class PostgresJobRepository:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def _read_records(
        self,
        conn: Connection,
        condition: ColumnElement[bool],
    ) -> list[StoredJob]:
        statement = (
            sa.select(
                jobs,
                job_history.c.sequence,
                job_history.c.from_state,
                job_history.c.to_state,
                job_history.c.created_at.label("history_created_at"),
            )
            .select_from(
                jobs.outerjoin(
                    job_history,
                    jobs.c.id == job_history.c.job_id,
                )
            )
            .where(condition)
            .order_by(
                jobs.c.created_at,
                jobs.c.id,
                job_history.c.sequence,
            )
        )

        rows = conn.execute(statement).mappings().all()

        return [
            self._restore_record(list(group))
            for _, group in groupby(rows, key=lambda row: row["id"])
        ]

    @staticmethod
    def _restore_record(rows: list[RowMapping]) -> StoredJob:
        first = rows[0]

        if tuple(row["sequence"] for row in rows) != tuple(range(len(rows))):
            raise ValueError("Inconsistent stored Job history")

        history = tuple(
            (
                JobState(row["from_state"])
                if row["from_state"] is not None
                else None,
                JobState(row["to_state"]),
            )
            for row in rows
        )

        timestamps = tuple(
            row["history_created_at"].astimezone(timezone.utc)
            for row in rows
        )

        if (
            timestamps[0] != first["created_at"]
            or timestamps[-1] != first["updated_at"]
            or timestamps != tuple(sorted(timestamps))
        ):
            raise ValueError("Inconsistent stored Job timestamps")

        snapshot = JobSnapshot(
            id=first["id"],
            operation=first["operation"],
            params=first["params"],
            idempotency_key=first["idempotency_key"],
            state=JobState(first["state"]),
            commit_sha=first["commit_sha"],
            report=first["report"],
            error=first["error"],
            history=history,
        )

        return StoredJob(snapshot.to_job(), timestamps, first["creation_correlation_id"])

    def _read_record(
        self,
        conn: Connection,
        job_id: str,
    ) -> StoredJob | None:
        records = self._read_records(conn, jobs.c.id == job_id)
        return records[0] if records else None

    def list_by_state(self, state: JobState) -> list[StoredJob]:
        with self._engine.connect() as conn:
            return self._read_records(conn, jobs.c.state == state.value)

    def get(self, job_id: str) -> StoredJob | None:
        with self._engine.connect() as conn:
            return self._read_record(conn, job_id)

    def create_if_absent(
        self, job: Job, *, creation_correlation_id: str | None = None,
    ) -> CreateJobResult:
        snapshot = JobSnapshot.from_job(job)
        snapshot.to_job()

        if snapshot.state is not JobState.CREATED:
            raise ValueError("Only a created Job can be inserted")

        with self._engine.begin() as conn:
            now = datetime.now(timezone.utc)

            statement = (
                insert(jobs)
                .values(
                    id=snapshot.id,
                    operation=snapshot.operation,
                    params=snapshot.params,
                    idempotency_key=snapshot.idempotency_key,
                    creation_correlation_id=creation_correlation_id,
                    state=snapshot.state.value,
                    commit_sha=snapshot.commit_sha,
                    report=snapshot.report,
                    error=snapshot.error,
                    created_at=now,
                    updated_at=now,
                )
                .on_conflict_do_nothing()
                .returning(jobs.c.id)
            )

            inserted_id = conn.execute(statement).scalar_one_or_none()

            if inserted_id is not None:
                conn.execute(
                    job_history.insert().values(
                        job_id=inserted_id,
                        sequence=0,
                        from_state=None,
                        to_state=JobState.CREATED.value,
                        created_at=now,
                    )
                )

                record = self._read_record(conn, inserted_id)
                if record is None:
                    raise RuntimeError("Inserted Job could not be read")

                return CreateJobResult(record, True)

            if snapshot.idempotency_key is not None:
                existing_id = conn.execute(
                    sa.select(jobs.c.id).where(
                        jobs.c.idempotency_key == snapshot.idempotency_key
                    )
                ).scalar_one_or_none()

                if existing_id is not None:
                    record = self._read_record(conn, existing_id)
                    if record is None:
                        raise RuntimeError("Existing Job could not be read")

                    return CreateJobResult(record, False)

            raise RepositoryConflictError("Job ID already exists")

    def save(self, job: Job, *, expected_state: JobState) -> StoredJob:
        snapshot = JobSnapshot.from_job(job)
        snapshot.to_job()

        with self._engine.begin() as conn:
            locked_id = conn.execute(
                sa.select(jobs.c.id)
                .where(jobs.c.id == snapshot.id)
                .with_for_update()
            ).scalar_one_or_none()

            if locked_id is None:
                raise KeyError(snapshot.id)

            stored = self._read_record(conn, snapshot.id)
            if stored is None:
                raise RuntimeError("Locked Job could not be read")

            old = JobSnapshot.from_job(stored.job)

            if old.state is not expected_state:
                raise RepositoryConflictError("Stored Job state has changed")

            if (
                snapshot.history[:-1] != old.history
                or snapshot.operation != old.operation
                or snapshot.params != old.params
                or snapshot.idempotency_key != old.idempotency_key
                or (
                    old.commit_sha is not None
                    and snapshot.commit_sha != old.commit_sha
                )
            ):
                raise RepositoryConflictError("Stored Job data cannot be rewritten")

            now = max(stored.updated_at, datetime.now(timezone.utc))

            conn.execute(
                jobs.update()
                .where(jobs.c.id == snapshot.id)
                .values(
                    state=snapshot.state.value,
                    commit_sha=snapshot.commit_sha,
                    report=snapshot.report,
                    error=snapshot.error,
                    updated_at=now,
                )
            )

            from_state, to_state = snapshot.history[-1]

            conn.execute(
                job_history.insert().values(
                    job_id=snapshot.id,
                    sequence=len(snapshot.history) - 1,
                    from_state=from_state.value,
                    to_state=to_state.value,
                    created_at=now,
                )
            )

            record = self._read_record(conn, snapshot.id)
            if record is None:
                raise RuntimeError("Updated Job could not be read")

            return record

    @contextmanager
    def claim_created(self, job_id: str) -> Iterator[StoredJob | None]:
        with self._engine.begin() as conn:
            acquired = conn.execute(
                sa.text(
                    "SELECT pg_try_advisory_xact_lock("
                    "hashtextextended(:lock_name, 0))"
                ),
                {"lock_name": f"job-claim:{job_id}"},
            ).scalar_one()

            if not acquired:
                yield None
                return

            record = self._read_record(conn, job_id)

            if record is None or record.job.state is not JobState.CREATED:
                yield None
                return

            yield record
