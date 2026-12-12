import asyncio
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import monotonic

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
from service.github_request_policy import GitHubRequestPolicy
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


@pytest.mark.parametrize(("attempt_timeout", "total_timeout"), [(4, 1), (1, 4)])
def test_job_when_github_drips_response_body_cancels_active_request(attempt_timeout, total_timeout):
    stop = Event()
    body_started = Event()
    calls = []

    class FakeGitHub(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path.split("?")[0])
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if self.path == REPO:
                self.wfile.write(b'{"private":false,"default_branch":"main"}')
                return
            try:
                for _ in range(160):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    body_started.set()
                    if stop.wait(0.05):
                        return
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                return

    with ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            policy = GitHubRequestPolicy(
                attempt_timeout=attempt_timeout, total_timeout=total_timeout, max_attempts=1,
                transport=httpx.AsyncHTTPTransport(),
            )
            started = monotonic()
            with httpx.Client() as client:
                job = _process_job(GitHub(
                    client, base_url=f"http://127.0.0.1:{server.server_port}/api",
                    resolve_policy=policy,
                ))
            assert monotonic() - started < 3
            assert body_started.is_set()
            assert calls == [REPO, f"{REPO}/commits"]
            assert job.state is JobState.FAILED
            assert job.error["code"] == "github_unavailable"
            assert job.report is None
        finally:
            stop.set()
            server.shutdown()
            thread.join()


def test_job_when_two_resolve_requests_exceed_shared_budget_fails():
    calls = []
    completed = []
    responses = {
        REPO: METADATA,
        f"{REPO}/commits": [{"sha": SHA, "commit": {"tree": {"sha": TREE}}}],
    }

    async def fake(request):
        path = request.url.path
        calls.append(path)
        await asyncio.sleep(0.4)
        completed.append(path)
        return httpx.Response(200, json=responses[path])

    policy = GitHubRequestPolicy(
        attempt_timeout=1.5, total_timeout=0.65, transport=httpx.MockTransport(fake),
    )
    with httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"truncated": False, "tree": []}),
    )) as client:
        job = _process_job(GitHub(client, base_url=API, resolve_policy=policy))

    assert calls == [REPO, f"{REPO}/commits"]
    assert completed == [REPO]
    assert job.state is JobState.FAILED
    assert job.error["code"] == "github_unavailable"
    assert job.report is None


def test_job_when_metadata_get_always_times_out_fails_after_two_attempts():
    timeouts = []

    def fake(request):
        assert request.url.path == REPO
        timeouts.append(request.extensions["timeout"]["read"])
        raise httpx.ReadTimeout("Fake GitHub timed out", request=request)

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        policy = GitHubRequestPolicy(transport=httpx.MockTransport(fake))
        job = _process_job(GitHub(client, base_url=API, resolve_policy=policy))

    assert job.state is JobState.FAILED
    assert job.error["code"] == "github_unavailable"
    assert job.report is None
    assert timeouts == [3.0, 3.0]


@pytest.mark.parametrize("failure", ["timeout", "service-unavailable"])
def test_job_when_metadata_get_fails_temporarily_retries_and_finishes(failure):
    calls = []
    responses = {
        REPO: METADATA,
        f"{REPO}/commits": [{"sha": SHA, "commit": {"tree": {"sha": TREE}}}],
        f"{REPO}/git/trees/{TREE}": {"truncated": False, "tree": []},
    }

    def fake(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("Fake GitHub timed out", request=request)
            return httpx.Response(503)
        return httpx.Response(200, json=responses[request.url.path])

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        policy = GitHubRequestPolicy(transport=httpx.MockTransport(fake))
        job = _process_job(GitHub(client, base_url=API, resolve_policy=policy))

    assert job.state is JobState.DONE
    assert job.report["commit_sha"] == SHA
    assert calls == [REPO, REPO, f"{REPO}/commits", f"{REPO}/git/trees/{TREE}"]


@pytest.mark.parametrize(("status", "expected_calls", "error"), [
    (404, 1, "repository_not_found"),
    (429, 1, "github_rate_limited"),
    (503, 2, "github_unavailable"),
])
def test_job_when_failure_persists_respects_retry_limit(status, expected_calls, error):
    calls = []

    def fake(request):
        calls.append(request.url.path)
        return httpx.Response(status)

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        policy = GitHubRequestPolicy(transport=httpx.MockTransport(fake))
        job = _process_job(GitHub(client, base_url=API, resolve_policy=policy))

    assert job.state is JobState.FAILED
    assert job.error["code"] == error
    assert job.report is None
    assert calls == [REPO] * expected_calls
