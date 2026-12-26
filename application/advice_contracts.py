"""Ports for advice on a single finished repository check."""

from typing import Annotated, Literal, Protocol, TypedDict

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

Choice = Literal["accept", "reject"]
Text = Annotated[str, Field(pattern=r"\S")]


class DoneContext(TypedDict):
    state: Literal["done"]
    compliant: bool


class FailedContext(TypedDict):
    state: Literal["failed"]
    error_code: str


AdviceContext = DoneContext | FailedContext


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Evidence(Record):
    field: Literal["state", "compliant", "error_code"]
    value: str | bool


class Advice(Record):
    action: Literal["review_report", "check_github_access", "manual_review"]
    reason: Text
    evidence: list[Evidence] = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)


class Decision(Record):
    choice: Choice
    comment: Text
    decided_at: AwareDatetime


class Proposal(Record):
    proposal_id: Text
    job_id: Text
    advice: Advice
    decision: Decision | None = None


class AdviceTool(Protocol):
    def execute(self, context: AdviceContext) -> object:
        """Return untrusted data. The caller validates schema and evidence."""
        ...


class AdviceRepository(Protocol):
    def get(self, job_id: str) -> Proposal | None: ...

    def save_once(self, job_id: str, advice: Advice) -> Proposal:
        """Atomically insert or return the existing proposal."""
        ...

    def decide(self, proposal_id: str, choice: Choice, comment: str) -> Proposal:
        """Return the first decision on exact replay, otherwise raise DecisionConflict."""
        ...


class AdviceService(Protocol):
    def analyze(self, job_id: str, *, correlation_id: str) -> Proposal: ...

    def get(self, job_id: str) -> Proposal: ...

    def decide(self, proposal_id: str, choice: Choice, comment: str, *, correlation_id: str) -> Proposal: ...


class ProposalNotFound(LookupError):
    pass


class JobNotFinished(Exception):
    pass


class DecisionConflict(Exception):
    pass


class InvalidAdvice(Exception):
    pass


class AdviceTimeout(Exception):
    pass
