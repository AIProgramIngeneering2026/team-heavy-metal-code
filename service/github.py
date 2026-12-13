import base64
import binascii
import re
from collections.abc import Callable, Generator, Mapping
from typing import Protocol

import httpx

from core.snapshot_source import SnapshotSourceError
from core.tool_contract import RepositorySnapshot

REPOSITORY_URL = re.compile(r"https://github.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)/?")
SHA = re.compile(r"[0-9a-f]{40}")
GITHUB_API_URL = "https://api.github.com"
JSON_MEDIA_TYPES = frozenset({"application/json", "application/vnd.github+json"})
MESSAGES = {
    "repository_not_found": "Repository or commit was not found on GitHub.",
    "github_access_denied": "GitHub API denied access.",
    "github_rate_limited": "GitHub API rate limit exceeded.",
    "github_unavailable": "GitHub API could not provide the repository snapshot.",
}


def repository_match(url: str):
    match = REPOSITORY_URL.fullmatch(url)
    return match if match and match[2] not in {".", ".."} else None

def validate_github_metadata(metadata: object) -> None:
    if not isinstance(metadata, Mapping):
        raise ValueError("Invalid GitHub repository metadata")

    if not isinstance(metadata.get("private"), bool):
        raise ValueError("Invalid GitHub repository metadata")

    default_branch = metadata.get("default_branch")
    if not isinstance(default_branch, str) or not default_branch.strip():
        raise ValueError("Invalid GitHub repository metadata")

class GitHubError(SnapshotSourceError):
    def __init__(self, code: str):
        super().__init__(code, MESSAGES[code])


class HttpGet(Protocol):
    def __call__(
        self, url: str, *, params: Mapping[str, str | int]
    ) -> httpx.Response: ...


Resolution = Generator[tuple[str, dict[str, str | int]], httpx.Response, tuple[str, str, str]]


class GitHub:
    def __init__(
        self,
        client: httpx.Client,
        *,
        base_url: str = GITHUB_API_URL,
        validate_metadata: Callable[[object], None] | None = None,
        resolve_get_factory: Callable[[httpx.Client], HttpGet] | None = None,
        resolve_policy: Callable[[Resolution], tuple[str, str, str]] | None = None,
    ):
        """Configure the API endpoint and optional policies for resolve().

        The metadata validator raises ValueError for invalid content. The GET
        factory is called once per resolve(), so its callable can share a
        deadline across both requests and signal failure with httpx.RequestError.
        The callable returns the final HTTP response for the adapter to check.
        """
        self.client = client
        self.base_url = base_url.rstrip("/")
        self._validate_metadata = validate_metadata
        self._resolve_get_factory = resolve_get_factory
        self._resolve_policy = resolve_policy
        if resolve_get_factory is not None and resolve_policy is not None:
            raise ValueError("Configure only one GitHub resolution policy")

    def _get(self, path: str, *, get: HttpGet | None = None, **params: str | int):
        send = self.client.get if get is None else get
        return self._decode_response(self._send(send, f"{self.base_url}/{path}", params))

    @staticmethod
    def _send(get: HttpGet, url: str, params: Mapping[str, str | int]) -> httpx.Response:
        try:
            return get(url, params=params)
        except httpx.RequestError as exc:
            raise GitHubError("github_unavailable") from exc

    @staticmethod
    def _decode_response(response: httpx.Response):
        status = response.status_code
        if status == 404:
            raise GitHubError("repository_not_found")
        if status == 429 or (
                status == 403 and (
                response.headers.get("x-ratelimit-remaining") == "0"
                or "retry-after" in response.headers
                or "rate limit" in response.text.lower()
        )
        ):
            raise GitHubError("github_rate_limited")
        if status in {401, 403, 451}:
            raise GitHubError("github_access_denied")
        if status != 200:
            raise GitHubError("github_unavailable")
        content_type = response.headers.get("content-type", "")
        media_type = content_type.partition(";")[0].strip().lower()
        if media_type not in JSON_MEDIA_TYPES:
            raise GitHubError("github_unavailable")
        try:
            return response.json()
        except ValueError as exc:
            raise GitHubError("github_unavailable") from exc

    def resolve(self, url: str) -> tuple[str, str, str]:
        match = repository_match(url)
        if match is None:
            raise ValueError("Invalid GitHub repository URL")
        repo = f"repos/{match[1]}/{match[2]}"
        try:
            with_resolution = self._resolution(repo)
            try:
                if self._resolve_policy is not None:
                    return self._resolve_policy(with_resolution)
                return self._resolve_sync(with_resolution)
            finally:
                with_resolution.close()
        except (httpx.RequestError, TimeoutError, KeyError, IndexError, TypeError, ValueError) as exc:
            raise GitHubError("github_unavailable") from exc

    def _resolve_sync(self, resolution: Resolution) -> tuple[str, str, str]:
        get = (
            self._resolve_get_factory(self.client)
            if self._resolve_get_factory is not None else self.client.get
        )
        try:
            url, params = next(resolution)
            while True:
                url, params = resolution.send(self._send(get, url, params))
        except StopIteration as result:
            return result.value

    def _resolution(self, repo: str) -> Resolution:
        repo_url = f"{self.base_url}/{repo}"
        metadata = self._decode_response((yield repo_url, {}))
        if self._validate_metadata is not None:
            self._validate_metadata(metadata)
        if metadata["private"]:
            raise GitHubError("github_access_denied")
        commits = self._decode_response((yield f"{repo_url}/commits", {
            "sha": metadata["default_branch"], "per_page": 1,
        }))
        sha = commits[0]["sha"]
        tree_sha = commits[0]["commit"]["tree"]["sha"]
        if not SHA.fullmatch(sha) or not SHA.fullmatch(tree_sha):
            raise ValueError("Invalid SHA")
        return repo, sha, tree_sha

    def snapshot(self, url: str, repo: str, sha: str, tree_sha: str) -> RepositorySnapshot:
        try:
            # Include nested files from the tree of the resolved commit.
            tree = self._get(f"{repo}/git/trees/{tree_sha}", recursive=1)
            if tree["truncated"]:
                raise ValueError("Incomplete tree")
            files = {entry["path"]: entry for entry in tree["tree"] if entry["type"] == "blob"}
            texts = {}
            readme = files.get("README.md")
            if readme and readme["mode"] in {"100644", "100755"}:
                blob_sha = readme["sha"]
                if not SHA.fullmatch(blob_sha):
                    raise ValueError("Invalid blob SHA")
                blob = self._get(f"{repo}/git/blobs/{blob_sha}")
                if blob["encoding"] != "base64":
                    raise ValueError("Unsupported blob encoding")
                content = "".join(blob["content"].split())
                texts["README.md"] = base64.b64decode(content, validate=True).decode("utf-8-sig")
            return RepositorySnapshot(url, sha, tuple(files), texts)
        except (AttributeError, KeyError, TypeError, ValueError, binascii.Error) as exc:
            raise GitHubError("github_unavailable") from exc
