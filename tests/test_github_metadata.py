import base64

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
from service.github_metadata import validate_metadata
from service.github_request_policy import GitHubRequestPolicy
from service.memory_repository import InMemoryJobRepository

URL = "https://github.com/example/coursework"
API = "http://github-fake.test/api/"
REPO = "/api/repos/example/coursework"
SHA, TREE, BLOB = (letter * 40 for letter in "abc")


def _process_job(source):
    repository = InMemoryJobRepository()
    service = RepositoryJobService(repository)

    registry = Registry()
    registry.register(RequiredFilesTool())
    registry.register(ReadmeSectionsTool())
    register_basic_profile(registry)

    worker = JobWorker(repository, source, Dispatcher(registry))

    job = service.create_job(
        repository_url=URL,
        profile="basic",
        idempotency_key="p6-metadata-contract",
    ).job

    assert worker.process_job(job.id)

    record = repository.get(job.id)
    assert record is not None
    return record.job


def test_job_when_private_is_integer_fails_without_report():
    # Arrange
    readme = "# Описание проекта\n\n## Запуск\n\n## Тестирование\n"

    responses = {
        REPO: {
            "private": 0,
            "default_branch": "main",
        },
        f"{REPO}/commits": [
            {
                "sha": SHA,
                "commit": {"tree": {"sha": TREE}},
            }
        ],
        f"{REPO}/git/trees/{TREE}": {
            "truncated": False,
            "tree": [
                {
                    "path": "README.md",
                    "type": "blob",
                    "mode": "100644",
                    "sha": BLOB,
                },
                {
                    "path": "CONTRIBUTING.md",
                    "type": "blob",
                },
            ],
        },
        f"{REPO}/git/blobs/{BLOB}": {
            "encoding": "base64",
            "content": base64.b64encode(
                readme.encode()
            ).decode("ascii"),
        },
    }

    calls = []

    def fake(request):
        assert request.method == "GET"
        calls.append(request.url.path)

        return httpx.Response(
            200,
            json=responses[request.url.path],
            headers={"Content-Type": "application/json"},
        )

    # Act
    with httpx.Client(
            transport=httpx.MockTransport(fake)
    ) as client:
        job = _process_job(
            GitHub(
                client,
                base_url=API,
                validate_metadata=validate_metadata,
            )
        )

    # Assert
    assert job.state is JobState.FAILED
    assert job.error is not None
    assert job.error["code"] == "github_unavailable"
    assert job.commit_sha is None
    assert job.report is None
    assert job.history == (
        (None, JobState.CREATED),
        (JobState.CREATED, JobState.FAILED),
    )
    assert calls == [REPO]


@pytest.mark.parametrize("metadata", [
    pytest.param(
        {"private": False, "default_branch": "main"},
        id="public-repository",
    ),
    pytest.param(
        {"private": True, "default_branch": "main"},
        id="private-repository",
    ),
    pytest.param(
        {"private": False, "default_branch": "release/current"},
        id="nested-branch-name",
    ),
    pytest.param(
        {
            "private": False,
            "default_branch": "main",
            "id": 123,
            "description": None,
        },
        id="additional-fields",
    ),
])
def test_validate_metadata_when_content_is_valid_accepts_response(metadata):
    assert validate_metadata(metadata) is None


@pytest.mark.parametrize("metadata", [
    pytest.param(None, id="null-root"),
    pytest.param([], id="array-root"),
    pytest.param("repository", id="string-root"),
    pytest.param(42, id="integer-root"),
    pytest.param({}, id="empty-object"),
    pytest.param(
        {"default_branch": "main"},
        id="missing-private",
    ),
    pytest.param(
        {"private": 0, "default_branch": "main"},
        id="private-zero",
    ),
    pytest.param(
        {"private": 1, "default_branch": "main"},
        id="private-one",
    ),
    pytest.param(
        {"private": "false", "default_branch": "main"},
        id="private-string",
    ),
    pytest.param(
        {"private": None, "default_branch": "main"},
        id="private-null",
    ),
    pytest.param(
        {"private": False},
        id="missing-default-branch",
    ),
    pytest.param(
        {"private": False, "default_branch": None},
        id="branch-null",
    ),
    pytest.param(
        {"private": False, "default_branch": 123},
        id="branch-integer",
    ),
    pytest.param(
        {"private": False, "default_branch": []},
        id="branch-array",
    ),
    pytest.param(
        {"private": False, "default_branch": ""},
        id="empty-branch",
    ),
    pytest.param(
        {"private": False, "default_branch": "   "},
        id="whitespace-branch",
    ),
])
def test_validate_metadata_when_content_is_invalid_raises_error(metadata):
    with pytest.raises(ValueError):
        validate_metadata(metadata)


@pytest.mark.parametrize(("metadata", "expected_error"), [
    pytest.param(
        {"private": False, "default_branch": "release/current"},
        None,
        id="valid-public-repository",
    ),
    pytest.param(
        {"private": True, "default_branch": "main"},
        "github_access_denied",
        id="valid-private-repository",
    ),
    pytest.param(
        {"private": 0, "default_branch": "main"},
        "github_unavailable",
        id="invalid-private-type",
    ),
])
def test_job_with_metadata_validation_and_request_policy(
        metadata, expected_error,
):
    # Arrange
    responses = {
        REPO: metadata,
        f"{REPO}/commits": [
            {"sha": SHA, "commit": {"tree": {"sha": TREE}}},
        ],
        f"{REPO}/git/trees/{TREE}": {
            "truncated": False,
            "tree": [],
        },
    }

    calls = []

    def fake(request):
        assert request.method == "GET"
        calls.append(request.url.path)

        return httpx.Response(
            200,
            json=responses[request.url.path],
        )

    transport = httpx.MockTransport(fake)
    policy = GitHubRequestPolicy(
        transport=transport,
    )

    # Act
    with httpx.Client(transport=transport) as client:
        job = _process_job(
            GitHub(
                client,
                base_url=API,
                validate_metadata=validate_metadata,
                resolve_policy=policy,
            )
        )

    # Assert
    if expected_error is None:
        assert job.state is JobState.DONE
        assert job.error is None
        assert job.commit_sha == SHA
        assert job.report is not None
        assert job.report["compliant"] is False
        assert calls == [
            REPO,
            f"{REPO}/commits",
            f"{REPO}/git/trees/{TREE}",
        ]
    else:
        assert job.state is JobState.FAILED
        assert job.error is not None
        assert job.error["code"] == expected_error
        assert job.commit_sha is None
        assert job.report is None
        assert job.history == (
            (None, JobState.CREATED),
            (JobState.CREATED, JobState.FAILED),
        )
        assert calls == [REPO]
