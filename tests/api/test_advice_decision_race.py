from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient

from core.job import Job, JobState
from service.postgres_repository import PostgresJobRepository
from service.runtime import create_runtime_app


def test_winning_decision_can_be_replayed_after_concurrent_conflict(migrated_db):
    _, engine = migrated_db
    repository = PostgresJobRepository(engine)
    job = Job(operation="check_repository", params={"profile": "basic"})
    repository.create_if_absent(job)
    job.fail({"code": "github_unavailable"})
    repository.save(job, expected_state=JobState.CREATED)

    with TestClient(create_runtime_app(engine.url)) as client:
        advice_url = f"/jobs/{job.id}/advice"
        analysis = client.post(advice_url)
        assert analysis.status_code == 200
        decision_url = f"/proposals/{analysis.json()['proposal_id']}/decision"
        barrier = Barrier(2)

        def submit(payload):
            barrier.wait(timeout=5)
            return client.post(decision_url, json=payload)

        payloads = [
            {"choice": "accept", "comment": "Check GitHub access"},
            {"choice": "reject", "comment": "Investigate locally"},
        ]
        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(submit, payloads))

        assert sorted(response.status_code for response in responses) == [200, 409]
        winner_index = next(index for index, response in enumerate(responses) if response.status_code == 200)
        winner = responses[winner_index].json()
        read = client.get(advice_url)
        assert read.status_code == 200
        assert read.json() == winner
        replay = client.post(decision_url, json=payloads[winner_index])
        assert replay.status_code == 200
        assert replay.json() == winner
