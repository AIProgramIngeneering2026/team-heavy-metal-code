"""Exercise the production composition with PostgreSQL and mocked GitHub HTTP."""

import base64
import json
import logging
import time
from collections import Counter

import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from api.app import create_app
from application.job_service import RepositoryJobService
from service.db_models import jobs
from service.postgres_repository import PostgresJobRepository
from service.runtime import create_runtime_app


URL = "https://github.com/example/coursework"
SHA = "a" * 40
TREE_SHA = "b" * 40
BLOB_SHA = "c" * 40
REPO = "/repos/example/coursework"
BODY = {"repository_url": URL, "profile": "basic"}
HEADERS = {"Idempotency-Key": "runtime-integration-key"}
class AsyncFakeGitHubTransport(httpx.AsyncBaseTransport):
    def __init__(self, handler):
        self.handler = handler

    async def handle_async_request(self, request):
        return self.handler(request)


def test_runtime_create_complete_and_restart(migrated_db, caplog):
    _, engine = migrated_db
    calls = Counter()
    secret = "test-secret-must-stay-out-of-the-journal"
    caplog.set_level(logging.INFO, logger="uvicorn.error.heavy_metal")
    readme = (
        "# Описание проекта\n\nExample\n\n"
        "## Запуск\n\nRun\n\n"
        "## Тестирование\n\nTest\n"
    )

    def github(request):
        path = request.url.path
        calls[path] += 1
        if path == REPO:
            return httpx.Response(200, json={"private": False, "default_branch": "main"})
        if path == f"{REPO}/commits":
            assert request.url.params["sha"] == "main"
            return httpx.Response(200, json=[
                {"sha": SHA, "commit": {"tree": {"sha": TREE_SHA}}}
            ])
        if path == f"{REPO}/git/trees/{TREE_SHA}":
            assert request.url.params["recursive"] == "1"
            return httpx.Response(200, json={"truncated": False, "tree": [
                {"path": "README.md", "type": "blob", "mode": "100644", "sha": BLOB_SHA},
                {"path": "CONTRIBUTING.md", "type": "blob", "mode": "100644"},
            ]})
        if path == f"{REPO}/git/blobs/{BLOB_SHA}":
            return httpx.Response(200, json={
                "encoding": "base64",
                "content": base64.b64encode((readme + secret).encode("utf-8")).decode("ascii"),
            })
        raise AssertionError(f"Unexpected GitHub request: {path}")

    def new_app():
        return create_runtime_app(
            engine.url,
            github_transport=httpx.MockTransport(github),
            github_policy_transport=AsyncFakeGitHubTransport(github),
        )

    app = new_app()
    with TestClient(app) as client:
        headers = {"Idempotency-Key": secret, "X-Correlation-ID": secret}
        created = client.post("/jobs", json=BODY, headers=headers)
        assert created.status_code == 202
        reference = created.json()
        assert reference["status"] == "created"
        job_id = reference["id"]
        assert reference["status_url"] == f"/jobs/{job_id}"

        deadline = time.monotonic() + 10
        while True:
            response = client.get(f"/jobs/{job_id}")
            assert response.status_code == 200
            completed = response.json()
            if completed["status"] in {"done", "failed"}:
                break
            if time.monotonic() >= deadline:
                pytest.fail("Job did not reach a terminal state")
            time.sleep(0.05)

        assert completed["status"] == "done", completed
        assert completed["report"]["job_id"] == job_id
        assert completed["report"]["repository_url"] == URL
        assert completed["report"]["commit_sha"] == SHA
        assert completed["report"]["requirements_met"] is True
        assert len(completed["report"]["checks"]) == 5

    assert app.state.job_service is None
    assert sum(calls.values()) == 4
    before_restart = calls.copy()

    restarted = new_app()
    with TestClient(restarted) as client:
        stored = client.get(f"/jobs/{job_id}")
        assert stored.status_code == 200
        assert stored.json() == completed

        replay = client.post("/jobs", json=BODY, headers=headers)
        assert replay.status_code == 200
        assert replay.json() == {
            **{field: completed[field] for field in ("id", "status", "created_at", "updated_at")},
            "status_url": reference["status_url"],
        }

    assert restarted.state.job_service is None
    assert calls == before_restart
    creation_id = created.headers["X-Correlation-ID"]
    read_id = stored.headers["X-Correlation-ID"]
    replay_id = replay.headers["X-Correlation-ID"]
    assert len({creation_id, read_id, replay_id, secret}) == 4
    records = [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == "uvicorn.error.heavy_metal"
    ]
    assert records
    assert all(event["job_id"] == job_id for event in records)
    background_ids = {
        event["correlation_id"] for event in records if event["event"] == "job_processing"
    }
    assert background_ids == {creation_id}
    http_events = {event["correlation_id"]: event for event in records if event["event"] == "http_request"}
    assert http_events[creation_id]["operation"] == "create_job"
    assert http_events[read_id]["operation"] == "get_job"
    assert http_events[replay_id]["status"] == 200
    assert secret not in caplog.text
    with engine.connect() as connection:
        assert connection.execute(sa.select(jobs.c.id, jobs.c.creation_correlation_id)).one() == (
            job_id, creation_id,
        )


@pytest.mark.parametrize(
    ("method", "path", "payload", "status", "code", "field"),
    [
        pytest.param(
            "GET", "/jobs/missing", None, 404, "job_not_found", "job_id",
            id="missing-job",
        ),
        pytest.param(
            "POST", "/jobs", BODY | {"repository_url": "https://github.com/example/other"},
            409, "idempotency_key_conflict", "Idempotency-Key", id="idempotency-conflict",
        ),
        pytest.param(
            "POST", "/jobs", BODY | {"profile": "unsupported"},
            422, "validation_error", "profile", id="invalid-profile",
        ),
    ],
)
def test_api_returns_uniform_errors_with_postgres(
    migrated_db, method, path, payload, status, code, field,
):
    _, engine = migrated_db
    service = RepositoryJobService(PostgresJobRepository(engine))
    app = create_app(service)
    with TestClient(app) as client:
        created = client.post("/jobs", json=BODY, headers=HEADERS)
        assert created.status_code == 202
        job_id = created.json()["id"]

        response = client.request(method, path, json=payload, headers=HEADERS)

        assert response.status_code == status
        assert response.headers["content-type"] == "application/json"
        body = response.json()
        assert set(body) == {"error"}
        error = body["error"]
        assert set(error) == {"code", "message", "details"}
        assert error["code"] == code
        assert isinstance(error["message"], str) and error["message"]
        assert len(error["details"]) == 1
        detail, = error["details"]
        assert set(detail) == {"field", "issue"}
        assert detail["field"] == field
        assert isinstance(detail["issue"], str) and detail["issue"]

        replay = client.post("/jobs", json=BODY, headers=HEADERS)
        assert replay.status_code == 200
        assert replay.json() == created.json()

    with engine.connect() as connection:
        assert connection.execute(sa.select(jobs.c.id)).scalars().all() == [job_id]


def test_runtime_requires_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        with TestClient(create_runtime_app()):
            pytest.fail("Unconfigured runtime must not start")
            
def test_runtime_fails_when_github_metadata_is_invalid(migrated_db):
    _, engine = migrated_db
    calls = Counter()
    readme = (
        "# Описание проекта\n\nExample\n\n"
        "## Запуск\n\nRun\n\n"
        "## Тестирование\n\nTest\n"
    )

    def github(request):
        path = request.url.path
        calls[path] += 1
        if path == REPO:
            return httpx.Response(200, json={"private": 0, "default_branch": "main"})
        if path == f"{REPO}/commits":
            assert request.url.params["sha"] == "main"
            return httpx.Response(200, json=[
                {"sha": SHA, "commit": {"tree": {"sha": TREE_SHA}}}
            ])
        if path == f"{REPO}/git/trees/{TREE_SHA}":
            assert request.url.params["recursive"] == "1"
            return httpx.Response(200, json={"truncated": False, "tree": [
                {"path": "README.md", "type": "blob", "mode": "100644", "sha": BLOB_SHA},
                {"path": "CONTRIBUTING.md", "type": "blob", "mode": "100644"},
            ]})
        if path == f"{REPO}/git/blobs/{BLOB_SHA}":
            return httpx.Response(200, json={
                "encoding": "base64",
                "content": base64.b64encode(readme.encode("utf-8")).decode("ascii"),
            })
        raise AssertionError(f"Unexpected GitHub request: {path}")

    app = create_runtime_app(
        engine.url,
        github_transport=httpx.MockTransport(github),
        github_policy_transport=AsyncFakeGitHubTransport(github),
    )

    with TestClient(app) as client:
        created = client.post("/jobs", json=BODY, headers=HEADERS)
        assert created.status_code == 202
        job_id = created.json()["id"]

        deadline = time.monotonic() + 10
        while True:
            response = client.get(f"/jobs/{job_id}")
            assert response.status_code == 200
            result = response.json()

            if result["status"] in {"done", "failed"}:
                break

            if time.monotonic() >= deadline:
                pytest.fail("Job did not reach a terminal state")

            time.sleep(0.05)

        assert result["status"] == "failed"
        assert result["failure"]["code"] == "github_unavailable"
        assert "report" not in result

    assert calls == Counter({REPO: 1})


def test_runtime_retries_temporary_github_failure(migrated_db):
    _, engine = migrated_db
    calls = Counter()

    readme = (
        "# Описание проекта\n\nExample\n\n"
        "## Запуск\n\nRun\n\n"
        "## Тестирование\n\nTest\n"
    )

    def github(request):
        path = request.url.path
        calls[path] += 1

        if path == REPO:
            if calls[path] == 1:
                return httpx.Response(503, request=request)
            return httpx.Response(
                200,
                json={"private": False, "default_branch": "main"},
                request=request,
            )

        if path == f"{REPO}/commits":
            return httpx.Response(
                200,
                json=[{"sha": SHA, "commit": {"tree": {"sha": TREE_SHA}}}],
                request=request,
            )

        if path == f"{REPO}/git/trees/{TREE_SHA}":
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [
                        {
                            "path": "README.md",
                            "type": "blob",
                            "mode": "100644",
                            "sha": BLOB_SHA,
                        }
                    ],
                },
                request=request,
            )

        if path == f"{REPO}/git/blobs/{BLOB_SHA}":
            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(
                        readme.encode("utf-8")
                    ).decode("ascii"),
                },
                request=request,
            )

        raise AssertionError(f"Unexpected GitHub request: {path}")

    app = create_runtime_app(
        engine.url,
        github_transport=httpx.MockTransport(github),
        github_policy_transport=AsyncFakeGitHubTransport(github),
    )

    with TestClient(app) as client:
        created = client.post("/jobs", json=BODY, headers=HEADERS)
        assert created.status_code == 202
        job_id = created.json()["id"]

        deadline = time.monotonic() + 10
        while True:
            response = client.get(f"/jobs/{job_id}")
            assert response.status_code == 200
            result = response.json()

            if result["status"] in {"done", "failed"}:
                break

            if time.monotonic() >= deadline:
                pytest.fail("Job did not reach a terminal state")

            time.sleep(0.05)

        assert result["status"] == "done", result
        assert result["report"]["commit_sha"] == SHA

    assert calls[REPO] == 2
    assert calls[f"{REPO}/commits"] == 1
    assert calls[f"{REPO}/git/trees/{TREE_SHA}"] == 1
    assert calls[f"{REPO}/git/blobs/{BLOB_SHA}"] == 1


