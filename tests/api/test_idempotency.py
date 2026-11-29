from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from application.errors import SnapshotSourceError
from application.job_service import RepositoryJobService
from application.worker import JobWorker
from core.dispatcher import Dispatcher
from core.job import JobState
from core.profiles import register_basic_profile
from core.readme_sections import ReadmeSectionsTool
from core.registry import Registry
from core.required_files import RequiredFilesTool
from core.tool_contract import RepositorySnapshot
from service.postgres_repository import PostgresJobRepository

URL = "https://github.com/example/coursework"
OTHER_URL = "https://github.com/example/another"
SHA = "a" * 40
TREE_SHA = "b" * 40

BODY = {
    "repository_url": URL,
    "profile": "basic",
}

HEADERS = {"Idempotency-Key": "integration-key"}


class FakeSource:
    def __init__(self):
        self.resolve_calls = 0
        self.snapshot_calls = 0
        self.resolve_error = None
        self.on_snapshot = lambda: None

    def resolve(self, url):
        self.resolve_calls += 1

        if self.resolve_error is not None:
            raise self.resolve_error

        return "repos/example/coursework", SHA, TREE_SHA

    def snapshot(self, url, repo, sha, tree_sha):
        self.snapshot_calls += 1
        self.on_snapshot()

        return RepositorySnapshot(
            repository_url=url,
            commit_sha=sha,
            paths=("README.md", "CONTRIBUTING.md"),
            text_files={
                "README.md": (
                    "# Описание проекта\n\n"
                    "Example project\n\n"
                    "## Запуск\n\n"
                    "Run the application\n\n"
                    "## Тестирование\n\n"
                    "Run pytest\n"
                )
            },
        )


class CountingTool:
    """Count calls while preserving the real Tool implementation."""

    def __init__(self, tool, calls):
        self.name = tool.name
        self._tool = tool
        self._calls = calls

    def execute(self, call):
        self._calls[self.name] += 1
        return self._tool.execute(call)


@pytest.fixture
def components(migrated_db):
    _, engine = migrated_db

    repository = PostgresJobRepository(engine)
    service = RepositoryJobService(repository)
    source = FakeSource()
    calls = Counter()

    worker = JobWorker(
        repository,
        source,
        build_dispatcher(calls),
    )

    app = create_app(service)

    return engine, repository, service, source, calls, worker, app


def count_jobs(repository):
    return sum(
        len(repository.list_by_state(state))
        for state in JobState
    )


def post_job(client, body=None):
    return client.post(
        "/jobs",
        json=BODY if body is None else body,
        headers=HEADERS,
    )


def test_n47_sequential_requests_create_one_job(components):
    engine, repository, _, source, calls, _, app = components

    with TestClient(app) as client:
        first = post_job(client)
        repeated = post_job(client)

    assert first.status_code == 202
    assert repeated.status_code == 200
    assert repeated.json() == first.json()

    job_id = first.json()["id"]

    assert count_jobs(repository) == 1
    assert repository.get(job_id).job.state is JobState.CREATED
    assert source.resolve_calls == 0
    assert not calls

    # A new application service reads the same persistent key.
    restored_repository = PostgresJobRepository(engine)
    restored_service = RepositoryJobService(restored_repository)

    with TestClient(create_app(restored_service)) as client:
        repeated_after_recreation = post_job(client)

    assert repeated_after_recreation.status_code == 200
    assert repeated_after_recreation.json() == first.json()
    assert count_jobs(restored_repository) == 1


def test_n47_concurrent_requests_create_one_job(components):
    _, repository, _, _, calls, _, app = components

    barrier = Barrier(2)

    def send():
        with TestClient(app) as client:
            barrier.wait(timeout=5)
            return post_job(client)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_future = executor.submit(send)
        second_future = executor.submit(send)

        first = first_future.result(timeout=15)
        second = second_future.result(timeout=15)

    assert sorted([
        first.status_code,
        second.status_code,
    ]) == [200, 202]

    assert first.json() == second.json()
    assert count_jobs(repository) == 1
    assert not calls


def test_n48_repeated_requests_do_not_execute_tools_twice(
        components,
):
    _, repository, _, source, calls, worker, app = components

    entered = Event()
    release = Event()

    def pause_snapshot():
        entered.set()

        if not release.wait(timeout=5):
            raise RuntimeError("Test synchronization timeout")

    source.on_snapshot = pause_snapshot

    with TestClient(app) as client:
        first = post_job(client)

        assert first.status_code == 202
        job_id = first.json()["id"]

        with ThreadPoolExecutor(max_workers=2) as executor:
            execution = executor.submit(
                worker.process_job, job_id
            )

            try:
                assert entered.wait(timeout=5)

                status = client.get(f"/jobs/{job_id}")

                assert status.status_code == 200
                assert status.json()["status"] == "running"
                assert repository.get(job_id).job.commit_sha == SHA

                repeated = post_job(client)

                assert repeated.status_code == 200
                assert repeated.json()["id"] == job_id

                competing_worker = executor.submit(
                    worker.process_job, job_id
                )
                assert competing_worker.result(timeout=5) is False

            finally:
                release.set()

            assert execution.result(timeout=10) is True

        completed = client.get(f"/jobs/{job_id}")

        assert completed.status_code == 200
        assert completed.json()["status"] == "done"
        assert completed.json()["report"]["commit_sha"] == SHA
        assert len(completed.json()["report"]["checks"]) == 5

        repeated_done = post_job(client)

        assert repeated_done.status_code == 200
        assert repeated_done.json()["id"] == job_id
        assert repeated_done.json()["status"] == "done"

        assert worker.process_next() is False
        assert client.get(f"/jobs/{job_id}").json() == completed.json()

    assert count_jobs(repository) == 1
    assert source.resolve_calls == 1
    assert source.snapshot_calls == 1

    assert calls == {
        "required_files": 1,
        "readme_sections": 1,
    }


@pytest.mark.parametrize("complete_first", [False, True])
def test_n49_changed_body_conflicts_without_modifying_job(
        components, complete_first,
):
    _, repository, service, _, _, worker, app = components

    with TestClient(app) as client:
        first = post_job(client)

        assert first.status_code == 202
        job_id = first.json()["id"]

        if complete_first:
            assert worker.process_job(job_id) is True

        before = service.get_job(job_id)
        stored_before = repository.get(job_id)

        conflict = post_job(
            client,
            BODY | {"repository_url": OTHER_URL},
        )

        assert conflict.status_code == 409

        error = conflict.json()["error"]

        assert error["code"] == "idempotency_key_conflict"
        assert set(error) == {"code", "message", "details"}

        assert service.get_job(job_id) == before

        stored_after = repository.get(job_id)

        assert stored_after.job.params == stored_before.job.params
        assert stored_after.job.history == stored_before.job.history
        assert (
                stored_after.history_timestamps
                == stored_before.history_timestamps
        )

        assert count_jobs(repository) == 1


def test_n49_concurrent_different_bodies_do_not_overwrite_job(
        components,
):
    _, repository, _, _, calls, _, app = components

    barrier = Barrier(2)

    def send(url):
        with TestClient(app) as client:
            barrier.wait(timeout=5)
            return post_job(
                client,
                BODY | {"repository_url": url},
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_future = executor.submit(send, URL)
        second_future = executor.submit(send, OTHER_URL)

        results = [
            (URL, first_future.result(timeout=15)),
            (OTHER_URL, second_future.result(timeout=15)),
        ]

    assert sorted(
        response.status_code for _, response in results
    ) == [202, 409]

    winning_url, accepted = next(
        (url, response)
        for url, response in results
        if response.status_code == 202
    )

    rejected = next(
        response
        for _, response in results
        if response.status_code == 409
    )

    assert rejected.json()["error"]["code"] == (
        "idempotency_key_conflict"
    )

    stored = repository.get(accepted.json()["id"])

    assert stored.job.params["repository_url"] == winning_url
    assert stored.job.state is JobState.CREATED
    assert count_jobs(repository) == 1
    assert not calls


def test_n48_repeated_failed_job_is_not_restarted(components):
    _, repository, _, source, calls, worker, app = components

    source.resolve_error = SnapshotSourceError(
        "repository_not_found",
        "Repository not found",
    )

    with TestClient(app) as client:
        first = post_job(client)

        assert first.status_code == 202
        job_id = first.json()["id"]

        assert worker.process_job(job_id) is True

        failed = client.get(f"/jobs/{job_id}")

        assert failed.status_code == 200
        assert failed.json()["status"] == "failed"
        assert failed.json()["failure"]["code"] == "repository_not_found"

        repeated = post_job(client)

        assert repeated.status_code == 200
        assert repeated.json()["id"] == job_id
        assert repeated.json()["status"] == "failed"

        assert worker.process_next() is False
        assert client.get(f"/jobs/{job_id}").json() == failed.json()

    assert count_jobs(repository) == 1
    assert source.resolve_calls == 1
    assert source.snapshot_calls == 0
    assert not calls


def test_worker_start_recovers_persisted_jobs(components):
    engine, repository, service, source, calls, worker, app = components

    def create(key):
        return service.create_job(
            repository_url=URL,
            profile="basic",
            idempotency_key=key,
        ).job.id

    queued_id = create("queued")
    interrupted_id = create("interrupted")
    done_id = create("completed")
    failed_id = create("failed")

    assert worker.process_job(done_id) is True

    interrupted = repository.get(interrupted_id).job
    interrupted.start(SHA)
    repository.save(
        interrupted,
        expected_state=JobState.CREATED,
    )

    failed = repository.get(failed_id).job
    failed.fail({
        "code": "repository_not_found",
        "message": "Repository not found",
    })
    repository.save(
        failed,
        expected_state=JobState.CREATED,
    )

    done_before = service.get_job(done_id)
    failed_before = service.get_job(failed_id)

    calls.clear()
    source.resolve_calls = 0
    source.snapshot_calls = 0

    restored_repository = PostgresJobRepository(engine)
    restored_service = RepositoryJobService(restored_repository)

    restored_worker = JobWorker(
        restored_repository,
        source,
        build_dispatcher(calls),
    )

    entered = Event()
    source.on_snapshot = entered.set

    restored_worker.start()

    try:
        assert entered.wait(timeout=5)
    finally:
        restored_worker.stop()

    recovered = restored_service.get_job(interrupted_id)

    assert recovered.state is JobState.FAILED
    assert recovered.error["code"] == "interrupted"

    assert restored_service.get_job(queued_id).state is JobState.DONE
    assert restored_service.get_job(done_id) == done_before
    assert restored_service.get_job(failed_id) == failed_before

    assert count_jobs(restored_repository) == 4
    assert source.resolve_calls == 1
    assert source.snapshot_calls == 1
    assert calls == {
        "required_files": 1,
        "readme_sections": 1,
    }


def build_dispatcher(calls):
    registry = Registry()
    registry.register(CountingTool(RequiredFilesTool(), calls))
    registry.register(CountingTool(ReadmeSectionsTool(), calls))
    register_basic_profile(registry)

    return Dispatcher(registry)


def test_postgres_claim_prevents_concurrent_execution(
        components, monkeypatch,
):
    engine, repository, _, source, calls, worker, app = components

    with TestClient(app) as client:
        response = post_job(client)
        assert response.status_code == 202
        job_id = response.json()["id"]

    entered = Event()
    release = Event()

    original_resolve = source.resolve

    def paused_resolve(url):
        entered.set()

        if not release.wait(timeout=5):
            raise RuntimeError("Test synchronization timeout")

        return original_resolve(url)

    monkeypatch.setattr(source, "resolve", paused_resolve)

    second_worker = JobWorker(
        PostgresJobRepository(engine),
        source,
        build_dispatcher(calls),
    )

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(worker.process_job, job_id)

        try:
            assert entered.wait(timeout=5)
            assert repository.get(job_id).job.state is JobState.CREATED

            second = executor.submit(
                second_worker.process_job,
                job_id,
            )

            assert second.result(timeout=5) is False
        finally:
            release.set()

        assert first.result(timeout=10) is True

    assert repository.get(job_id).job.state is JobState.DONE
    assert count_jobs(repository) == 1
    assert source.resolve_calls == 1
    assert source.snapshot_calls == 1
    assert calls == {
        "required_files": 1,
        "readme_sections": 1,
    }

def test_running_worker_processes_new_http_job(components):
    _, repository, _, source, calls, worker, app = components

    entered = Event()
    release = Event()

    def pause_snapshot():
        entered.set()

        if not release.wait(timeout=5):
            raise RuntimeError("Test synchronization timeout")

    source.on_snapshot = pause_snapshot

    worker.start()

    try:
        with TestClient(app) as client:
            created = post_job(client)

            assert created.status_code == 202
            job_id = created.json()["id"]

            assert entered.wait(timeout=5)

            status = client.get(f"/jobs/{job_id}")

            assert status.status_code == 200
            assert status.json()["status"] == "running"
            assert repository.get(job_id).job.commit_sha == SHA
            assert not calls

    finally:
        release.set()
        worker.stop()

    with TestClient(app) as client:
        completed = client.get(f"/jobs/{job_id}")

        assert completed.status_code == 200
        assert completed.json()["status"] == "done"
        assert completed.json()["report"]["commit_sha"] == SHA

    assert count_jobs(repository) == 1
    assert source.resolve_calls == 1
    assert source.snapshot_calls == 1
    assert calls == {
        "required_files": 1,
        "readme_sections": 1,
    }


def test_invalid_job_id_does_not_cause_database_error(components):
    _, repository, _, _, _, _, app = components

    with TestClient(app) as client:
        response = client.get("/jobs/invalid%00id")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "job_not_found"
    assert count_jobs(repository) == 0
