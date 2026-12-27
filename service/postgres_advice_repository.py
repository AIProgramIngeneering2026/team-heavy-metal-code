"""PostgreSQL storage for immutable advice and operator decisions."""

from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine, Row

from application.advice_contracts import Advice, Choice, Decision, DecisionConflict, Proposal, ProposalNotFound
from service.db_models import advice_decisions, advice_proposals


_PROPOSAL = select(advice_proposals, advice_decisions).select_from(
    advice_proposals.outerjoin(advice_decisions)
)


def _proposal(row: Row) -> Proposal:
    decision = None
    if row.decided_at is not None:
        decision = Decision(choice=row.choice, comment=row.comment, decided_at=row.decided_at)
    return Proposal(
        proposal_id=row.id, job_id=row.job_id, advice=Advice.model_validate(row.advice), decision=decision,
    )


class PostgresAdviceRepository:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def get(self, job_id: str) -> Proposal | None:
        with self._engine.connect() as connection:
            row = connection.execute(_PROPOSAL.where(advice_proposals.c.job_id == job_id)).one_or_none()
            return _proposal(row) if row is not None else None

    def save_once(self, job_id: str, advice: Advice) -> Proposal:
        with self._engine.begin() as connection:
            connection.execute(
                insert(advice_proposals)
                .values(id=uuid4().hex, job_id=job_id, advice=advice.model_dump(mode="json"))
                .on_conflict_do_nothing(index_elements=[advice_proposals.c.job_id])
            )
            # A separate statement sees the winning insert at READ COMMITTED.
            row = connection.execute(_PROPOSAL.where(advice_proposals.c.job_id == job_id)).one()
            return _proposal(row)

    def decide(self, proposal_id: str, choice: Choice, comment: str) -> Proposal:
        with self._engine.begin() as connection:
            if connection.execute(
                select(advice_proposals.c.id).where(advice_proposals.c.id == proposal_id)
            ).scalar_one_or_none() is None:
                raise ProposalNotFound("Proposal was not found.")

            connection.execute(
                insert(advice_decisions)
                .values(proposal_id=proposal_id, choice=choice, comment=comment)
                .on_conflict_do_nothing(index_elements=[advice_decisions.c.proposal_id])
            )
            row = connection.execute(_PROPOSAL.where(advice_proposals.c.id == proposal_id)).one()
            if (row.choice, row.comment) != (choice, comment):
                raise DecisionConflict("A different decision is already recorded.")
            return _proposal(row)
