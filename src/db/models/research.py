"""Research studies: the record behind the research MCP's honest-research loop.

A **study** is one research question about one idea: its strategy, instruments,
parameter space, a data split whose out-of-sample window is locked when the study
is created, the gates it must pass and a trial budget. Every job the MCP runs for
a study is a **trial** in its ledger; a **candidate** is a parameter set frozen
from exploration, and never changes afterwards; **events** are the append-only
record of every decision (budget extensions, overrides, status changes).

Runs are linked by ``run_id`` (the business UUID), like
``backtest_runs.reproduced_from_run_id``: a trial exists before its run does.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.db.base import Base, TimestampMixin
from src.models.backtest_request import DEFAULT_FILL_MODEL, FILL_MODELS

#: Study statuses. ``exploring`` → ``frozen`` → ``tested`` → ``promoted`` forward;
#: ``rejected`` and ``parked`` are the recorded ways out.
STUDY_STATUSES = ("exploring", "frozen", "tested", "promoted", "rejected", "parked")
#: What a trial was for. Only ``in_sample`` counts against the budget (sweep members are
#: in-sample trials). ``walk_forward``, ``breadth`` and ``cost_stress`` arrived with phase 4:
#: robustness runs of a frozen candidate, never counted, never freezable.
TRIAL_ROLES = (
    "in_sample",
    "benchmark",
    "out_of_sample",
    "reproduction",
    "walk_forward",
    "breadth",
    "cost_stress",
)
#: ``pending`` until its job ends; then ``completed`` (run saved) or ``void``.
TRIAL_STATES = ("pending", "completed", "void")
#: What an analysis is: a batch of runs (sweep, walk_forward, breadth, cost_stress) or a
#: computation over stored runs (sensitivity, monte_carlo).
ANALYSIS_KINDS = (
    "sweep",
    "sensitivity",
    "monte_carlo",
    "walk_forward",
    "breadth",
    "cost_stress",
    "portfolio",  # phase 5a: computed from stored curves, completed at once
)
#: ``pending`` while member runs are outstanding; ``completed`` once its result is written
#: (exactly once); ``void`` when no member produced a run.
ANALYSIS_STATUSES = ("pending", "completed", "void")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _fill_model() -> Mapped[str]:
    """``default`` or ``gap_aware``; rows from before the column ran on ``default``."""
    return mapped_column(
        String(20), nullable=False, default=DEFAULT_FILL_MODEL, server_default=DEFAULT_FILL_MODEL
    )


def _study_fk() -> Mapped[int]:
    return mapped_column(
        BigInteger, ForeignKey("research_studies.id", ondelete="CASCADE"), nullable=False
    )


class ResearchStudy(Base, TimestampMixin):
    """One research question, its locked holdout, its gates and its trial budget."""

    __tablename__ = "research_studies"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    study_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), unique=True, nullable=False, default=uuid4, index=True
    )
    slug: Mapped[str] = mapped_column(String(81), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    hypothesis: Mapped[str] = mapped_column(Text, nullable=False)
    strategy_type: Mapped[str] = mapped_column(String(100), nullable=False)
    symbols: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    timeframe: Mapped[str] = mapped_column(String(20), nullable=False)
    catalog: Mapped[str] = mapped_column(String(100), nullable=False)
    starting_balance: Mapped[Decimal] = mapped_column(Numeric(20, 2), nullable=False)
    #: How every run of the study fills its orders; fixed when the study is opened.
    fill_model: Mapped[str] = _fill_model()
    param_space: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    is_start: Mapped[date] = mapped_column(Date, nullable=False)
    is_end: Mapped[date] = mapped_column(Date, nullable=False)
    oos_start: Mapped[date] = mapped_column(Date, nullable=False)
    oos_end: Mapped[date] = mapped_column(Date, nullable=False)
    pass_criteria: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    trial_budget: Mapped[int] = mapped_column(Integer, nullable=False)
    current_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="exploring")
    status_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    contaminated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    contamination_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    tags: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("is_start <= is_end", name="chk_study_in_sample"),
        CheckConstraint("oos_start <= oos_end", name="chk_study_out_of_sample"),
        CheckConstraint("is_end < oos_start", name="chk_study_holdout_after"),
        CheckConstraint("trial_budget > 0", name="chk_study_budget"),
        CheckConstraint(_in("status", STUDY_STATUSES), name="chk_study_status"),
        CheckConstraint(_in("fill_model", FILL_MODELS), name="chk_study_fill_model"),
        Index("idx_research_studies_status", "status"),
    )


class ResearchCandidate(Base):
    """A parameter set frozen from exploration. Immutable: never updated or deleted."""

    __tablename__ = "research_candidates"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    candidate_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), unique=True, nullable=False, default=uuid4
    )
    study_pk: Mapped[int] = _study_fk()
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    source_run_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    strategy_type: Mapped[str] = mapped_column(String(100), nullable=False)
    symbol: Mapped[str] = mapped_column(String(50), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(20), nullable=False)
    catalog: Mapped[str] = mapped_column(String(100), nullable=False)
    params: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    starting_balance: Mapped[Decimal] = mapped_column(Numeric(20, 2), nullable=False)
    fill_seed: Mapped[int] = mapped_column(Integer, nullable=False)
    #: The source run's, and part of ``candidate_hash`` when it is not the default.
    fill_model: Mapped[str] = _fill_model()
    git_commit: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    git_dirty: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    strategies_commit: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    candidate_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # Why beating buy-and-hold on whichever metric it beats is worth it: G1 needs it.
    benchmark_rationale: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    frozen_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("study_pk", "version", name="uq_candidate_version"),
        CheckConstraint(_in("fill_model", FILL_MODELS), name="chk_candidate_fill_model"),
    )


class ResearchAnalysis(Base, TimestampMixin):
    """A robustness analysis of a study (phase 4): what was asked and, once, its result.

    A batch analysis (sweep, walk-forward, breadth, cost stress) owns the trials
    submitted for it through ``ResearchTrial.analysis_pk`` and is ``pending`` until
    they have all settled; a computed analysis (sensitivity, Monte Carlo) is written
    ``completed`` at once. A result is never rewritten: a new request is a new row.
    """

    __tablename__ = "research_analyses"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    analysis_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), unique=True, nullable=False, default=uuid4
    )
    study_pk: Mapped[int] = _study_fk()
    candidate_pk: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("research_candidates.id", ondelete="CASCADE"), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    request: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    result: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONB, nullable=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True))

    __table_args__ = (
        CheckConstraint(_in("kind", ANALYSIS_KINDS), name="chk_analysis_kind"),
        CheckConstraint(_in("status", ANALYSIS_STATUSES), name="chk_analysis_status"),
        Index("idx_research_analyses_study", "study_pk", "id"),
    )


class ResearchTrial(Base, TimestampMixin):
    """One job in a study's ledger, recorded when it is submitted."""

    __tablename__ = "research_trials"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    study_pk: Mapped[int] = _study_fk()
    candidate_pk: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("research_candidates.id", ondelete="CASCADE"), nullable=True
    )
    #: The batch analysis this trial was submitted for (sweep, walk-forward, breadth, cost stress).
    analysis_pk: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("research_analyses.id", ondelete="SET NULL"), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    job_id: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    run_id: Mapped[Optional[UUID]] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    counted: Mapped[bool] = mapped_column(Boolean, nullable=False)
    strategy_type: Mapped[str] = mapped_column(String(100), nullable=False)
    symbol: Mapped[str] = mapped_column(String(50), nullable=False)
    params: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    config_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    start: Mapped[date] = mapped_column(Date, nullable=False)
    end: Mapped[date] = mapped_column(Date, nullable=False)
    override_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    settled_at: Mapped[Optional[datetime]] = mapped_column(TIMESTAMP(timezone=True))

    __table_args__ = (
        CheckConstraint(_in("role", TRIAL_ROLES), name="chk_trial_role"),
        CheckConstraint(_in("state", TRIAL_STATES), name="chk_trial_state"),
        Index("idx_research_trials_study", "study_pk", "id"),
        Index("idx_research_trials_run", "run_id"),
        Index("idx_research_trials_analysis", "analysis_pk"),
    )


class ResearchStudyEvent(Base, TimestampMixin):
    """An append-only record of a decision on a study, with its reason."""

    __tablename__ = "research_study_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    study_pk: Mapped[int] = _study_fk()
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)

    __table_args__ = (Index("idx_research_study_events_study", "study_pk", "id"),)


class ImmutableRecordError(RuntimeError):
    """Raised when code tries to change a frozen candidate or a recorded event."""


@event.listens_for(ResearchCandidate, "before_update")
@event.listens_for(ResearchStudyEvent, "before_update")
def _refuse_update(_mapper: Any, _connection: Any, target: Any) -> None:
    raise ImmutableRecordError(f"{type(target).__name__} rows are immutable once written")
