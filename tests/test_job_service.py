import pytest

from application.errors import (
    IdempotencyConflictError,
    InvalidJobParametersError,
    JobNotFoundError,
)
from application.job_service import RepositoryJobService
from core.job import JobState
from service.memory_repository import InMemoryJobRepository


URL = "https://github.com/example/coursework"


@pytest.fixture
def repository():
    return InMemoryJobRepository()


@pytest.fixture
def service(repository):
    return RepositoryJobService(repository)


def test_create_job_is_persisted(service, repository):
    result = service.create_job(
        repository_url=URL,
        profile="basic",
        idempotency_key="key-1",
    )

    assert result.created is True
    assert result.job.state is JobState.CREATED
    assert result.job.report is None
    assert result.job.error is None

    stored = repository.get(result.job.id)

    assert stored is not None
    assert stored.job.params == {
        "repository_url": URL,
        "profile": "basic",
    }
    assert stored.job.idempotency_key == "key-1"
    assert service.get_job(result.job.id) == result.job


def test_identical_request_returns_existing_job(service, repository):
    params = {
        "repository_url": URL,
        "profile": "basic",
        "idempotency_key": "key-1",
    }

    first = service.create_job(**params)
    repeated = service.create_job(**params)

    assert first.created is True
    assert repeated.created is False
    assert repeated.job == first.job
    assert len(repository.list_by_state(JobState.CREATED)) == 1


def test_conflicting_request_does_not_modify_job(service, repository):
    first = service.create_job(
        repository_url=URL,
        profile="basic",
        idempotency_key="key-1",
    )

    with pytest.raises(IdempotencyConflictError):
        service.create_job(
            repository_url="https://github.com/example/another",
            profile="basic",
            idempotency_key="key-1",
        )

    assert service.get_job(first.job.id) == first.job
    assert repository.get(first.job.id).job.params == {
        "repository_url": URL,
        "profile": "basic",
    }
    assert len(repository.list_by_state(JobState.CREATED)) == 1


def test_unknown_job(service):
    with pytest.raises(JobNotFoundError):
        service.get_job("missing-job")


@pytest.mark.parametrize("changes, field", [
    ({"repository_url": ""}, "repository_url"),
    ({"repository_url": "http://github.com/example/repo"}, "repository_url"),
    ({"repository_url": "https://example.com/repo"}, "repository_url"),
    ({"profile": "unknown"}, "profile"),
    ({"idempotency_key": ""}, "Idempotency-Key"),
    ({"idempotency_key": "   "}, "Idempotency-Key"),
    ({"idempotency_key": "x" * 129}, "Idempotency-Key"),
    ({"idempotency_key": "key\x00invalid"}, "Idempotency-Key"),
])
def test_invalid_request_does_not_create_job(
    service, repository, changes, field,
):
    params = {
        "repository_url": URL,
        "profile": "basic",
        "idempotency_key": "key-1",
    }

    with pytest.raises(InvalidJobParametersError) as error:
        service.create_job(**(params | changes))

    assert field in error.value.fields
    assert repository.list_by_state(JobState.CREATED) == []