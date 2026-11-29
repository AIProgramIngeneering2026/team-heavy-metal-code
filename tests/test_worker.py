from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from application.errors import SnapshotSourceError
from application.job_service import RepositoryJobService
from application.worker import JobWorker
from core.dispatcher import Dispatcher
from core.errors import InvalidStateTransition
from core.job import Job, JobState
from core.registry import Registry
from core.repository import RepositoryConflictError
from core.tool_contract import (
    CheckResult,
    RepositorySnapshot,
    ToolError,
    ToolResult,
)
from service.memory_repository import InMemoryJobRepository


URL = "https://github.com/example/coursework"
SHA = "a" * 40
TREE_SHA = "b" * 40


class FakeSource:
    def __init__(self):
        self.resolve_calls = 0
        self.snapshot_calls = 0
        self.resolve_error = None
        self.snapshot_error = None
        self.on_resolve = lambda: None
        self.on_snapshot = lambda: None

        self.result = RepositorySnapshot(
            repository_url=URL,
            commit_sha=SHA,
            paths=("README.md", "CONTRIBUTING.md"),
            text_files={"README.md": "# Example"},
        )

    def resolve(self, url):
        self.resolve_calls += 1
        self.on_resolve()

        if self.resolve_error is not None:
            raise self.resolve_error

        return "repos/example/coursework", SHA, TREE_SHA

    def snapshot(self, url, repo, sha, tree_sha):
        self.snapshot_calls += 1
        self.on_snapshot()

        assert url == URL
        assert sha == SHA
        assert tree_sha == TREE_SHA

        if self.snapshot_error is not None:
            raise self.snapshot_error

        return self.result


class CountingTool:
    name = "probe"

    def __init__(self):
        self.calls = 0
        self.compliant = True
        self.error = None
        self.on_execute = lambda: None

    def execute(self, call):
        self.calls += 1
        self.on_execute()

        if isinstance(self.error, Exception):
            raise self.error

        if self.error is not None:
            return self.error

        return ToolResult(
            tool=self.name,
            results=[
                CheckResult(
                    check_name="probe",
                    status=self.compliant,
                    details="Check completed",
                )
            ],
        )


@pytest.fixture
def components():
    repository = InMemoryJobRepository()
    service = RepositoryJobService(repository)
    source = FakeSource()
    tool = CountingTool()

    registry = Registry()
    registry.register(tool)
    registry.register_profile("basic", [(tool.name, {})])

    dispatcher = Dispatcher(registry)
    worker = JobWorker(repository, source, dispatcher)

    return repository, service, source, tool, dispatcher, worker


def create_job(service, key="key-1"):
    return service.create_job(
        repository_url=URL,
        profile="basic",
        idempotency_key=key,
    ).job.id


def test_worker_persists_running_before_snapshot_and_tools(components, monkeypatch):
    repository, service, source, tool, dispatcher, worker = components
    job_id = create_job(service)

    observed = []
    delegated = []
    prepare = dispatcher.prepare_claimed
    complete = dispatcher.complete_started

    def prepare_spy(job, **kwargs):
        delegated.append(("prepare", job.id))
        return prepare(job, **kwargs)

    def complete_spy(job, resolved, **kwargs):
        delegated.append(("complete", job.id))
        return complete(job, resolved, **kwargs)

    monkeypatch.setattr(dispatcher, "prepare_claimed", prepare_spy)
    monkeypatch.setattr(dispatcher, "complete_started", complete_spy)

    def observe(stage):
        stored = repository.get(job_id).job
        observed.append(
            (stage, stored.state, stored.commit_sha)
        )

    source.on_resolve = lambda: observe("resolve")
    source.on_snapshot = lambda: observe("snapshot")
    tool.on_execute = lambda: observe("tool")

    assert worker.process_job(job_id) is True

    assert delegated == [("prepare", job_id), ("complete", job_id)]
    assert observed == [
        ("resolve", JobState.CREATED, None),
        ("snapshot", JobState.RUNNING, SHA),
        ("tool", JobState.RUNNING, SHA),
    ]

    stored = repository.get(job_id)

    assert stored.job.state is JobState.DONE
    assert stored.job.commit_sha == SHA
    assert stored.job.report["commit_sha"] == SHA
    assert stored.job.report["compliant"] is True
    assert stored.job.history == (
        (None, JobState.CREATED),
        (JobState.CREATED, JobState.RUNNING),
        (JobState.RUNNING, JobState.DONE),
    )
    assert len(stored.history_timestamps) == 3
    assert tool.calls == 1


def test_violations_produce_done_not_failed(components):
    repository, service, _, tool, _, worker = components
    tool.compliant = False

    job_id = create_job(service)

    assert worker.process_job(job_id) is True

    job = repository.get(job_id).job

    assert job.state is JobState.DONE
    assert job.report["compliant"] is False
    assert job.error is None


@pytest.mark.parametrize("phase", ["resolve", "snapshot"])
@pytest.mark.parametrize("code", [
    "repository_not_found",
    "github_access_denied",
    "github_rate_limited",
    "github_unavailable",
])
def test_source_failure_is_persisted(components, phase, code):
    repository, service, source, tool, _, worker = components
    job_id = create_job(service)

    setattr(
        source,
        f"{phase}_error",
        SnapshotSourceError(code, "Source failed"),
    )

    assert worker.process_job(job_id) is True

    job = repository.get(job_id).job

    assert job.state is JobState.FAILED
    assert job.report is None
    assert job.error == {
        "code": code,
        "message": "Source failed",
    }

    if phase == "resolve":
        assert job.commit_sha is None
        assert source.snapshot_calls == 0
        assert job.history == (
            (None, JobState.CREATED),
            (JobState.CREATED, JobState.FAILED),
        )
    else:
        assert job.commit_sha == SHA
        assert job.history == (
            (None, JobState.CREATED),
            (JobState.CREATED, JobState.RUNNING),
            (JobState.RUNNING, JobState.FAILED),
        )

    assert tool.calls == 0

@pytest.mark.parametrize("phase", ["resolve", "snapshot"])
def test_unexpected_source_failure_is_persisted_safely(components, phase):
    repository, service, source, tool, _, worker = components
    job_id = create_job(service)

    setattr(
        source,
        f"{phase}_error",
        RuntimeError("private internal information"),
    )

    assert worker.process_job(job_id) is True

    job = repository.get(job_id).job

    assert job.state is JobState.FAILED
    assert job.error["code"] == "github_unavailable"
    assert "private internal information" not in str(job.error)
    assert job.report is None
    assert tool.calls == 0

    if phase == "resolve":
        assert job.commit_sha is None
        assert source.snapshot_calls == 0
    else:
        assert job.commit_sha == SHA


@pytest.mark.parametrize("invalid_snapshot", [
    RepositorySnapshot(URL, "c" * 40, (), {}),
    RepositorySnapshot(
        "https://github.com/example/another",
        SHA,
        (),
        {},
    ),
    None,
])
def test_invalid_snapshot_does_not_execute_tools(
    components, invalid_snapshot,
):
    repository, service, source, tool, _, worker = components
    source.result = invalid_snapshot

    job_id = create_job(service)

    assert worker.process_job(job_id) is True

    job = repository.get(job_id).job

    assert job.state is JobState.FAILED
    assert job.commit_sha == SHA
    assert job.error["code"] == "snapshot_incomplete"
    assert job.report is None
    assert tool.calls == 0


def test_tool_exception_is_persisted_safely(components, caplog):
    repository, service, _, tool, _, worker = components
    tool.error = RuntimeError("private internal information")

    job_id = create_job(service)

    assert worker.process_job(job_id) is True

    job = repository.get(job_id).job

    assert job.state is JobState.FAILED
    assert job.error["code"] == "tool_execution_failed"
    assert "private internal information" not in str(job.error)
    assert job.report is None

    assert (
        f"Job {job_id}: Tool {tool.name} execution failed (RuntimeError)"
        in caplog.text
    )
    assert "private internal information" not in caplog.text


def test_tool_error_preserves_code(components):
    repository, service, _, tool, _, worker = components

    tool.error = ToolError(
        code="invalid_tool_parameters",
        message="Invalid parameters",
        details={"field": "required_paths"},
    )

    job_id = create_job(service)

    assert worker.process_job(job_id) is True

    job = repository.get(job_id).job

    assert job.state is JobState.FAILED
    assert job.error["code"] == "invalid_tool_parameters"
    assert job.report is None


def test_repeated_request_does_not_restart_done_job(components):
    repository, service, source, tool, _, worker = components
    job_id = create_job(service)

    assert worker.process_job(job_id) is True

    before = service.get_job(job_id)

    assert create_job(service) == job_id
    assert worker.process_job(job_id) is False
    assert worker.process_next() is False

    assert service.get_job(job_id) == before
    assert len(repository.list_by_state(JobState.DONE)) == 1
    assert source.resolve_calls == 1
    assert source.snapshot_calls == 1
    assert tool.calls == 1


def test_concurrent_processing_claims_job_only_once(components):
    repository, service, source, tool, _, worker = components
    job_id = create_job(service)

    entered = Event()
    release = Event()

    def pause_resolve():
        entered.set()

        if not release.wait(timeout=5):
            raise RuntimeError("Test synchronization timeout")

    source.on_resolve = pause_resolve

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(worker.process_job, job_id)

        try:
            assert entered.wait(timeout=5)
            assert repository.get(job_id).job.state is JobState.CREATED

            second = executor.submit(worker.process_job, job_id)

            assert second.result(timeout=5) is False
        finally:
            release.set()

        assert first.result(timeout=5) is True

    assert repository.get(job_id).job.state is JobState.DONE
    assert source.resolve_calls == 1
    assert source.snapshot_calls == 1
    assert tool.calls == 1


def test_recovery_only_fails_running_jobs(components):
    repository, service, source, tool, _, worker = components

    created_id = create_job(service, "created")
    running_id = create_job(service, "running")
    done_id = create_job(service, "done")
    failed_id = create_job(service, "failed")

    running = repository.get(running_id).job
    running.start(SHA)
    repository.save(running, expected_state=JobState.CREATED)

    done = repository.get(done_id).job
    done.start(SHA)
    repository.save(done, expected_state=JobState.CREATED)
    done.finish({"compliant": True})
    repository.save(done, expected_state=JobState.RUNNING)

    failed = repository.get(failed_id).job
    failed.fail({
        "code": "repository_not_found",
        "message": "Not found",
    })
    repository.save(failed, expected_state=JobState.CREATED)

    unchanged = {
        job_id: service.get_job(job_id)
        for job_id in (created_id, done_id, failed_id)
    }

    assert worker.recover_interrupted() == 1
    assert worker.recover_interrupted() == 0

    recovered = repository.get(running_id).job

    assert recovered.state is JobState.FAILED
    assert recovered.error["code"] == "interrupted"
    assert recovered.commit_sha == SHA
    assert recovered.report is None

    for job_id, view in unchanged.items():
        assert service.get_job(job_id) == view

    assert source.resolve_calls == 0
    assert tool.calls == 0


def test_background_worker_processes_saved_created_job(components):
    repository, service, _, tool, _, worker = components

    running_id = create_job(service, "interrupted")
    running = repository.get(running_id).job
    running.start(SHA)
    repository.save(running, expected_state=JobState.CREATED)

    queued_id = create_job(service, "queued")

    executed = Event()
    tool.on_execute = executed.set

    worker.start()

    try:
        assert executed.wait(timeout=5)
    finally:
        worker.stop()

    assert service.get_job(queued_id).state is JobState.DONE

    interrupted = service.get_job(running_id)

    assert interrupted.state is JobState.FAILED
    assert interrupted.error["code"] == "interrupted"
    assert tool.calls == 1


@pytest.mark.parametrize("failed_state", [
    JobState.CREATED,
    JobState.RUNNING,
])
def test_storage_failure_does_not_cause_duplicate_execution(
    components, monkeypatch, failed_state,
):
    repository, service, _, tool, _, worker = components
    job_id = create_job(service)

    original_save = repository.save

    def failing_save(job, *, expected_state):
        if expected_state is failed_state:
            raise RepositoryConflictError("Simulated storage failure")

        return original_save(job, expected_state=expected_state)

    with monkeypatch.context() as patch:
        patch.setattr(repository, "save", failing_save)

        with pytest.raises(RepositoryConflictError):
            worker.process_job(job_id)

    job = repository.get(job_id).job

    assert job.state is failed_state

    if failed_state is JobState.CREATED:
        assert tool.calls == 0

        assert worker.process_job(job_id) is True
        assert service.get_job(job_id).state is JobState.DONE
    else:
        assert tool.calls == 1

        assert worker.process_job(job_id) is False
        assert worker.recover_interrupted() == 1
        assert service.get_job(job_id).error["code"] == "interrupted"

    assert tool.calls == 1


@pytest.mark.parametrize("state", [
    JobState.CREATED,
    JobState.DONE,
    JobState.FAILED,
])
def test_run_started_rejects_non_running_job(components, state):
    _, _, source, tool, dispatcher, _ = components

    job = Job("check_repository", {})

    if state is JobState.DONE:
        job.start(SHA)
        job.finish({"compliant": True})
    elif state is JobState.FAILED:
        job.fail({"code": "interrupted"})

    with pytest.raises(InvalidStateTransition):
        dispatcher.run_started(job, "basic", source.result)

    assert job.state is state
    assert tool.calls == 0


def test_run_started_rejects_different_sha(components):
    _, _, source, tool, dispatcher, _ = components

    job = Job("check_repository", {})
    job.start("c" * 40)

    with pytest.raises(ValueError):
        dispatcher.run_started(job, "basic", source.result)

    assert job.state is JobState.RUNNING
    assert tool.calls == 0
