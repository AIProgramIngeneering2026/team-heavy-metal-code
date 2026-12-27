"""Application use cases for advisory analysis of an existing terminal Job."""

from concurrent.futures import ThreadPoolExecutor
import logging
from math import isfinite
from threading import BoundedSemaphore
from time import monotonic

from pydantic import ValidationError

from core.job import JobState

from .advice_contracts import (
    Advice, AdviceContext, AdviceRepository, AdviceTimeout, AdviceTool, Choice,
    InvalidAdvice, JobNotFinished, Proposal, ProposalNotFound,
)
from .contracts import JobService, JobView
from .events import log_event


ADVICE_TIMEOUT = 2.0
MAX_ADVICE_WORKERS = 4


def _build_context(job: JobView) -> AdviceContext:
    """Project only permitted primitive values, never the entire report/error."""
    if job.state is JobState.DONE:
        compliant = job.report.get("compliant") if isinstance(job.report, dict) else None
        if type(compliant) is not bool:
            raise InvalidAdvice("Job report has no valid compliant flag.")
        return {"state": "done", "compliant": compliant}
    if job.state is JobState.FAILED:
        error_code = job.error.get("code") if isinstance(job.error, dict) else None
        if type(error_code) is not str or not error_code.strip():
            raise InvalidAdvice("Job error has no valid code.")
        return {"state": "failed", "error_code": error_code}
    raise JobNotFinished("Job has not finished.")


class _InvalidEvidence(InvalidAdvice):
    """A well-formed fact is missing from the input or contradicts it."""


def _validate_advice(raw: object, context: AdviceContext) -> Advice:
    """Validate the raw response and verify facts against the original input."""
    # Only accept a raw object with raw nested facts; an already-constructed
    # Pydantic instance could otherwise bypass model validation.
    if type(raw) is not dict:
        raise InvalidAdvice("Tool response must be an object.")
    evidence = raw.get("evidence")
    if type(evidence) is not list or any(type(fact) is not dict for fact in evidence):
        raise InvalidAdvice("Tool evidence must be a list of objects.")
    try:
        advice = Advice.model_validate(raw)
    except ValidationError:
        # Do not expose untrusted values embedded in Pydantic's exception.
        raise InvalidAdvice("Tool response failed schema validation.") from None
    for fact in advice.evidence:
        if fact.field not in context:
            raise _InvalidEvidence("Tool evidence refers to an unavailable field.")
        expected = context[fact.field]
        if type(fact.value) is not type(expected) or fact.value != expected:
            raise _InvalidEvidence("Tool evidence does not match the Job context.")
    return advice


class RepositoryAdviceService:
    """Read Jobs, validate Tool responses, and delegate writes to the advice port.

    The bounded pool limits outstanding Tool calls; timeout does not terminate a
    running Python thread, but its eventual result cannot reach persistence.
    The mock must remain side-effect-free. The composition root closes the pool.
    """

    def __init__(
        self, job_service: JobService, repository: AdviceRepository, tool: AdviceTool,
        *, timeout: float = ADVICE_TIMEOUT,
    ) -> None:
        if isinstance(timeout, bool) or not isfinite(timeout) or timeout <= 0:
            raise ValueError("Advice timeout must be positive and finite.")
        self._jobs = job_service
        self._repository = repository
        self._tool = tool
        self._timeout = timeout
        self._slots = BoundedSemaphore(MAX_ADVICE_WORKERS)
        self._pool = ThreadPoolExecutor(max_workers=MAX_ADVICE_WORKERS, thread_name_prefix="advice")

    def close(self) -> None:
        """Release executor resources when the application stops."""
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _execute(self, context: AdviceContext) -> object:
        deadline = monotonic() + self._timeout
        if not self._slots.acquire(timeout=self._timeout):
            raise AdviceTimeout("Advice Tool capacity is exhausted.")
        try:
            if monotonic() >= deadline:
                raise AdviceTimeout("Advice Tool capacity is exhausted.")
            # The Tool may mutate its own copy, but never the validation input.
            future = self._pool.submit(self._tool.execute, context.copy())
        except BaseException:
            self._slots.release()
            raise
        future.add_done_callback(lambda _: self._slots.release())
        try:
            raw = future.result(timeout=max(0.0, deadline - monotonic()))
            if monotonic() > deadline:
                raise TimeoutError
            return raw
        except (TimeoutError, AdviceTimeout):
            future.cancel()
            raise AdviceTimeout("Advice Tool timed out.") from None
        except Exception:
            raise InvalidAdvice("Advice Tool failed to produce a response.") from None

    def analyze(self, job_id: str, *, correlation_id: str) -> Proposal:
        job = self._jobs.get_job(job_id)
        if job.state not in (JobState.DONE, JobState.FAILED):
            raise JobNotFinished("Job has not finished.")
        existing = self._repository.get(job_id)
        if existing is None:
            reason = "invalid_job_context"
            try:
                context = _build_context(job)
                reason = "tool_failure"
                raw = self._execute(context)
                reason = "invalid_schema"
                advice = _validate_advice(raw, context)
            except (InvalidAdvice, AdviceTimeout) as exc:
                if isinstance(exc, _InvalidEvidence):
                    reason = "evidence_mismatch"
                elif isinstance(exc, AdviceTimeout):
                    reason = "timeout"
                log_event(
                    "advice_failed", level=logging.WARNING, job_id=job.id,
                    correlation_id=correlation_id, reason=reason,
                )
                raise
            existing = self._repository.save_once(job_id, advice)
        log_event("advice_analyzed", job_id=existing.job_id, proposal_id=existing.proposal_id,
                  correlation_id=correlation_id)
        return existing

    def get(self, job_id: str) -> Proposal:
        self._jobs.get_job(job_id)
        proposal = self._repository.get(job_id)
        if proposal is None:
            raise ProposalNotFound("Proposal was not found.")
        return proposal

    def decide(
        self, proposal_id: str, choice: Choice, comment: str, *, correlation_id: str,
    ) -> Proposal:
        # This service must not execute recommendations, even after acceptance.
        proposal = self._repository.decide(proposal_id, choice, comment)
        log_event("advice_decided", job_id=proposal.job_id, proposal_id=proposal.proposal_id,
                  correlation_id=correlation_id, choice=choice)
        return proposal
