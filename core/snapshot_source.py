"""Port for retrieving a repository snapshot at a fixed commit."""

from typing import Protocol

from .tool_contract import RepositorySnapshot


class SnapshotSource(Protocol):
    """Source of repository data for a fixed commit."""

    def resolve(self, url: str) -> tuple[str, str, str]:
        """Return repository reference, commit SHA and tree SHA."""
        ...

    def snapshot(
            self,
            url: str,
            repo: str,
            sha: str,
            tree_sha: str,
    ) -> RepositorySnapshot:
        """Read repository data from the resolved commit."""
        ...


class SnapshotSourceError(Exception):
    """A source failure with a stable code and a safe message."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)
