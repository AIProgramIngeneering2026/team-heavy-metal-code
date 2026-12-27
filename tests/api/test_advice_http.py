from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import create_autospec

import pytest
import yaml
from fastapi.testclient import TestClient
from jsonschema import Draft4Validator, FormatChecker
from pydantic import ValidationError

from api.app import create_app
from application.advice_contracts import (
    Advice, AdviceService, AdviceTimeout, Decision, DecisionConflict, InvalidAdvice,
    JobNotFinished, Proposal, ProposalNotFound,
)
from application.errors import JobNotFoundError

URL = "/jobs/j1/advice"
DECIDE = "/proposals/p1/decision"
PAYLOAD = {"choice": "accept", "comment": "Check access"}
DATA = {
    "action": "check_github_access", "reason": "GitHub unavailable",
    "evidence": [{"field": "error_code", "value": "github_unavailable"}], "confidence": 0.8,
}


@pytest.fixture
def service():
    return create_autospec(AdviceService, instance=True)


@pytest.fixture
def client(service):
    with TestClient(create_app(advice_service=service)) as http:
        yield http


@pytest.fixture(scope="module")
def contract():
    path = Path(__file__).resolve().parents[2] / "docs/api/openapi.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))["components"]


@pytest.mark.parametrize("choice,status", [("accept", "accepted"), ("reject", "rejected")])
def test_explicit_analysis_read_and_decision(client, service, contract, choice, status):
    pending = Proposal(job_id="j1", proposal_id="p1", advice=Advice(**DATA))
    service.analyze.return_value = service.get.return_value = pending
    decision = Decision(choice=choice, comment="Check access", decided_at=datetime.now(timezone.utc))
    service.decide.return_value = pending.model_copy(update={"decision": decision})

    analysis = client.post(URL)
    read = client.get(URL)
    result = client.post(DECIDE, json={**PAYLOAD, "choice": choice})

    assert analysis.json() == read.json() == {
        "job_id": "j1", "proposal_id": "p1", "advice": DATA, "status": "pending",
    }
    assert result.json()["status"] == status
    assert result.json()["decision"] == decision.model_dump(mode="json")
    service.analyze.assert_called_once_with("j1", correlation_id=analysis.headers["x-correlation-id"])
    service.get.assert_called_once_with("j1")
    service.decide.assert_called_once_with("p1", choice, "Check access", correlation_id=result.headers["x-correlation-id"])
    assert analysis.headers["x-correlation-id"] != result.headers["x-correlation-id"]
    schema = {**contract["schemas"]["ProposalResponse"], "components": contract}
    for response in (analysis, read, result):
        assert response.status_code == 200
        Draft4Validator(schema, format_checker=FormatChecker()).validate(response.json())


@pytest.fixture(scope="module")
def error_validator(contract):
    schema = {**contract["schemas"]["ErrorResponse"], "components": contract}
    return Draft4Validator(schema, format_checker=FormatChecker())


@pytest.mark.parametrize("changes", [
    {"choice": "auto"}, {"comment": "  "}, {"comment": 1}, {"decided_at": "now"}, {"job_id": "j2"},
])
def test_invalid_decision_never_reaches_service(client, service, changes, error_validator):
    response = client.post(DECIDE, json={**PAYLOAD, **changes})
    assert response.status_code == 422
    error_validator.validate(response.json())
    service.decide.assert_not_called()


@pytest.mark.parametrize("method,error,status,code", [
    ("analyze", JobNotFoundError, 404, "job_not_found"),
    ("analyze", JobNotFinished, 409, "job_not_finished"),
    ("analyze", InvalidAdvice, 502, "invalid_advice"),
    ("analyze", AdviceTimeout, 504, "advice_timeout"),
    ("get", ProposalNotFound, 404, "proposal_not_found"),
    ("decide", ProposalNotFound, 404, "proposal_not_found"),
    ("decide", DecisionConflict, 409, "decision_conflict"),
])
def test_public_errors(client, service, method, error, status, code, error_validator):
    getattr(service, method).side_effect = error("private")
    response = {"analyze": lambda: client.post(URL), "get": lambda: client.get(URL),
                "decide": lambda: client.post(DECIDE, json=PAYLOAD)}[method]()
    assert response.status_code == status
    error_validator.validate(response.json())
    assert response.json()["error"]["code"] == code
    assert "private" not in response.text


def test_analysis_cannot_supply_a_decision(client, service, error_validator):
    response = client.post(URL, json=PAYLOAD)
    assert response.status_code == 400
    error_validator.validate(response.json())
    service.analyze.assert_not_called()


@pytest.mark.parametrize("patch", [
    {"action": "restart"}, {"reason": " "}, {"evidence": []}, {"confidence": 1.1},
    {"confidence": True}, {"decision": "accept"}, {"state": "done"},
])
def test_advice_schema_is_closed(patch):
    with pytest.raises(ValidationError):
        Advice.model_validate({**DATA, **patch})


def test_missing_service_is_explicit(error_validator):
    with TestClient(create_app()) as client:
        response = client.post(URL)
        assert response.status_code == 503
        error_validator.validate(response.json())


@pytest.mark.parametrize("body,media,status", [
    ("{", "application/json", 400),
    ("{}", "text/plain", 415),
    (" " * 65537, "application/json", 413),
])
def test_decision_body_limits(client, service, body, media, status, error_validator):
    response = client.post(DECIDE, content=body, headers={"Content-Type": media})
    assert response.status_code == status
    error_validator.validate(response.json())
    service.decide.assert_not_called()
