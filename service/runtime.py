"""Composition root for the runnable repository-checking service."""

from contextlib import ExitStack, asynccontextmanager
import os

import httpx
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.engine import URL, make_url

from api.app import create_app
from application.job_service import RepositoryJobService
from application.worker import JobWorker
from core.dispatcher import Dispatcher
from core.profiles import register_basic_profile
from core.readme_sections import ReadmeSectionsTool
from core.registry import Registry
from core.required_files import RequiredFilesTool
from service.github import GitHub
from service.github_metadata import validate_metadata
from service.github_request_policy import GitHubRequestPolicy
from service.postgres_repository import PostgresJobRepository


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
            worker = JobWorker(repository, source, Dispatcher(registry))

            # start() restores interrupted jobs before accepting requests.
            worker.start()
            resources.callback(worker.stop)
            app.state.job_service = service
            try:
                yield
            finally:
                app.state.job_service = None
                # ExitStack stops the worker before closing the client and engine.

    return create_app(lifespan=lifespan)


app = create_runtime_app()
