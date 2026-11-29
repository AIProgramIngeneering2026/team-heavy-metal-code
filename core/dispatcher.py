"""Dispatcher: coordinates fixed-commit checks and persists Job transitions.

Dispatcher knows no concrete Tool: tools come from the Registry and are called
only through the common Tool contract. The rules of allowed transitions live in
Job; Dispatcher requests transitions and persists them through Repository.
The core imports no web framework and no database driver.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .errors import InvalidStateTransition
from .job import Job, JobState
from .registry import Registry, UnknownOperationError
from .repository import JobRepository
from .snapshot_source import SnapshotSource, SnapshotSourceError
from .tool_contract import RepositorySnapshot, Tool, ToolCall, ToolError, ToolResult

TOOL_EXECUTION_FAILED = "tool_execution_failed"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ResolvedRepository:
    """Data needed to read the same commit after releasing the claim."""

    url: str
    profile: str
    repo: str
    sha: str
    tree_sha: str


class Dispatcher:
    """Drive one Job through the tools of a profile."""

    def __init__(self, registry: Registry) -> None:
        self._registry = registry

    def run(
            self,
            job: Job,
            profile_name: str,
            snapshot: RepositorySnapshot,
    ) -> dict[str, object] | None:
        """Run all tools of the profile on one snapshot.

        Returns the report if the Job became done, None if it became failed.
        Invalid Job transitions raise InvalidStateTransition from Job itself.
        An unknown profile fails the Job and re-raises UnknownOperationError.
        """
        configured_tools = self._get_tools(job, profile_name)
        job.start(snapshot.commit_sha)

        return self._execute_tools(
            job, profile_name, snapshot, configured_tools
        )

    def run_started(
            self,
            job: Job,
            profile_name: str,
            snapshot: RepositorySnapshot,
    ) -> dict[str, object] | None:
        """Execute checks for a Job whose running state has already been set."""
        if job.state is not JobState.RUNNING:
            raise InvalidStateTransition(
                "Tool execution requires a running Job"
            )

        if job.commit_sha != snapshot.commit_sha:
            raise ValueError(
                "Snapshot SHA does not match the Job commit SHA"
            )

        configured_tools = self._registry.get_tools_for_profile(profile_name)

        return self._execute_tools(
            job, profile_name, snapshot, configured_tools
        )

    def prepare_claimed(
        self,
        job: Job,
        *,
        source: SnapshotSource,
        repository: JobRepository,
    ) -> ResolvedRepository | None:
        """Resolve and save a claimed Job before the worker releases its claim.

        Return None after persisting a technical failure. Storage errors
        propagate; the caller must hold the exclusive created-Job claim.
        """
        if job.state is not JobState.CREATED:
            raise InvalidStateTransition("Preparation requires a created Job")

        resolved = None
        try:
            params = job.params
            url = params["repository_url"]
            profile = params["profile"]
            repo, sha, tree_sha = source.resolve(url)
            candidate = ResolvedRepository(url, profile, repo, sha, tree_sha)
            job.start(sha)
            resolved = candidate
        except SnapshotSourceError as error:
            job.fail({"code": error.code, "message": str(error)})
        except Exception as error:
            logger.error(
                "Job %s: repository resolution failed (%s)",
                job.id,
                type(error).__name__,
            )
            job.fail({
                "code": "github_unavailable",
                "message": "Repository version could not be resolved",
            })

        repository.save(job, expected_state=JobState.CREATED)
        return resolved

    def complete_started(
        self,
        job: Job,
        resolved: ResolvedRepository,
        *,
        source: SnapshotSource,
        repository: JobRepository,
    ) -> None:
        """Read the fixed snapshot, run Tools and persist the terminal state.

        The worker has already released the claim; running and SHA are saved.
        """
        if job.state is not JobState.RUNNING:
            raise InvalidStateTransition("Completion requires a running Job")
        if resolved.sha != job.commit_sha:
            raise ValueError("Resolved SHA does not match the Job commit SHA")

        try:
            snapshot = source.snapshot(
                resolved.url, resolved.repo, resolved.sha, resolved.tree_sha
            )
        except SnapshotSourceError as error:
            job.fail({"code": error.code, "message": str(error)})
        except Exception as error:
            logger.error(
                "Job %s: snapshot acquisition failed (%s)",
                job.id,
                type(error).__name__,
            )
            job.fail({
                "code": "github_unavailable",
                "message": "Repository snapshot could not be obtained",
            })
        else:
            if (
                not isinstance(snapshot, RepositorySnapshot)
                or snapshot.commit_sha != job.commit_sha
                or snapshot.repository_url != resolved.url
            ):
                job.fail({
                    "code": "snapshot_incomplete",
                    "message": "Snapshot does not match the fixed repository version",
                })
            else:
                try:
                    self.run_started(job, resolved.profile, snapshot)
                except Exception as error:
                    logger.error(
                        "Job %s: dispatcher execution failed (%s)",
                        job.id,
                        type(error).__name__,
                    )
                    if job.state is JobState.RUNNING:
                        job.fail({
                            "code": TOOL_EXECUTION_FAILED,
                            "message": "Job execution failed",
                        })
                    elif job.state is not JobState.FAILED:
                        raise

        if job.state is JobState.RUNNING:
            job.fail({
                "code": TOOL_EXECUTION_FAILED,
                "message": "Job execution did not produce a terminal result",
            })

        repository.save(job, expected_state=JobState.RUNNING)

    def _get_tools(
            self,
            job: Job,
            profile_name: str,
    ) -> list[tuple[Tool, dict[str, object]]]:
        try:
            return self._registry.get_tools_for_profile(profile_name)
        except UnknownOperationError as unknown:
            job.fail(
                {
                    "code": unknown.code,
                    "message": str(unknown),
                    "details": dict(unknown.details),
                }
            )
            raise

    def _execute_tools(
            self,
            job: Job,
            profile_name: str,
            snapshot: RepositorySnapshot,
            configured_tools: list[tuple[Tool, dict[str, object]]],
    ) -> dict[str, object] | None:

        checks: list[dict[str, object]] = []
        for tool, params in configured_tools:
            try:
                outcome = tool.execute(ToolCall(snapshot=snapshot, params=params))
            except Exception as error:
                logger.error(
                    "Job %s: Tool %s execution failed (%s)",
                    job.id,
                    tool.name,
                    type(error).__name__,
                )
                job.fail(
                    {
                        "code": TOOL_EXECUTION_FAILED,
                        "message": "Tool execution failed",
                        "details": {"tool": tool.name},
                    }
                )
                return None

            if isinstance(outcome, ToolError):
                error: dict[str, object] = {
                    "code": outcome.code,
                    "message": outcome.message,
                }
                if outcome.details:
                    error["details"] = dict(outcome.details)
                job.fail(error)
                return None

            if not isinstance(outcome, ToolResult):
                job.fail(
                    {
                        "code": TOOL_EXECUTION_FAILED,
                        "message": "Tool returned an unexpected result",
                        "details": {"tool": tool.name},
                    }
                )
                return None

            for check in outcome.results:
                checks.append(
                    {
                        "check_name": check.check_name,
                        "status": check.status,
                        "details": check.details,
                    }
                )

        report: dict[str, object] = {
            "commit_sha": snapshot.commit_sha,
            "repository_url": snapshot.repository_url,
            "profile": profile_name,
            "compliant": all(check["status"] for check in checks),
            "results": checks,
        }
        job.finish(report)
        return report
