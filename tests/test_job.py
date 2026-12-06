import threading

import pytest

from core import (
    InvalidStateTransition,
    Job,
    JobState,
    OperationNotSupported,
)


def make_job() -> Job:
    return Job(operation="check_repository", params={})


def test_job_lifecycle_when_checks_complete_stores_report():
    """Обычный путь: created → running → done."""
    job = make_job()
    report = {"compliant": False, "checks": [{"name": "README.md", "passed": False}]}

    job.start("commit-123")
    assert job.state is JobState.RUNNING
    assert job.commit_sha == "commit-123"
    assert job.report is None
    assert job.error is None

    job.finish(report)
    assert job.state is JobState.DONE
    assert job.report == report
    assert job.error is None


@pytest.mark.parametrize(
    "initial_state",
    [JobState.CREATED, JobState.RUNNING],
)
def test_job_fail_from_created_or_running_sets_failed_state(initial_state):
    """Технический отказ возможен до получения SHA и во время проверок."""
    job = make_job()
    if initial_state is JobState.RUNNING:
        job.start("commit-123")

    error = {"code": "github_timeout", "message": "GitHub API timed out"}
    job.fail(error)

    assert job.state is JobState.FAILED
    assert job.error == error
    assert job.report is None


@pytest.mark.parametrize("terminal_state", [JobState.DONE, JobState.FAILED])
def test_job_start_from_terminal_state_rejects_transition(terminal_state):
    """Завершённые задания нельзя запустить или завершить повторно."""
    job = make_job()
    job.start("commit-123")

    if terminal_state is JobState.DONE:
        job.finish({"checks": []})
    else:
        job.fail({"code": "timeout", "message": "Timed out"})

    state_before = job.state
    history_before = job.history

    with pytest.raises(InvalidStateTransition):
        job.start("another-commit")

    assert job.state is state_before
    assert job.history == history_before


def test_job_finish_from_created_rejects_transition():
    """Злодейство З5: нельзя получить успешный результат, не начав обработку."""
    job = make_job()
    history_before = job.history

    with pytest.raises(InvalidStateTransition):
        job.finish({"checks": []})

    assert job.state is JobState.CREATED
    assert job.report is None
    assert job.history == history_before


def test_job_finish_from_failed_rejects_transition():
    """Злодейство З4: failed нельзя превратить в done."""
    job = make_job()
    job.fail({"code": "github_error", "message": "Request failed"})
    history_before = job.history

    with pytest.raises(InvalidStateTransition):
        job.finish({"checks": []})

    assert job.state is JobState.FAILED
    assert job.report is None
    assert job.history == history_before


def test_job_fail_from_done_rejects_transition():
    """Злодейство З4: done нельзя превратить в failed."""
    job = make_job()
    job.start("commit-123")
    job.finish({"checks": []})
    history_before = job.history

    with pytest.raises(InvalidStateTransition):
        job.fail({"code": "late_error", "message": "Late failure"})

    assert job.state is JobState.DONE
    assert job.error is None
    assert job.history == history_before


def test_job_start_from_running_rejects_transition():
    """Злодейство З1: один Job нельзя запустить повторно, пока он running."""
    job = make_job()
    job.start("commit-123")
    history_before = job.history

    with pytest.raises(InvalidStateTransition):
        job.start("another-commit")

    assert job.state is JobState.RUNNING
    assert job.commit_sha == "commit-123"
    assert job.history == history_before


def test_job_start_from_done_rejects_transition():
    """Злодейство З6: завершённый Job не запускается повторно."""
    job = make_job()
    job.start("commit-123")
    job.finish({"checks": []})
    history_before = job.history

    with pytest.raises(InvalidStateTransition):
        job.start("commit-456")

    assert job.state is JobState.DONE
    assert job.commit_sha == "commit-123"
    assert job.history == history_before


def test_job_cancel_from_created_rejects_operation():
    """Злодейство З3 неприменимо как отмена: команда явно не поддерживается."""
    job = make_job()
    history_before = job.history

    with pytest.raises(OperationNotSupported):
        job.cancel()

    assert job.state is JobState.CREATED
    assert job.history == history_before


def test_job_recovery_from_running_sets_interrupted_error():
    """Злодейство З2: работающий Job после перезапуска становится failed."""
    job = make_job()
    job.start("commit-123")

    job.recover_after_restart()

    assert job.state is JobState.FAILED
    assert job.error["code"] == "interrupted"
    assert job.report is None


def test_job_recovery_from_created_preserves_state():
    """Созданное задание можно подобрать после перезапуска."""
    job = make_job()

    job.recover_after_restart()

    assert job.state is JobState.CREATED
    assert job.error is None


@pytest.mark.parametrize(
    "terminal_state",
    [JobState.DONE, JobState.FAILED],
)
def test_job_recovery_from_terminal_state_preserves_data(terminal_state):
    """Перезапуск не должен менять завершённое задание."""

    # Arrange
    job = make_job()
    job.start("commit-123")

    if terminal_state is JobState.DONE:
        job.finish({"checks": []})
    else:
        job.fail({
            "code": "tool_execution_failed",
            "message": "Tool failed",
        })

    before = (
        job.state,
        job.commit_sha,
        job.report,
        job.error,
        job.history,
    )

    # Act
    job.recover_after_restart()

    # Assert
    after = (
        job.state,
        job.commit_sha,
        job.report,
        job.error,
        job.history,
    )
    assert after == before


@pytest.mark.parametrize(
    "commit_sha",
    [None, "", " ", "\t\n", 123],
    ids=["none", "empty", "spaces", "whitespace", "integer"],
)
def test_job_start_with_invalid_sha_preserves_state_and_data(commit_sha):
    # Arrange
    job = make_job()
    history_before = job.history

    # Act
    with pytest.raises(ValueError):
        job.start(commit_sha)

    # Assert
    assert job.state is JobState.CREATED
    assert job.commit_sha is None
    assert job.report is None
    assert job.error is None
    assert job.history == history_before


def test_job_finish_without_report_preserves_state_and_data():
    # Arrange
    job = make_job()
    job.start("commit-123")
    history_before = job.history

    # Act
    with pytest.raises(ValueError):
        job.finish(None)

    # Assert
    assert job.state is JobState.RUNNING
    assert job.commit_sha == "commit-123"
    assert job.report is None
    assert job.error is None
    assert job.history == history_before

@pytest.mark.parametrize(
    "source, expected_sha",
    [
        (JobState.CREATED, None),
        (JobState.RUNNING, "commit-123"),
    ],
)
def test_job_fail_without_error_preserves_state_and_data(
    source, expected_sha,
):
    # Arrange
    job = make_job_in_state(source)
    history_before = job.history

    # Act
    with pytest.raises(ValueError):
        job.fail(None)

    # Assert
    assert job.state is source
    assert job.commit_sha == expected_sha
    assert job.report is None
    assert job.error is None
    assert job.history == history_before


def make_job_in_state(state: JobState) -> Job:
    job = make_job()

    if state in (JobState.RUNNING, JobState.DONE):
        job.start("commit-123")

    if state is JobState.DONE:
        job.finish({"checks": [{"passed": True}]})
    elif state is JobState.FAILED:
        job.fail({
            "code": "github_unavailable",
            "message": "GitHub unavailable",
        })

    return job


# Expected transitions are defined by docs/architecture.md,
# independently of ALLOWED_TRANSITIONS in the production code.
@pytest.mark.parametrize(
    "source, target, kwargs, expected_sha, expected_report, expected_error",
    [
        (
                JobState.CREATED,
                JobState.RUNNING,
                {"commit_sha": "commit-456"},
                "commit-456",
                None,
                None,
        ),
        (
                JobState.CREATED,
                JobState.FAILED,
                {
                    "error": {
                        "code": "github_unavailable",
                        "message": "GitHub unavailable",
                    }
                },
                None,
                None,
                {
                    "code": "github_unavailable",
                    "message": "GitHub unavailable",
                },
        ),
        (
                JobState.RUNNING,
                JobState.DONE,
                {"report": {"checks": []}},
                "commit-123",
                {"checks": []},
                None,
        ),
        (
                JobState.RUNNING,
                JobState.FAILED,
                {
                    "error": {
                        "code": "tool_execution_failed",
                        "message": "Tool failed",
                    }
                },
                "commit-123",
                None,
                {
                    "code": "tool_execution_failed",
                    "message": "Tool failed",
                },
        ),
    ],
)
def test_job_transition_when_allowed_updates_state_and_data(
        source, target, kwargs,
        expected_sha, expected_report, expected_error,
):
    # Arrange
    job = make_job_in_state(source)
    assert job.state is source
    history_before = job.history

    # Act
    job.transition_to(target, **kwargs)

    # Assert
    assert job.state is target
    assert job.commit_sha == expected_sha
    assert job.report == expected_report
    assert job.error == expected_error
    assert job.history == history_before + ((source, target),)


@pytest.mark.parametrize(
    "source, target, failed_after_start",
    [
        (JobState.CREATED, JobState.CREATED, False),
        (JobState.CREATED, JobState.DONE, False),
        (JobState.RUNNING, JobState.CREATED, False),
        (JobState.RUNNING, JobState.RUNNING, False),
        (JobState.DONE, JobState.CREATED, False),
        (JobState.DONE, JobState.RUNNING, False),
        (JobState.DONE, JobState.DONE, False),
        (JobState.DONE, JobState.FAILED, False),
        (JobState.FAILED, JobState.CREATED, False),
        (JobState.FAILED, JobState.RUNNING, False),
        (JobState.FAILED, JobState.DONE, False),
        (JobState.FAILED, JobState.FAILED, False),
        pytest.param(
            JobState.FAILED, JobState.CREATED, True,
            id="failed_after_start_to_created",
        ),
        pytest.param(
            JobState.FAILED, JobState.RUNNING, True,
            id="failed_after_start_to_running",
        ),
        pytest.param(
            JobState.FAILED, JobState.DONE, True,
            id="failed_after_start_to_done",
        ),
        pytest.param(
            JobState.FAILED, JobState.FAILED, True,
            id="failed_after_start_to_failed",
        ),
    ],
)
def test_job_transition_when_forbidden_preserves_state_and_data(
    source, target, failed_after_start,
):
    # Arrange
    if failed_after_start:
        job = make_job_in_state(JobState.RUNNING)
        job.fail({
            "code": "tool_execution_failed",
            "message": "Tool failed",
        })
        assert job.commit_sha == "commit-123"
    else:
        job = make_job_in_state(source)

    assert job.state is source
    before = (
        job.state,
        job.commit_sha,
        job.report,
        job.error,
        job.history,
    )

    # Act
    with pytest.raises(
            InvalidStateTransition,
            match=f"{source.value} -> {target.value}",
    ) as exc_info:
        job.transition_to(
            target,
            commit_sha="commit-456",
            report={"checks": []},
            error={
                "code": "tool_execution_failed",
                "message": "Tool failed",
            },
        )

    # Assert
    assert exc_info.value.code == "invalid_job_transition"
    assert exc_info.value.details == {
        "current_state": source.value,
        "requested_state": target.value,
    }

    after = (
        job.state,
        job.commit_sha,
        job.report,
        job.error,
        job.history,
    )
    assert after == before


def test_job_state_when_assigned_directly_rejects_assignment():
    """Состояние изменяется только через методы перехода."""
    job = make_job()

    with pytest.raises(AttributeError):
        job.state = JobState.DONE


def test_job_start_when_concurrent_accepts_only_one_attempt():
    """Злодейство З1: параллельные start не должны дважды принять Job."""
    job = make_job()
    barrier = threading.Barrier(8, timeout=10)
    outcomes = []
    outcomes_lock = threading.Lock()

    def attempt_start(index: int) -> None:
        barrier.wait()
        try:
            job.start(f"commit-{index}")
            outcome = "accepted"
        except InvalidStateTransition:
            outcome = "rejected"

        with outcomes_lock:
            outcomes.append(outcome)

    threads = [
        threading.Thread(
            target=attempt_start,
            args=(index,),
            daemon=True,
        )
        for index in range(8)
    ]

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert outcomes.count("accepted") == 1
    assert outcomes.count("rejected") == 7
    assert job.state is JobState.RUNNING


def test_invalid_state_transition_when_source_details_change_preserves_details():
    # Arrange
    details = {
        "current_state": "done",
        "requested_state": "running",
    }
    error = InvalidStateTransition(
        "transition done -> running is not allowed",
        details=details,
    )

    # Act
    details["current_state"] = "failed"
    details["requested_state"] = "created"
    details["extra"] = "unexpected"

    # Assert
    assert error.details == {
        "current_state": "done",
        "requested_state": "running",
    }
