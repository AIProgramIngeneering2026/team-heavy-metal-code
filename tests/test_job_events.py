import json
import logging
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from application.events import logger as events_logger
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
from service.memory_repository import InMemoryJobRepository


@pytest.mark.parametrize("unavailable", [False, True], ids=["success", "repeated_503"])
def test_job_logs_processing_and_persisted_outcome(unavailable, caplog):
    repo_path = "/repos/example/coursework"
    sha, tree_sha = "a" * 40, "b" * 40
    secret = "artificial-secret-for-p7"
    calls = []

    def fake_github(request):
        path = request.url.path
        if unavailable:
            assert path == repo_path
            response = httpx.Response(503, json={"message": secret})
        else:
            payloads = {
                repo_path: {"private": False, "default_branch": "main"},
                f"{repo_path}/commits": [
                    {"sha": sha, "commit": {"tree": {"sha": tree_sha}}},
                ],
                f"{repo_path}/git/trees/{tree_sha}": {"truncated": False, "tree": []},
            }
            response = httpx.Response(200, json=payloads[path])
        calls.append((path, response.status_code))
        return response

    repository = InMemoryJobRepository()
    service = RepositoryJobService(repository)
    registry = Registry()
    registry.register(RequiredFilesTool())
    registry.register(ReadmeSectionsTool())
    register_basic_profile(registry)

    with httpx.Client(transport=httpx.MockTransport(fake_github)) as upstream:
        source = GitHub(
            upstream,
            validate_metadata=validate_metadata,
            resolve_policy=GitHubRequestPolicy(transport=httpx.MockTransport(fake_github)),
        )
        worker = JobWorker(repository, source, Dispatcher(registry))
        with TestClient(create_app(service)) as client, caplog.at_level(
            logging.INFO, logger=events_logger.name,
        ):
            created = client.post(
                "/jobs",
                json={
                    "repository_url": "https://github.com/example/coursework",
                    "profile": "basic",
                },
                headers={"Idempotency-Key": secret},
            )
            assert created.status_code == 202
            job_id = created.json()["id"]
            assert worker.process_job(job_id)
            fetched = client.get(f"/jobs/{job_id}")
            assert fetched.status_code == 200

    payload = fetched.json()
    job_events = [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == events_logger.name
    ]
    assert [event["event"] for event in job_events] == [
        "http_request", "job_processing", "job_finished", "http_request",
    ]
    started, finished = job_events[1:3]
    request_id = created.headers["X-Correlation-ID"]
    assert request_id != fetched.headers["X-Correlation-ID"]
    for event in (started, finished):
        assert event["job_id"] == job_id
        assert event["correlation_id"] == request_id
        assert event["operation"] == "check_repository"
        assert datetime.fromisoformat(event["time"]).utcoffset() == timedelta(0)
    assert started["outcome"] == "started"
    assert started["level"] == "INFO"
    assert finished["outcome"] == payload["status"]
    assert secret not in caplog.text

    if unavailable:
        assert calls == [(repo_path, 503), (repo_path, 503)]
        assert payload["status"] == "failed"
        assert payload["failure"]["code"] == "github_unavailable"
        assert payload.get("report") is None
        assert finished["level"] == "WARNING"
        assert finished["error_code"] == "github_unavailable"
    else:
        assert calls == [
            (repo_path, 200),
            (f"{repo_path}/commits", 200),
            (f"{repo_path}/git/trees/{tree_sha}", 200),
        ]
        assert payload["status"] == "done"
        assert payload["report"]["commit_sha"] == sha
        assert finished["level"] == "INFO"
        assert finished["error_code"] is None
