"""Dispatcher behavior with the real Job and stub Tools."""

import pytest

from core.dispatcher import Dispatcher
from core.errors import InvalidStateTransition, OperationNotSupported
from core.job import Job, JobState
from core.registry import Registry, UnknownOperationError
from core.tool_contract import CheckResult, RepositorySnapshot, ToolError, ToolResult

SNAPSHOT = RepositorySnapshot(
    repository_url="https://github.com/o/r",
    commit_sha="abc123",
    paths=("README.md",),
    text_files={},
)


class StubTool:
    def __init__(self, name, outcome=None, raises=None):
        self.name = name
        self.outcome = outcome
        self.raises = raises
        self.calls = []

    def execute(self, call):
        self.calls.append(call)
        if self.raises:
            raise self.raises
        if self.outcome is not None:
            return self.outcome
        return ToolResult(self.name, [CheckResult(f"check:{self.name}", True, "ok")])


def make(*tools, profile="p"):
    registry = Registry()
    for tool in tools:
        registry.register(tool)
    registry.register_profile(profile, [(tool.name, {"k": tool.name}) for tool in tools])
    return Dispatcher(registry)


def new_job():
    return Job("p", {})


# --- обычный путь ---

def test_dispatcher_run_with_successful_tools_stores_complete_report():
    # Arrange
    job = new_job()
    execution_order = []

    class RecordingTool(StubTool):
        def execute(self, call):
            execution_order.append(
                (self.name, job.state, job.commit_sha)
            )
            return super().execute(call)

    first = RecordingTool("first")
    second = RecordingTool("second")
    dispatcher = make(first, second)

    # Act
    report = dispatcher.run(job, "p", SNAPSHOT)

    # Assert
    assert job.state is JobState.DONE
    assert job.commit_sha == "abc123"
    assert job.error is None
    assert job.report == report

    assert report == {
        "commit_sha": "abc123",
        "repository_url": "https://github.com/o/r",
        "profile": "p",
        "compliant": True,
        "results": [
            {
                "check_name": "check:first",
                "status": True,
                "details": "ok",
            },
            {
                "check_name": "check:second",
                "status": True,
                "details": "ok",
            },
        ],
    }

    assert execution_order == [
        ("first", JobState.RUNNING, "abc123"),
        ("second", JobState.RUNNING, "abc123"),
    ]

    assert len(first.calls) == 1
    assert len(second.calls) == 1

    assert first.calls[0].params == {"k": "first"}
    assert second.calls[0].params == {"k": "second"}

    assert first.calls[0].snapshot is SNAPSHOT
    assert second.calls[0].snapshot is SNAPSHOT

    assert job.history == (
        (None, JobState.CREATED),
        (JobState.CREATED, JobState.RUNNING),
        (JobState.RUNNING, JobState.DONE),
    )


def test_dispatcher_run_with_violations_completes_all_checks():
    # Arrange
    first = StubTool(
        "first",
        ToolResult(
            "first",
            [CheckResult("file:X", False, "missing")],
        ),
    )
    second = StubTool("second")
    dispatcher = make(first, second)
    job = new_job()

    # Act
    report = dispatcher.run(job, "p", SNAPSHOT)

    # Assert
    assert job.state is JobState.DONE
    assert job.commit_sha == "abc123"
    assert job.error is None
    assert job.report == report
    assert report["compliant"] is False

    assert report["results"] == [
        {
            "check_name": "file:X",
            "status": False,
            "details": "missing",
        },
        {
            "check_name": "check:second",
            "status": True,
            "details": "ok",
        },
    ]

    assert len(first.calls) == 1
    assert len(second.calls) == 1

    assert job.history == (
        (None, JobState.CREATED),
        (JobState.CREATED, JobState.RUNNING),
        (JobState.RUNNING, JobState.DONE),
    )


def test_dispatcher_run_with_new_tool_completes_job():
    class BrandNewTool(StubTool):
        pass

    job = new_job()
    make(BrandNewTool("brand_new")).run(job, "p", SNAPSHOT)
    assert job.state is JobState.DONE


# --- падение Tool и ToolError ---

def test_dispatcher_run_with_tool_exception_hides_internal_details(caplog):
    # Arrange
    tool = StubTool(
        "boom",
        raises=RuntimeError("secret internals"),
    )
    dispatcher = make(tool)
    job = new_job()

    # Act
    with caplog.at_level("ERROR", logger="core.dispatcher"):
        result = dispatcher.run(job, "p", SNAPSHOT)

    # Assert
    assert result is None
    assert job.state is JobState.FAILED
    assert job.report is None
    assert job.commit_sha == "abc123"

    assert job.error == {
        "code": "tool_execution_failed",
        "message": "Tool execution failed",
        "details": {"tool": "boom"},
    }

    assert any(
        record.name == "core.dispatcher"
        and record.levelname == "ERROR"
        and "boom" in record.getMessage()
        and job.id in record.getMessage()
        for record in caplog.records
    )

    assert "secret internals" not in caplog.text
    assert len(tool.calls) == 1


def test_dispatcher_run_with_tool_error_preserves_error_details():
    error = ToolError(
        "invalid_tool_parameters", "bad", {"field": "params.required_paths"}
    )
    job = new_job()

    assert make(StubTool("t", error)).run(job, "p", SNAPSHOT) is None

    assert job.state is JobState.FAILED
    assert job.error["code"] == "invalid_tool_parameters"
    assert job.error["details"] == {"field": "params.required_paths"}


@pytest.mark.parametrize(
    "failure_kwargs, expected_error",
    [
        (
            {"raises": RuntimeError("secret internals")},
            {
                "code": "tool_execution_failed",
                "message": "Tool execution failed",
                "details": {"tool": "bad"},
            },
        ),
        (
            {
                "outcome": ToolError(
                    "invalid_tool_parameters",
                    "Invalid parameters",
                    {"field": "params.required_paths"},
                )
            },
            {
                "code": "invalid_tool_parameters",
                "message": "Invalid parameters",
                "details": {"field": "params.required_paths"},
            },
        ),
        (
            {"outcome": ToolError("x", "y")},
            {
                "code": "x",
                "message": "y",
            },
        ),
        (
            {"outcome": "not a result"},
            {
                "code": "tool_execution_failed",
                "message": "Tool returned an unexpected result",
                "details": {"tool": "bad"},
            },
        ),
    ],
    ids=[
        "exception",
        "tool_error_with_details",
        "tool_error_without_details",
        "unexpected_result",
    ],
)
def test_dispatcher_run_when_tool_fails_stops_execution_without_report(
    failure_kwargs, expected_error,
):
    # Arrange
    first = StubTool("first")
    bad = StubTool("bad", **failure_kwargs)
    later = StubTool("later")
    dispatcher = make(first, bad, later)
    job = new_job()

    # Act
    result = dispatcher.run(job, "p", SNAPSHOT)

    # Assert
    assert result is None
    assert job.state is JobState.FAILED
    assert job.commit_sha == "abc123"
    assert job.report is None
    assert job.error == expected_error

    assert len(first.calls) == 1
    assert len(bad.calls) == 1
    assert later.calls == []

    assert job.history == (
        (None, JobState.CREATED),
        (JobState.CREATED, JobState.RUNNING),
        (JobState.RUNNING, JobState.FAILED),
    )


def test_dispatcher_run_with_unexpected_result_fails_job():
    job = new_job()
    make(StubTool("odd", outcome="not a result")).run(job, "p", SNAPSHOT)
    assert job.state is JobState.FAILED
    assert job.error["code"] == "tool_execution_failed"


# --- неизвестная операция ---

def test_dispatcher_run_with_unknown_profile_fails_job_without_execution():
    # Arrange
    tool = StubTool("t")
    dispatcher = make(tool)
    job = new_job()

    # Act
    with pytest.raises(UnknownOperationError) as caught:
        dispatcher.run(job, "missing", SNAPSHOT)

    # Assert
    assert caught.value.code == "unknown_operation"
    assert caught.value.operation == "missing"
    assert caught.value.details == {"operation": "missing"}

    assert job.state is JobState.FAILED
    assert job.commit_sha is None
    assert job.report is None
    assert job.error == {
        "code": "unknown_operation",
        "message": "Unknown operation: missing",
        "details": {"operation": "missing"},
    }
    assert tool.calls == []

    assert job.history == (
        (None, JobState.CREATED),
        (JobState.CREATED, JobState.FAILED),
    )


# --- злодейства, применимые к Dispatcher ---

def test_dispatcher_run_with_running_job_rejects_execution_z1():
    tool = StubTool("t")
    dispatcher = make(tool)
    job = new_job()
    job.start("abc123")  # Tool уже работает

    with pytest.raises(InvalidStateTransition):
        dispatcher.run(job, "p", SNAPSHOT)

    assert tool.calls == []
    assert job.state is JobState.RUNNING


def test_dispatcher_run_after_interruption_rejects_execution_z2():
    tool = StubTool("t")
    dispatcher = make(tool)
    job = new_job()
    job.start("abc123")

    job.recover_after_restart()

    assert job.state is JobState.FAILED
    assert job.error["code"] == "interrupted"
    with pytest.raises(InvalidStateTransition):
        dispatcher.run(job, "p", SNAPSHOT)
    assert tool.calls == []


def test_job_cancel_from_created_rejects_operation_z3():
    job = new_job()
    with pytest.raises(OperationNotSupported):
        job.cancel()
    assert job.state is JobState.CREATED


def test_dispatcher_run_with_failed_job_rejects_execution_z4():
    tool = StubTool("t")
    dispatcher = make(tool)
    job = new_job()
    job.start("abc123")
    job.fail({"code": "x", "message": "y"})

    with pytest.raises(InvalidStateTransition):
        dispatcher.run(job, "p", SNAPSHOT)

    assert job.state is JobState.FAILED
    assert tool.calls == []


def test_dispatcher_run_with_created_job_preserves_transition_order_z5():
    job = new_job()
    with pytest.raises(InvalidStateTransition):
        job.finish({"results": []})
    assert job.state is JobState.CREATED

    make(StubTool("t")).run(job, "p", SNAPSHOT)
    assert [step[1] for step in job.history] == [
        JobState.CREATED,
        JobState.RUNNING,
        JobState.DONE,
    ]


def test_dispatcher_run_with_done_job_preserves_report_z6():
    tool = StubTool("t")
    dispatcher = make(tool)
    job = new_job()
    report = dispatcher.run(job, "p", SNAPSHOT)

    with pytest.raises(InvalidStateTransition):
        dispatcher.run(job, "p", SNAPSHOT)

    assert len(tool.calls) == 1
    assert job.state is JobState.DONE
    assert job.report == report
