"""Per-trade metadata through both backtest saving paths, against a throwaway schema.

A stub strategy (``trade_metadata_probe``) annotates its trades; the orchestrator
(CLI ``backtest run``, MCP worker) and the minimal runner (CLI ``reproduce``) must each store
the annotations with the matching trades, and a bad annotation must fail the run instead of
leaving a successful run with missing trades. Requires --forked.
"""

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from nautilus_trader.model.data import BarType
from sqlalchemy import select, text

from src.core.backtest_orchestrator import BacktestOrchestrator
from src.core.backtest_runner import MinimalBacktestRunner
from src.core.trade_annotations import AnnotationError
from src.db.models.backtest import BacktestRun
from src.db.models.trade import Trade
from src.models.backtest_request import BacktestRequest
from src.models.run_provenance import RunProvenance
from tests.integration.mcp_server.conftest import requires_postgres
from tests.integration.mcp_server.trade_metadata_probe import (
    BAD_MODES,
    STORED_FIRST_ANNOTATION,
    make_bars,
    make_instrument,
    probe,
)

pytestmark = [pytest.mark.integration, requires_postgres]

START = datetime(2024, 1, 1, tzinfo=timezone.utc)
END = datetime(2024, 1, 31, tzinfo=timezone.utc)
PROVENANCE = RunProvenance(
    git_commit="a" * 40, git_dirty=False, strategies_commit="b" * 40, config_hash="c" * 64
)


def _request(instrument) -> BacktestRequest:
    return BacktestRequest(
        strategy_type="sma_crossover",
        strategy_path="src.core.strategies.sma_crossover:SMACrossover",
        config_path="src.core.strategies.sma_crossover:SMAConfig",
        strategy_config={},
        symbol="AAPL",
        instrument_id=str(instrument.id),
        start_date=START,
        end_date=END,
        bar_type="1-DAY-LAST-EXTERNAL",
        catalog_name="e2e-test",
        starting_balance=Decimal("100000"),
        persist=True,
    )


async def _orchestrator_run(monkeypatch, mode: str = "ok"):
    instrument = make_instrument()
    monkeypatch.setattr(
        BacktestOrchestrator,
        "_create_strategy",
        lambda self, request, bars, inst, order_id_tag=None: probe(inst, mode),
    )
    orchestrator = BacktestOrchestrator()
    try:
        return await orchestrator.execute(
            _request(instrument), make_bars(instrument), instrument, provenance=PROVENANCE
        )
    finally:
        orchestrator.dispose()


async def _runner_run(monkeypatch, mode: str = "ok"):
    instrument = make_instrument()
    monkeypatch.setattr(
        "src.core.strategy_factory.StrategyLoader.create_strategy",
        staticmethod(lambda strategy_type, config_params: probe(instrument, mode)),
    )
    runner = MinimalBacktestRunner(data_source="catalog")
    try:
        return await runner.run_backtest_with_catalog_data(
            make_bars(instrument), "sma_crossover", "AAPL", START, END, instrument=instrument
        )
    finally:
        runner.dispose()


def _stored(maker, run_id):
    """``(metadata, is_sql_null)`` per trade of a run, in entry order, read through SQL."""
    with maker() as session:
        run = session.scalars(select(BacktestRun).where(BacktestRun.run_id == run_id)).one()
        rows = session.execute(
            text(
                "SELECT trade_metadata, trade_metadata IS NULL FROM trades "
                "WHERE backtest_run_id = :id ORDER BY entry_timestamp, id"
            ),
            {"id": run.id},
        ).all()
    return [(metadata, is_null) for metadata, is_null in rows]


def _runs(maker):
    with maker() as session:
        return list(session.scalars(select(BacktestRun)))


def _trade_count(maker) -> int:
    with maker() as session:
        return len(list(session.scalars(select(Trade))))


@pytest.mark.parametrize("path", ["orchestrator", "runner"])
async def test_annotations_are_stored_with_the_matching_trades(isolated_results, monkeypatch, path):
    run = _orchestrator_run if path == "orchestrator" else _runner_run
    _result, run_id = await run(monkeypatch)

    stored = _stored(isolated_results, run_id)
    assert len(stored) == 3  # the cancelled entry's annotation matched no trade
    (first, first_null), (second, second_null), (third, third_null) = stored
    assert first == STORED_FIRST_ANNOTATION and not first_null
    assert second == {} and not second_null  # an empty object is kept, not NULL
    assert third is None and third_null  # SQL NULL, not JSON null, for an unannotated trade
    # Decimal is the exact string written, and floats read back equal through PostgreSQL.
    assert first["signal_score"] == "2.5"
    assert first["small"] == 1e-05 and first["level"] == 123456.789


@pytest.mark.parametrize("path", ["orchestrator", "runner"])
@pytest.mark.parametrize("mode", BAD_MODES)
async def test_an_invalid_annotation_fails_the_run_not_the_trades(
    isolated_results, monkeypatch, path, mode
):
    run = _orchestrator_run if path == "orchestrator" else _runner_run

    with pytest.raises(AnnotationError):
        await run(monkeypatch, mode)

    runs = _runs(isolated_results)
    assert [r.execution_status for r in runs] == ["failed"]
    assert _trade_count(isolated_results) == 0
    message = runs[0].error_message
    assert message and message.isascii() and "\x00" not in message
    expected = {
        "nan": "flags.momentum",
        "native_key": "ClientOrderId",
        "nul_key": "bad\\x00key",
        "not_a_mapping": "mapping",
        "raises_nul": "bad\\x00key",
    }[mode]
    assert expected in message


async def test_a_strategy_without_the_port_stores_sql_null(isolated_results, monkeypatch):
    from src.core.strategies.sma_crossover import SMAConfig, SMACrossover

    instrument = make_instrument()
    bars = make_bars(instrument, count=40, zigzag=True)
    bar_type = f"{instrument.id}-1-DAY-LAST-EXTERNAL"
    monkeypatch.setattr(
        BacktestOrchestrator,
        "_create_strategy",
        lambda self, request, b, inst, order_id_tag=None: SMACrossover(
            SMAConfig(
                instrument_id=inst.id,
                bar_type=BarType.from_str(bar_type),
                fast_period=2,
                slow_period=4,
            )
        ),
    )
    orchestrator = BacktestOrchestrator()
    try:
        _result, run_id = await orchestrator.execute(
            _request(instrument), bars, instrument, provenance=PROVENANCE
        )
    finally:
        orchestrator.dispose()

    runs = _runs(isolated_results)
    assert [r.execution_status for r in runs] == ["success"]
    stored = _stored(isolated_results, run_id)
    assert stored, "the crossover strategy must have traded"
    assert all(metadata is None and is_null for metadata, is_null in stored)
