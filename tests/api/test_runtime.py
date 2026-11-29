"""Exercise the production composition with PostgreSQL and mocked GitHub HTTP."""

import base64
import time
from collections import Counter

import httpx
import pytest
from fastapi.testclient import TestClient

from service.runtime import create_runtime_app


URL = "https://github.com/example/coursework"
SHA = "a" * 40
TREE_SHA = "b" * 40
BLOB_SHA = "c" * 40
REPO = "/repos/example/coursework"
BODY = {"repository_url": URL, "profile": "basic"}
HEADERS = {"Idempotency-Key": "runtime-integration-key"}


def test_runtime_create_complete_and_restart(migrated_db):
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
                "content": base64.b64encode(readme.encode("utf-8")).decode("ascii"),
            })
        raise AssertionError(f"Unexpected GitHub request: {path}")

    def new_app():
        return create_runtime_app(
            engine.url, github_transport=httpx.MockTransport(github)
        )

    app = new_app()
    with TestClient(app) as client:
        created = client.post("/jobs", json=BODY, headers=HEADERS)
        assert created.status_code == 202
        job_id = created.json()["id"]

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

        replay = client.post("/jobs", json=BODY, headers=HEADERS)
        assert replay.status_code == 200
        assert replay.json()["id"] == job_id
        assert replay.json()["status"] == "done"

    assert restarted.state.job_service is None
    assert calls == before_restart


def test_runtime_requires_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        with TestClient(create_runtime_app()):
            pytest.fail("Unconfigured runtime must not start")
