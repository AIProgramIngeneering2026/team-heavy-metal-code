"""Explicit analysis, read-only lookup and operator decision."""

from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from application.advice_contracts import (
    AdviceService, AdviceTimeout, DecisionConflict, InvalidAdvice, JobNotFinished,
    Proposal, ProposalNotFound,
)


from .advice_models import DecisionRequest, ProposalResponse
from .errors import error_response
from .models import ErrorResponse


class AdviceUnavailable(Exception):
    pass


ERRORS = {
    ProposalNotFound: (404, "proposal_not_found", "Proposal was not found."),
    JobNotFinished: (409, "job_not_finished", "Job has not finished."),
    DecisionConflict: (409, "decision_conflict", "A different decision is already recorded."),
    InvalidAdvice: (502, "invalid_advice", "Tool response failed validation."),
    AdviceUnavailable: (503, "advice_unavailable", "Advice service is unavailable."),
    AdviceTimeout: (504, "advice_timeout", "Tool timed out."),
}


async def advice_error(request: Request, exc: Exception):
    return error_response(*next(details for error, details in ERRORS.items() if isinstance(exc, error)))


def get_service(request: Request) -> AdviceService:
    service = request.app.state.advice_service
    if service is None:
        raise AdviceUnavailable
    return service


Service = Annotated[AdviceService, Depends(get_service)]
router = APIRouter()


def errors(*codes: int):
    return {code: {"model": ErrorResponse} for code in (404, 500, 503, *codes)}


def present(request: Request, proposal: Proposal) -> ProposalResponse:
    request.state.job_id = proposal.job_id
    request.state.proposal_id = proposal.proposal_id
    return ProposalResponse.from_proposal(proposal)


@router.post(
    "/jobs/{job_id}/advice", response_model=ProposalResponse, response_model_exclude_none=True,
    operation_id="analyzeJob", responses=errors(400, 409, 502, 504),
)
async def analyze(request: Request, job_id: str, service: Service) -> ProposalResponse | JSONResponse:
    request.state.operation = "analyze_job"
    request.state.job_id = job_id
    async for chunk in request.stream():
        if chunk:
            return error_response(400, "unexpected_body", "Analysis requires no request body.")

    proposal = await run_in_threadpool(service.analyze, job_id, correlation_id=request.state.correlation_id)
    return present(request, proposal)


@router.get("/jobs/{job_id}/advice", response_model_exclude_none=True, operation_id="getAdvice", responses=errors())
def read(request: Request, job_id: str, service: Service) -> ProposalResponse:
    request.state.operation = "get_advice"
    request.state.job_id = job_id
    return present(request, service.get(job_id))


@router.post("/proposals/{proposal_id}/decision", response_model_exclude_none=True, operation_id="recordDecision",
             responses=errors(400, 409, 413, 415, 422))
def decide(request: Request, proposal_id: str, payload: DecisionRequest, service: Service) -> ProposalResponse:
    request.state.operation = "record_decision"
    request.state.proposal_id = proposal_id
    proposal = service.decide(
        proposal_id, payload.choice, payload.comment, correlation_id=request.state.correlation_id,
    )
    return present(request, proposal)


def install_advice(app: FastAPI, service: AdviceService | None):
    app.state.advice_service = service
    for error in ERRORS:
        app.add_exception_handler(error, advice_error)
    app.include_router(router)
