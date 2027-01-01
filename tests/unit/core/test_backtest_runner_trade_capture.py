"""``MinimalBacktestRunner._persist_backtest_results``: how trades are captured.

Pins the behaviour of the trade-capture step (savepoint, failure contained, count logged) and
that the validated annotations reach ``save_trades_from_positions``.
"""

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pandas as pd
import pytest

from src.core.backtest_runner import MinimalBacktestRunner
from src.models.backtest_result import BacktestResult

pytestmark = pytest.mark.unit

START = datetime(2024, 1, 1, tzinfo=timezone.utc)
END = datetime(2024, 1, 3, tzinfo=timezone.utc)


class _Session:
    """An async session double that records the savepoints and commits."""

    def __init__(self) -> None:
        self.savepoints = 0
        self.committed = False

    @asynccontextmanager
    async def begin_nested(self):
        self.savepoints += 1
        yield

    async def commit(self) -> None:
        self.committed = True


@pytest.fixture
def harness():
    """A runner on a mocked engine, a recording session and a mocked persistence service."""
    session = _Session()

    @asynccontextmanager
    async def get_session():
        yield session

    service = Mock()
    service.save_backtest_results = AsyncMock(return_value=Mock(id=7))
    service.save_trades_from_positions = AsyncMock(return_value=2)
    with (
        patch("src.core.backtest_runner.get_settings") as settings,
        patch("src.core.backtest_runner.get_session", get_session),
        patch("src.core.backtest_runner.BacktestRepository"),
        patch("src.core.backtest_runner.BacktestPersistenceService", return_value=service),
        patch("src.core.backtest_runner.store_equity_curve", new_callable=AsyncMock),
    ):
        settings.return_value = Mock(default_balance=100000.0, catalog_path="./data/catalog")
        runner = MinimalBacktestRunner()
        engine = MagicMock()
        engine.cache.instruments.return_value = []
        engine.portfolio.analyzer.position_returns.return_value = pd.Series(
            [0.01], index=pd.date_range("2024-01-01", periods=1)
        )
        runner.engine = engine
        yield runner, engine, session, service


async def _persist(runner, **kwargs):
    return await runner._persist_backtest_results(
        result=BacktestResult(
            total_return=0.0,
            total_trades=0,
            winning_trades=0,
            losing_trades=0,
            final_balance=100000.0,
        ),
        strategy_name="Test",
        strategy_type="test",
        instrument_symbol="AAPL",
        start_date=START,
        end_date=END,
        execution_duration_seconds=Decimal("1"),
        strategy_config={},
        **kwargs,
    )


def _positions() -> pd.DataFrame:
    return pd.DataFrame({"opening_order_id": ["O-1", "O-2"]})


async def test_trades_are_saved_in_a_savepoint_with_the_annotations(harness):
    runner, engine, session, service = harness
    engine.trader.generate_positions_report.return_value = _positions()
    annotations = {"O-1": {"regime": "trend"}}

    run_id = await _persist(runner, annotations=annotations)

    assert run_id is not None
    assert session.savepoints == 1
    assert session.committed
    kwargs = service.save_trades_from_positions.call_args.kwargs
    assert kwargs["backtest_run_id"] == 7
    assert kwargs["annotations"] == annotations
    assert kwargs["positions_report_df"] is engine.trader.generate_positions_report.return_value


async def test_annotations_default_to_none(harness):
    runner, engine, _session, service = harness
    engine.trader.generate_positions_report.return_value = _positions()

    await _persist(runner)

    assert service.save_trades_from_positions.call_args.kwargs["annotations"] is None


async def test_a_failed_trade_save_is_contained_and_the_run_is_still_committed(harness):
    runner, engine, session, service = harness
    engine.trader.generate_positions_report.return_value = _positions()
    service.save_trades_from_positions.side_effect = RuntimeError("flush failed")

    run_id = await _persist(runner, annotations={})

    assert run_id is not None
    assert session.committed


async def test_an_empty_positions_report_saves_nothing_and_still_commits(harness):
    runner, engine, session, service = harness
    engine.trader.generate_positions_report.return_value = pd.DataFrame()

    run_id = await _persist(runner, annotations={"O-1": {}})

    assert run_id is not None
    assert session.committed
    service.save_trades_from_positions.assert_not_called()


async def test_a_run_without_an_engine_skips_trade_capture(harness):
    runner, _engine, session, service = harness
    runner.engine = None

    run_id = await _persist(runner)

    assert run_id is not None
    assert session.committed
    service.save_trades_from_positions.assert_not_called()
