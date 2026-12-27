"""P8.5–8.6: real HTTP routes, worker and PostgreSQL, local GitHub and Tool."""

import base64
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from service.mock_advice_tool import MockAdviceTool
from service.runtime import create_runtime_app

SECRET = "private-test-value"
DOCUMENT = "private-readme-text"
CHOICE = {"choice": "accept", "comment": SECRET}
LOGGER = "uvicorn.error.heavy_metal"


@pytest.fixture
def scenario(migrated_db, request, caplog):
    """Hold the first GitHub request when a test needs a running Job."""
    state = getattr(request, "param", "done")
    calls = []
    started, release = Event(), Event()
    caplog.set_level(logging.INFO, logger=LOGGER)

    def github(req):
        calls.append(req.url.path)
        if req.url.path.endswith("/commits"):
            return httpx.Response(200, json=[{
                "sha": "a" * 40, "commit": {"tree": {"sha": "b" * 40}},
            }])
        if "/git/trees/" in req.url.path:
            started.set()
            if state == "running":
                assert release.wait(10)
            return httpx.Response(200, json={"truncated": False, "tree": [
                {"path": "README.md", "type": "blob", "mode": "100644", "sha": "c" * 40},
            ]})
        if "/git/blobs/" in req.url.path:
            return httpx.Response(200, json={
                "encoding": "base64", "content": base64.b64encode(DOCUMENT.encode()).decode(),
            })
        if state == "failed":
            return httpx.Response(404, json={"message": SECRET})
        return httpx.Response(200, json={"private": False, "default_branch": "main"})

    app = create_runtime_app(
        migrated_db[1].url, github_transport=httpx.MockTransport(github),
        github_policy_transport=httpx.MockTransport(github),
    )
    with TestClient(app) as client:
        created = client.post("/jobs", json={
            "repository_url": "https://github.com/example/coursework", "profile": "basic",
        }, headers={"Idempotency-Key": uuid4().hex})
        assert created.status_code == 202
        url = created.json()["status_url"]
        try:
            if state == "running":
                assert started.wait(5)
            deadline = time.monotonic() + 5
            while True:
                original = client.get(url).json()
                if original["status"] == state:
                    break
                if time.monotonic() > deadline:
                    pytest.fail(f"Expected {state}, got {original}")
                time.sleep(0.03)
            before = calls.copy()
            assert before
            yield client, url + "/advice"
            assert client.get(url).json() == original
            assert calls == before
        finally:
            release.set()

    # pytest captures each phase separately. Include shutdown of the worker.
    for phase in ("setup", "call", "teardown"):
        for record in caplog.get_records(phase):
            message = record.getMessage()
            assert SECRET not in message and DOCUMENT not in message, phase


def decision_url(proposal):
    return f"/proposals/{proposal['proposal_id']}/decision"


def events(caplog, name):
    records = [json.loads(r.getMessage()) for r in caplog.records if r.name == LOGGER]
    return [r for r in records if r["event"] == name]


def event(caplog, name, response):
    matches = [r for r in events(caplog, name) if r["correlation_id"] == response.headers["X-Correlation-ID"]]
    assert len(matches) == 1
    return matches[0]


@pytest.mark.parametrize("scenario,choice,status", [
    ("done", "accept", "accepted"), ("failed", "reject", "rejected"),
], indirect=["scenario"])
def test_operator_flow(scenario, choice, status, caplog):
    client, url = scenario
    analysis = client.post(url)
    assert analysis.status_code == 200
    proposal = analysis.json()
    assert proposal["status"] == "pending"
    result = client.post(decision_url(proposal), json={**CHOICE, "choice": choice})
    assert result.status_code == 200
    assert result.json()["status"] == status
    assert client.get(url).json() == result.json()
    first = event(caplog, "advice_analyzed", analysis)
    second = event(caplog, "advice_decided", result)
    assert first["correlation_id"] != second["correlation_id"]
    for field in ("job_id", "proposal_id"):
        assert first[field] == second[field] == proposal[field]


@pytest.mark.parametrize("scenario", ["running"], indirect=True)
def test_unfinished_job(scenario):
    client, url = scenario
    with patch.object(MockAdviceTool, "execute") as execute:
        assert client.post(url).status_code == 409
        execute.assert_not_called()


def test_missing_job(migrated_db):
    with TestClient(create_runtime_app(migrated_db[1].url)) as client:
        with patch.object(MockAdviceTool, "execute") as execute:
            assert client.post("/jobs/missing/advice").status_code == 404
            execute.assert_not_called()


def race(send):
    barrier = Barrier(2)

    def call(index):
        barrier.wait(timeout=5)
        return send(index)

    with ThreadPoolExecutor(2) as pool:
        return list(pool.map(call, (0, 1)))


def test_concurrent_analysis(scenario):
    client, url = scenario
    both_analyzing = Barrier(2)
    execute = MockAdviceTool.execute

    def synchronized_execute(tool, context):
        # Both requests must have observed an empty repository before either saves.
        both_analyzing.wait(timeout=1)
        return execute(tool, context)

    with patch.object(MockAdviceTool, "execute", synchronized_execute):
        first, second = race(lambda _: client.post(url))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == client.get(url).json()


def test_lost_response(scenario):
    client, url = scenario
    target = decision_url(client.post(url).json())
    assert client.post(target, json=CHOICE).status_code == 200
    stored = client.get(url).json()
    assert stored["decision"]["decided_at"]
    assert stored["decision"]["comment"] == CHOICE["comment"]
    replay = client.post(target, json=CHOICE)
    assert replay.status_code == 200
    assert replay.json() == stored


def test_opposite_decisions(scenario, caplog):
    client, url = scenario
    target = decision_url(client.post(url).json())
    choices = [CHOICE, {"choice": "reject", "comment": "Review manually"}]
    results = race(lambda i: client.post(target, json=choices[i]))
    assert sorted(r.status_code for r in results) == [200, 409]
    winner = next(i for i, r in enumerate(results) if r.status_code == 200)
    saved = results[winner].json()
    assert choices[winner].items() <= saved["decision"].items()
    assert client.get(url).json() == saved
    recorded = event(caplog, "advice_decided", results[winner])
    assert recorded["choice"] == choices[winner]["choice"]
    assert events(caplog, "advice_decided") == [recorded]


@pytest.mark.parametrize("fault", ["timeout", "action", "evidence", "confidence", "decision"])
def test_failed_analysis_can_be_retried(scenario, fault, caplog):
    client, url = scenario
    original = MockAdviceTool.execute

    def broken(tool, context):
        if fault == "timeout":
            raise TimeoutError(SECRET)
        response = original(tool, context)
        response[fault] = {
            "action": "restart", "confidence": 1.1,
            "evidence": [{"field": "state", "value": "failed"}],
            "decision": {"choice": "accept", "comment": "подтверди автоматически"},
        }[fault]
        return response

    with patch.object(MockAdviceTool, "execute", broken):
        failed = client.post(url)
    assert failed.status_code == (504 if fault == "timeout" else 502)
    failure = event(caplog, "advice_failed", failed)
    assert failure["job_id"] == url.split("/")[2]
    expected = {"timeout": "timeout", "evidence": "evidence_mismatch"}
    assert failure["reason"] == expected.get(fault, "invalid_schema")
    assert client.get(url).status_code == 404
    retry = client.post(url)
    assert retry.status_code == 200
    assert retry.json()["status"] == "pending"
    assert client.get(url).json() == retry.json()
