"""Additional public-contract scenarios proposed in docs/ai/p5-findings.md."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from core.dispatcher import Dispatcher
from core.errors import InvalidStateTransition
from core.job import Job, JobState
from core.readme_sections import ReadmeSectionsTool
from core.registry import Registry
from core.tool_contract import CheckResult, RepositorySnapshot, ToolCall, ToolResult


def test_job_parameters_when_nested_input_and_returned_copy_change_stay_isolated():
    # Arrange
    original = {"options": {"paths": ["README.md"]}}
    job = Job("check_repository", original)

    # Act
    original["options"]["paths"].append("from-input.md")
    returned = job.params
    returned["options"]["paths"].append("from-output.md")

    # Assert
    assert job.params == {"options": {"paths": ["README.md"]}}
    assert job.state is JobState.CREATED
    assert job.history == ((None, JobState.CREATED),)


@pytest.mark.parametrize("field", ["report", "error"])
def test_job_terminal_payload_when_nested_input_and_output_change_stays_isolated(field):
    # Arrange
    job = Job("check_repository", {})
    job.start("fixed-commit")
    payload = {"details": {"paths": ["README.md"]}}

    # Act
    if field == "report":
        job.finish(payload)
    else:
        job.fail(payload)
    payload["details"]["paths"].append("from-input.md")
    returned = getattr(job, field)
    returned["details"]["paths"].append("from-output.md")

    # Assert
    assert getattr(job, field) == {"details": {"paths": ["README.md"]}}
    assert job.state is (JobState.DONE if field == "report" else JobState.FAILED)


def test_job_when_finish_races_with_restart_has_one_consistent_terminal_transition():
    # Arrange
    job = Job("check_repository", {})
    job.start("fixed-commit")
    report = {"compliant": True, "results": []}
    barrier = Barrier(2, timeout=5)

    def finish():
        barrier.wait()
        try:
            job.finish(report)
            return True
        except InvalidStateTransition:
            return False

    def recover():
        barrier.wait()
        job.recover_after_restart()

    # Act
    with ThreadPoolExecutor(max_workers=2) as pool:
        finish_future = pool.submit(finish)
        recover_future = pool.submit(recover)
        accepted = finish_future.result(timeout=5)
        recover_future.result(timeout=5)

    # Assert: either legal ordering is allowed; no double terminal transition.
    expected_state = JobState.DONE if accepted else JobState.FAILED
    assert job.state is expected_state
    assert job.commit_sha == "fixed-commit"
    assert job.history == (
        (None, JobState.CREATED),
        (JobState.CREATED, JobState.RUNNING),
        (JobState.RUNNING, expected_state),
    )
    if accepted:
        assert job.report == report
        assert job.error is None
    else:
        assert job.report is None
        assert job.error["code"] == "interrupted"


@pytest.mark.parametrize("finish_first", [True, False], ids=["finish-first", "recovery-first"])
def test_job_when_finish_and_recovery_are_ordered_preserves_terminal_payload(finish_first):
    # Arrange
    job = Job("check_repository", {})
    job.start("fixed-commit")
    report = {"compliant": True, "results": []}

    # Act
    if finish_first:
        job.finish(report)
        job.recover_after_restart()
    else:
        job.recover_after_restart()
        with pytest.raises(InvalidStateTransition):
            job.finish(report)

    # Assert
    expected_state = JobState.DONE if finish_first else JobState.FAILED
    assert job.state is expected_state
    assert job.commit_sha == "fixed-commit"
    assert job.history == (
        (None, JobState.CREATED),
        (JobState.CREATED, JobState.RUNNING),
        (JobState.RUNNING, expected_state),
    )
    assert job.report == (report if finish_first else None)
    assert job.error == (None if finish_first else {
        "code": "interrupted",
        "message": "Job interrupted by service restart",
    })


@pytest.mark.parametrize("text, expected", [
    ("````markdown\n```\n## Запуск\n````\n", False),
    ("```markdown\n~~~\n## Запуск\n```\n", False),
    ("```markdown\n## Запуск\n", False),
    ("```markdown\nпример\n```\n## Запуск\n", True),
    ("Запуск\n======\n", True),
    ("Запуск\n------\n", True),
], ids=["shorter-fence", "different-fence", "unclosed-fence", "after-fence", "setext-equals", "setext-dashes"])
def test_readme_sections_when_markdown_boundaries_vary_reports_real_heading(text, expected):
    # Arrange
    snapshot = RepositorySnapshot(
        "https://github.com/example/project", "fixed-commit",
        ("README.md",), {"README.md": text},
    )
    call = ToolCall(snapshot, {"readme_path": "README.md", "required_sections": ["Запуск"]})

    # Act
    result = ReadmeSectionsTool().execute(call)

    # Assert
    assert isinstance(result, ToolResult)
    assert len(result.results) == 1
    assert result.results[0].check_name == "section:README.md:Запуск"
    assert result.results[0].status is expected


def test_dispatcher_when_tool_mutates_profile_parameters_isolates_the_next_job():
    # Arrange
    class MutatingTool:
        name = "mutating"

        def __init__(self):
            self.received = []

        def execute(self, call):
            paths = call.params["options"]["paths"]
            self.received.append(tuple(paths))
            paths.append("tool-local.md")
            return ToolResult(self.name, [CheckResult("sample", True, "Checked")])

    tool = MutatingTool()
    registry = Registry()
    registry.register(tool)
    registry.register_profile("sample", [(tool.name, {"options": {"paths": ["README.md"]}})])
    dispatcher = Dispatcher(registry)
    snapshot = RepositorySnapshot("https://github.com/example/project", "fixed-commit", (), {})
    jobs = [Job("check_repository", {}), Job("check_repository", {})]

    # Act
    reports = [dispatcher.run(job, "sample", snapshot) for job in jobs]

    # Assert
    assert tool.received == [("README.md",), ("README.md",)]
    assert registry.get_tools_for_profile("sample")[0][1] == {"options": {"paths": ["README.md"]}}
    assert all(job.state is JobState.DONE for job in jobs)
    assert reports[0] == reports[1]
