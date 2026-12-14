"""The random-entry baseline on a real engine run, persisted with the run (task 4.5).

A ``connors_rsi_mean_rev`` run (RSI(2) dip-buys above the 200-day SMA) on synthetic daily
bars goes through ``BacktestOrchestrator.execute`` with persistence routed to a throwaway
schema. The baseline's re-simulation of the strategy's own trades must agree with the
engine's net P&L within 1 %, and a baseline that fails to save must lose only itself.

Integration tier and ``--forked``: real ``BacktestEngine`` runs.
"""

from contextlib import asynccontextmanager
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.objects import Price, Quantity
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.db.base import Base
from src.db.models.backtest import RunBaseline
from src.db.models.trade import Trade
from src.db.repositories.backtest_repository import BacktestRepository
from src.db.repositories.baseline_repository import BaselineRepository
from src.models.backtest_request import BacktestRequest

pytest.importorskip(
    "src.core.strategies.custom.larry_connors_RSI_mean_rev",
    reason="private strategies submodule not checked out",
)

pytestmark = pytest.mark.integration

INSTRUMENT = TestInstrumentProvider.equity("SPY", "XNAS")
START = pd.Timestamp("2015-01-02", tz="UTC")
DAYS = 900


def _bars() -> list[Bar]:
    """An up-drifting daily series with frequent two-day dips, so RSI(2) entries fire."""
    rng = np.random.default_rng(11)
    bar_type = BarType.from_str(f"{INSTRUMENT.id}-1-DAY-LAST-EXTERNAL")
    returns = rng.normal(0.0006, 0.011, DAYS)
    closes = np.round(150 * np.exp(np.cumsum(returns)), 2)
    bars, prev = [], closes[0]
    for i, close in enumerate(closes):
        open_ = round(prev * (1 + rng.normal(0, 0.002)), 2)
        ts = int((START + pd.Timedelta(days=i)).value)
        bars.append(
            Bar(
                bar_type,
                Price.from_str(f"{open_:.2f}"),
                Price.from_str(f"{max(open_, close) + 0.5:.2f}"),
                Price.from_str(f"{min(open_, close) - 0.5:.2f}"),
                Price.from_str(f"{close:.2f}"),
                Quantity.from_int(5_000_000),
                ts,
                ts,
            )
        )
        prev = close
    return bars


def _request(**kw) -> BacktestRequest:
    fields = dict(
        strategy_type="connors_rsi_mean_rev",
        strategy_path="src.core.strategies.custom.larry_connors_RSI_mean_rev:LarryConnorsRSIMeanRev",
        config_path="src.core.strategies.custom.larry_connors_RSI_mean_rev:ConnorsRSIMeanRevConfig",
        strategy_config={"trade_size": "100"},
        symbol="SPY",
        instrument_id=str(INSTRUMENT.id),
        start_date=START.to_pydatetime(),
        end_date=(START + pd.Timedelta(days=DAYS)).to_pydatetime(),
        bar_type="1-DAY-LAST",
        starting_balance=Decimal("1000000"),
        persist=True,
        baseline_iterations=200,
        baseline_seed=5,
    )
    fields.update(kw)
    return BacktestRequest(**fields)


@pytest.fixture
async def schema_engine(request):
    from src.config import get_settings

    url = get_settings().database_url.replace("postgresql://", "postgresql+asyncpg://")
    worker = getattr(request.config, "workerinput", {}).get("workerid", "master")
    schema = f"test_baseline_{worker}".replace("-", "_")
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
        await conn.execute(text(f"SET search_path TO {schema}"))
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    @asynccontextmanager
    async def session_ctx():
        async with maker() as session:
            await session.execute(text(f"SET search_path TO {schema}"))
            yield session

    yield session_ctx
    async with engine.begin() as conn:
        await conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
    await engine.dispose()


async def _execute(request, monkeypatch, session_ctx):
    from src.core.backtest_orchestrator import BacktestOrchestrator

    monkeypatch.setattr("src.core.backtest_orchestrator.get_session", session_ctx)
    orchestrator = BacktestOrchestrator()
    try:
        return await orchestrator.execute(request, _bars(), INSTRUMENT)
    finally:
        orchestrator.dispose()


@pytest.mark.asyncio
async def test_a_persisted_run_stores_its_baseline_and_reconciles(monkeypatch, schema_engine):
    holdout = (START + pd.Timedelta(days=600)).date()
    result, run_id = await _execute(_request(holdout_start=holdout), monkeypatch, schema_engine)

    assert result.total_trades > 10
    parts = result.baseline["parts"]
    assert [p["part"] for p in parts] == ["in_sample", "out_of_sample"]
    for part in parts:
        assert part["status"] == "ok", part
        assert part["reconciliation"]["gap_pct"] < 1.0, part["reconciliation"]

    async with schema_engine() as session:
        stored = await BaselineRepository(session).find_parts(run_id)
        run = await BacktestRepository(session).find_by_run_id(run_id)
    assert [p["part"] for p in stored] == ["in_sample", "out_of_sample"]
    assert stored[0]["variants"] == parts[0]["variants"]
    assert run.config_snapshot["baseline"] == {
        "iterations": 200,
        "seed": 5,
        "holdout_start": holdout.isoformat(),
    }


@pytest.mark.asyncio
async def test_a_baseline_save_failure_keeps_the_run_and_its_trades(monkeypatch, schema_engine):
    async def broken(self, backtest_run_id, baseline):
        self.session.add(RunBaseline(backtest_run_id=backtest_run_id, part="bogus", status="ok",
                                     iterations=1, seed=0, result={}))  # fmt: skip
        await self.session.flush()  # violates ck_run_baselines_part

    monkeypatch.setattr(BaselineRepository, "save", broken)
    _result, run_id = await _execute(_request(), monkeypatch, schema_engine)

    async with schema_engine() as session:
        run = await BacktestRepository(session).find_by_run_id(run_id)
        assert run is not None and run.execution_status == "success"
        assert run.metrics is not None
        trades = await session.scalar(
            select(func.count()).select_from(Trade).where(Trade.backtest_run_id == run.id)
        )
        baselines = await session.scalar(select(func.count()).select_from(RunBaseline))
    assert trades > 0
    assert baselines == 0


@pytest.mark.asyncio
async def test_no_baseline_stores_nothing(monkeypatch, schema_engine):
    result, run_id = await _execute(_request(baseline_iterations=0), monkeypatch, schema_engine)
    assert result.baseline is None
    async with schema_engine() as session:
        assert await BaselineRepository(session).find_parts(run_id) is None
        run = await BacktestRepository(session).find_by_run_id(run_id)
    assert "baseline" not in run.config_snapshot
