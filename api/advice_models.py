"""HTTP input and output for operator decisions."""

from typing import Literal

from application.advice_contracts import Choice, Proposal, Text

from .models import ApiModel


class DecisionRequest(ApiModel):
    choice: Choice
    comment: Text


class ProposalResponse(Proposal):
    status: Literal["pending", "accepted", "rejected"]

    @classmethod
    def from_proposal(cls, proposal: Proposal) -> "ProposalResponse":
        decision = proposal.decision
        status = "pending" if decision is None else {"accept": "accepted", "reject": "rejected"}[decision.choice]
        return cls(**proposal.model_dump(), status=status)
