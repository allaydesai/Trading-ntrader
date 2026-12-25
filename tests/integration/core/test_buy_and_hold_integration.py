"""Buy-and-hold benchmark runs through the real engine (research MCP phase 1).

The benchmark must be scored by the same metric code as any strategy, so it has
to end the run flat: an open position at the end would leave its gain out of the
account balance. Requires --forked (Nautilus C/Rust extension isolation).
"""

from datetime import datetime, timezone
from decimal import Decimal
from math import floor
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.core.benchmarks import BENCHMARKS
from src.models.backtest_request import BacktestRequest, FillModelKind
from src.services.firstrate.backtest_loader import load_from_catalog
from src.services.firstrate.catalog_manager import CatalogManager
from tests.integration.core.test_backtest_catalog_integration import (
    _make_instrument_row,
    synthetic_catalog,  # noqa: F401  # pytest fixture re-used from the catalog suite
)

pytestmark = pytest.mark.integration

START = datetime(2018, 1, 1, tzinfo=timezone.utc)
END = datetime(2018, 1, 11, tzinfo=timezone.utc)
BALANCE = Decimal("100000")


async def _run(
    catalog: Path,
    *,
    symbol: str = "AAPL",
    nautilus_id: str = "AAPL.NASDAQ",
    end: datetime = END,
    fill_model: FillModelKind = "default",
    **params,
):
    from src.core.backtest_orchestrator import BacktestOrchestrator

    metadata = MagicMock()
    metadata.get_instrument_sync.return_value = _make_instrument_row(symbol, nautilus_id)
    data = await load_from_catalog(
        catalog_name="e2e-test",
        ticker=symbol,
        bar_type_spec="1-DAY-LAST",
        start=START,
        end=end,
        catalog_manager=CatalogManager(catalog),
        metadata_service=metadata,
    )
    benchmark = BENCHMARKS["buy_and_hold"]
    request = BacktestRequest(
        strategy_type="buy_and_hold",
        strategy_path=benchmark.strategy_path,
        config_path=benchmark.config_path,
        strategy_config=params,
        symbol=symbol,
        instrument_id=f"{symbol}.NAMED_CATALOG",
        start_date=START,
        end_date=end,
        bar_type="1-DAY-LAST",
        persist=False,
        starting_balance=BALANCE,
        catalog_name="e2e-test",
        fill_model=fill_model,
    )
    orchestrator = BacktestOrchestrator()
    try:
        result, _ = await orchestrator.execute(request, data.bars, data.instrument)
        assert orchestrator.engine is not None
        positions = orchestrator.engine.cache.positions()
        return result, positions, data.bars
    finally:
        orchestrator.dispose()


@pytest.mark.asyncio
async def test_buys_once_and_ends_flat(synthetic_catalog):  # noqa: F811
    result, positions, bars = await _run(synthetic_catalog)

    assert len(positions) == 1
    position = positions[0]
    assert position.is_closed, "benchmark must close at the end so the metrics count its gain"
    first_close = float(bars[0].close)
    assert float(position.peak_qty) == floor(float(BALANCE) / first_close)
    assert result.total_trades == 1
    # One winning trade and no losers: the loss statistics are absent, not zero.
    assert result.avg_loss is None
    assert result.max_loser is None
    assert result.min_loser is None


@pytest.mark.asyncio
async def test_result_tracks_the_price_move(synthetic_catalog):  # noqa: F811
    result, positions, _ = await _run(synthetic_catalog)

    position = positions[0]
    gross = float(position.peak_qty) * (position.avg_px_close - position.avg_px_open)
    assert gross > 0
    gain = result.final_balance - float(BALANCE)
    # Net of commission: within one percent of the gross price move.
    assert gain == pytest.approx(gross, rel=0.01)


@pytest.mark.asyncio
async def test_allocation_pct_scales_the_position(synthetic_catalog):  # noqa: F811
    _, positions, bars = await _run(synthetic_catalog, allocation_pct=Decimal("50"))

    first_close = float(bars[0].close)
    assert float(positions[0].peak_qty) == floor(float(BALANCE) * 0.5 / first_close)


@pytest.mark.asyncio
async def test_risk_metrics_are_marked_to_market(synthetic_catalog):  # noqa: F811
    """A held position's drawdown is the price drawdown, not zero (one realised trade)."""
    result, _, bars = await _run(
        synthetic_catalog,
        symbol="IVV",
        nautilus_id="IVV.ARCA",
        end=datetime(2018, 2, 20, tzinfo=timezone.utc),
    )

    closes = [float(b.close) for b in bars]
    peak, price_drawdown = closes[0], 0.0
    for close in closes:
        peak = max(peak, close)
        price_drawdown = min(price_drawdown, close / peak - 1)
    assert price_drawdown < -0.05, "the zigzag series must actually draw down"
    assert result.max_drawdown == pytest.approx(price_drawdown, rel=0.02)
    assert result.volatility is not None and result.volatility > 0
    assert result.sharpe_ratio is not None


@pytest.mark.asyncio
async def test_a_gap_aware_benchmark_ends_flat_with_the_default_result(
    synthetic_catalog,  # noqa: F811
):
    """Its orders carry no next-open tag, so both models must report the same benchmark.

    A gap-aware venue holds a command until the next bar, and the close sent as the run stops
    has none: left in flight, the gain never reaches the balance the return is read from.
    """
    default, _, bars = await _run(synthetic_catalog)
    gap_aware, positions, _ = await _run(synthetic_catalog, fill_model="gap_aware")

    assert [p.is_closed for p in positions] == [True]
    assert positions[0].avg_px_close == pytest.approx(float(bars[-1].close), abs=0.011)
    assert gap_aware.final_balance > float(BALANCE)
    assert gap_aware.final_balance == pytest.approx(default.final_balance)
    assert gap_aware.total_return == pytest.approx(default.total_return)
    assert gap_aware.total_trades == 1
    # The entry is stamped one bar later, so its commission enters the equity curve a bar later.
    assert gap_aware.max_drawdown == pytest.approx(default.max_drawdown, abs=1e-4)
