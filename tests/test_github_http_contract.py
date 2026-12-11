import base64

import httpx
import pytest

from application.job_service import RepositoryJobService
from application.worker import JobWorker
from core.dispatcher import Dispatcher
from core.job import JobState
from core.profiles import register_basic_profile
from core.readme_sections import ReadmeSectionsTool
from core.registry import Registry
from core.required_files import RequiredFilesTool
from service.github import GitHub
from service.memory_repository import InMemoryJobRepository

URL = "https://github.com/example/coursework"
API = "http://github-fake.test/api/"
REPO = "/api/repos/example/coursework"
SHA, TREE, BLOB = (letter * 40 for letter in "abc")
METADATA = {"private": False, "default_branch": "release/current"}


def _process_job(source):
    repository = InMemoryJobRepository()
    service = RepositoryJobService(repository)
    registry = Registry()
    registry.register(RequiredFilesTool())
    registry.register(ReadmeSectionsTool())
    register_basic_profile(registry)
    worker = JobWorker(repository, source, Dispatcher(registry))
    job = service.create_job(
        repository_url=URL, profile="basic", idempotency_key="p6-http-contract",
    ).job
    assert worker.process_job(job.id)
    return service.get_job(job.id)


@pytest.mark.parametrize("content_type", [
    "Application/JSON; charset=utf-8",
    "application/vnd.github+json",
])
def test_job_when_github_api_address_is_replaced_returns_expected_report(content_type):
    readme = "# Описание проекта\n\n## Запуск\n\n## Тестирование\n"
    expected_calls = [
        REPO, f"{REPO}/commits", f"{REPO}/git/trees/{TREE}", f"{REPO}/git/blobs/{BLOB}",
    ]
    responses = {
        REPO: METADATA,
        f"{REPO}/commits": [{"sha": SHA, "commit": {"tree": {"sha": TREE}}}],
        f"{REPO}/git/trees/{TREE}": {"truncated": False, "tree": [
            {"path": "README.md", "type": "blob", "mode": "100644", "sha": BLOB},
            {"path": "CONTRIBUTING.md", "type": "blob"},
        ]},
        f"{REPO}/git/blobs/{BLOB}": {
            "encoding": "base64", "content": base64.b64encode(readme.encode()).decode("ascii"),
        },
    }
    calls = []

    def fake(request):
        assert request.method == "GET"
        assert request.url.scheme == "http" and request.url.host == "github-fake.test"
        calls.append(request.url.path)
        if request.url.path == f"{REPO}/commits":
            assert dict(request.url.params) == {"sha": "release/current", "per_page": "1"}
        return httpx.Response(
            200, json=responses[request.url.path], headers={"Content-Type": content_type},
        )

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        job = _process_job(GitHub(client, base_url=API))

    assert job.state is JobState.DONE, job.error
    assert job.error is None
    assert job.report["repository_url"] == URL
    assert job.report["commit_sha"] == SHA
    assert job.report["compliant"] is True
    assert len(job.report["results"]) == 5
    assert calls == expected_calls


@pytest.mark.parametrize(("status", "headers"), [
    pytest.param(200, {"Content-Type": "text/html"}, id="wrong-content-type"),
    pytest.param(200, {}, id="missing-content-type"),
    pytest.param(201, {"Content-Type": "application/json"}, id="unexpected-status"),
])
def test_job_when_readable_json_has_invalid_http_contract_fails_without_report(status, headers):
    calls = []

    def fake(request):
        calls.append(request.url.path)
        response = httpx.Response(
            status, headers=headers, content=b'{"private": false, "default_branch": "main"}',
        )
        assert response.json() == {"private": False, "default_branch": "main"}
        return response

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        job = _process_job(GitHub(client, base_url=API))

    assert job.state is JobState.FAILED
    assert job.error["code"] == "github_unavailable"
    assert job.report is None
    assert calls == [REPO]


def test_resolve_when_hooks_are_injected_shares_one_get_callable_per_resolution():
    events = []

    def factory(client):
        events.append("new-scope")

        def get(url, *, params):
            events.append(httpx.URL(url).path)
            return client.get(url, params=params)

        return get

    def validate(metadata):
        assert metadata == METADATA
        events.append("validate")

    def fake(request):
        if request.url.path == REPO:
            return httpx.Response(200, json=METADATA)
        assert request.url.path == f"{REPO}/commits"
        return httpx.Response(200, json=[{"sha": SHA, "commit": {"tree": {"sha": TREE}}}])

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        adapter = GitHub(
            client, base_url=API, resolve_get_factory=factory, validate_metadata=validate,
        )
        results = [adapter.resolve(URL), adapter.resolve(URL)]

    assert results == [("repos/example/coursework", SHA, TREE)] * 2
    assert events == ["new-scope", REPO, "validate", f"{REPO}/commits"] * 2
