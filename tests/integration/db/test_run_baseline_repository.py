"""A run's random-entry baseline has a table of its own: one row per part of the window."""

from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from src.db.models.backtest import BacktestRun, RunBaseline
from src.db.repositories.backtest_repository import BacktestRepository
from src.db.repositories.baseline_repository import BaselineRepository

BASELINE = {
    "iterations": 200,
    "seed": 7,
    "holdout_start": "2024-01-15T00:00:00+00:00",
    "costs": {"multiplier": 1.0},
    "fill_model": "default",
    "parts": [
        {"part": "in_sample", "status": "ok", "trades": 3, "variants": {"random_long": {}}},
        {"part": "out_of_sample", "status": "no_trades", "reason": "none"},
    ],
}


async def _run(session) -> BacktestRun:
    return await BacktestRepository(session).create_backtest_run(
        run_id=uuid4(),
        strategy_name="Sma Crossover",
        strategy_type="sma_crossover",
        instrument_symbol="AAPL",
        start_date=datetime(2024, 1, 1, tzinfo=timezone.utc),
        end_date=datetime(2024, 1, 31, tzinfo=timezone.utc),
        initial_capital=Decimal("100000"),
        data_source="mock",
        execution_status="success",
        execution_duration_seconds=Decimal("1"),
        config_snapshot={"strategy_path": "a.b:C", "config_path": "a.b:D"},
    )


async def test_a_saved_baseline_reads_back_part_by_part(db_session):
    run = await _run(db_session)
    repository = BaselineRepository(db_session)

    await repository.save(run.id, BASELINE)

    parts = await repository.find_parts(run.run_id)
    assert [p["part"] for p in parts] == ["in_sample", "out_of_sample"]
    assert parts[0]["status"] == "ok" and parts[0]["trades"] == 3
    assert parts[0]["iterations"] == 200 and parts[0]["seed"] == 7
    assert parts[1]["reason"] == "none"
    rows = (await db_session.execute(select(RunBaseline))).scalars().all()
    assert {r.holdout_start for r in rows} == {date(2024, 1, 15)}
    assert {r.status for r in rows} == {"ok", "no_trades"}


async def test_a_run_without_a_baseline_reads_as_none(db_session):
    run = await _run(db_session)
    assert await BaselineRepository(db_session).find_parts(run.run_id) is None


async def test_one_row_per_run_and_part(db_session):
    run = await _run(db_session)
    repository = BaselineRepository(db_session)
    await repository.save(run.id, BASELINE)
    with pytest.raises(IntegrityError):
        await repository.save(run.id, BASELINE)


async def test_status_must_be_known(db_session):
    run = await _run(db_session)
    bad = {**BASELINE, "parts": [{"part": "full", "status": "maybe"}]}
    with pytest.raises(IntegrityError):
        await BaselineRepository(db_session).save(run.id, bad)


async def test_deleting_the_run_deletes_its_baseline(db_session):
    run = await _run(db_session)
    await BaselineRepository(db_session).save(run.id, BASELINE)

    await db_session.execute(delete(BacktestRun).where(BacktestRun.id == run.id))

    remaining = await db_session.scalar(select(func.count()).select_from(RunBaseline))
    assert remaining == 0


def test_sync_reader_matches(sync_db_session):
    from src.db.repositories.baseline_repository import SyncBaselineRepository

    assert SyncBaselineRepository(sync_db_session).find_parts(uuid4()) is None
