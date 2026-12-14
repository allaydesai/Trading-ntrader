"""Data access for a run's random-entry baseline (async for writers, sync for the MCP)."""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from src.db.models.backtest import BacktestRun, RunBaseline

#: Display order of a run's parts.
PART_ORDER = ("full", "in_sample", "out_of_sample")
#: Settings every stored part carries beside its own result.
_SETTINGS = ("iterations", "seed", "holdout_start", "costs", "fill_model")


def baseline_rows(backtest_run_id: int, baseline: dict[str, Any]) -> list[RunBaseline]:
    """One row per part of ``baseline`` (``simulate_baseline``'s result, or a status-only one).

    Each row's ``result`` is the part merged with the run-wide settings, so a part read back
    on its own still says how it was made.
    """
    settings = {k: baseline.get(k) for k in _SETTINGS if k in baseline}
    holdout = baseline.get("holdout_start")
    return [
        RunBaseline(
            backtest_run_id=backtest_run_id,
            part=part["part"],
            status=part["status"],
            iterations=baseline["iterations"],
            seed=baseline["seed"],
            holdout_start=date.fromisoformat(holdout[:10]) if holdout else None,
            result={**part, **settings},
        )
        for part in baseline["parts"]
    ]


def _parts_of_run(run_id: UUID) -> Select[tuple[RunBaseline]]:
    return (
        select(RunBaseline)
        .join(BacktestRun, BacktestRun.id == RunBaseline.backtest_run_id)
        .where(BacktestRun.run_id == run_id)
    )


def _ordered(rows: list[RunBaseline]) -> list[dict[str, Any]] | None:
    if not rows:
        return None
    rows = sorted(rows, key=lambda r: PART_ORDER.index(r.part))
    return [dict(r.result) for r in rows]


class BaselineRepository:
    """Stores and reads baselines on an async session."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def save(self, backtest_run_id: int, baseline: dict[str, Any]) -> None:
        """Store every part of the run with internal id ``backtest_run_id``."""
        self.session.add_all(baseline_rows(backtest_run_id, baseline))
        await self.session.flush()

    async def find_parts(self, run_id: UUID) -> list[dict[str, Any]] | None:
        """The run's parts in display order, or None when none was stored."""
        rows = (await self.session.execute(_parts_of_run(run_id))).scalars().all()
        return _ordered(list(rows))


class SyncBaselineRepository:
    """Reads baselines on a sync session."""

    def __init__(self, session: Session):
        self.session = session

    def find_parts(self, run_id: UUID) -> list[dict[str, Any]] | None:
        """The run's parts in display order, or None when none was stored."""
        rows = self.session.execute(_parts_of_run(run_id)).scalars().all()
        return _ordered(list(rows))
