"""Composition root for the runnable repository-checking service."""

import asyncio
from contextlib import ExitStack, asynccontextmanager
import logging
import os

import httpx
from fastapi import FastAPI, Request
from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError, TimeoutError as PoolTimeout
from sqlalchemy.engine import URL, Engine, make_url

from api.app import create_app
from api.errors import error_response
from application.advice_service import RepositoryAdviceService
from application.events import log_event
from application.job_service import RepositoryJobService
from application.worker import JobWorker
from core.dispatcher import Dispatcher
from core.profiles import register_basic_profile
from core.readme_sections import ReadmeSectionsTool
from core.registry import Registry
from core.required_files import RequiredFilesTool
from service.db_models import advice_decisions, advice_proposals, job_history, jobs
from service.github import GitHub
from service.github_metadata import validate_metadata
from service.github_request_policy import GitHubRequestPolicy
from service.mock_advice_tool import MockAdviceTool
from service.postgres_advice_repository import PostgresAdviceRepository
from service.postgres_repository import PostgresJobRepository


READINESS_TIMEOUT = 2.0


class _ReadOnlyStorage(RuntimeError):
    """The current transaction cannot accept a new Job."""


def _readiness_reason(error: Exception) -> str:
    if isinstance(error, _ReadOnlyStorage):
        return "read_only"
    if isinstance(error, (TimeoutError, PoolTimeout)):
        return "timeout"
    # Classify driver errors without exposing SQL, connection details or values.
    sqlstate = getattr(getattr(error, "orig", None), "sqlstate", None)
    if sqlstate in {"42703", "42P01"}:
        return "schema_mismatch"
    if sqlstate == "57014":
        return "query_canceled"
    return "database_error"


def _check_storage(engine: Engine) -> None:
    # Resolve the columns used by the repository without fetching user data.
    with engine.connect() as connection:
        connection.exec_driver_sql("SET LOCAL statement_timeout = '1s'")
        if connection.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "on":
            raise _ReadOnlyStorage
        connection.execute(select(jobs, job_history).select_from(jobs.join(job_history)).limit(0))
        connection.execute(select(advice_proposals, advice_decisions).select_from(
            advice_proposals.outerjoin(advice_decisions)
        ).limit(0))


def create_runtime_app(
    database_url: str | URL | None = None,
    *,
    github_transport: httpx.BaseTransport | None = None,
    github_policy_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Wire concrete dependencies; open and close them within lifespan."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        url = database_url if database_url is not None else os.getenv("DATABASE_URL")
        if not url:
            raise RuntimeError("DATABASE_URL must be configured")
        if make_url(url).drivername != "postgresql+psycopg":
            raise RuntimeError("DATABASE_URL must use postgresql+psycopg")

        with ExitStack() as resources:
            engine = create_engine(
                url, pool_pre_ping=True, connect_args={"connect_timeout": 5}
            )
            resources.callback(engine.dispose)
            client = resources.enter_context(
                httpx.Client(timeout=10.0, transport=github_transport)
            )
            repository = PostgresJobRepository(engine)
            source = GitHub(
                client,
                validate_metadata=validate_metadata,
                resolve_policy=GitHubRequestPolicy(
                    transport=github_policy_transport,
                ),
            )


            registry = Registry()
            registry.register(RequiredFilesTool())
            registry.register(ReadmeSectionsTool())
            register_basic_profile(registry)

            service = RepositoryJobService(repository)
            advice_service = RepositoryAdviceService(service, PostgresAdviceRepository(engine), MockAdviceTool())
            resources.callback(advice_service.close)
            worker = JobWorker(repository, source, Dispatcher(registry))

            # start() restores interrupted jobs before accepting requests.
            worker.start()
            resources.callback(worker.stop)
            app.state.engine = engine
            app.state.job_service = service
            app.state.advice_service = advice_service
            try:
                yield
            finally:
                app.state.engine = None
                app.state.job_service = None
                app.state.advice_service = None
                # ExitStack stops the worker before closing the client and engine.

    app = create_app(lifespan=lifespan)

    # Operational probes are separate from the public Job API contract.
    @app.get("/livez", include_in_schema=False)
    async def livez(request: Request):
        request.state.operation = "liveness"
        return {"status": "alive"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz(request: Request):
        request.state.operation = "readiness"
        try:
            await asyncio.wait_for(
                asyncio.to_thread(_check_storage, request.app.state.engine),
                timeout=READINESS_TIMEOUT,
            )
        except (SQLAlchemyError, TimeoutError, _ReadOnlyStorage) as exc:
            reason = _readiness_reason(exc)
            log_event(
                "readiness_failed",
                level=logging.WARNING,
                correlation_id=request.state.correlation_id,
                operation="readiness",
                reason=reason,
                error_type=type(exc).__name__,
                timeout=reason == "timeout",
            )
            return error_response(503, "not_ready", "Job storage is not ready.")
        return {"status": "ready"}

    return app


app = create_runtime_app()
