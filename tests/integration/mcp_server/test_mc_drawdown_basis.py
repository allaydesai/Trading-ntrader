"""Issue #101: the OOS drawdown the Monte Carlo check judges is walked from the run's closed
trades (the resamples' basis), not read from its marked-to-market max drawdown."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from src.db.models.backtest import BacktestRun, PerformanceMetrics
from src.db.models.trade import Trade
from src.mcp_server.studies import scorecard
from src.mcp_server.studies.evidence_robustness import oos_closed_trade_drawdown
from tests.integration.mcp_server.conftest import requires_postgres

pytestmark = [pytest.mark.integration, requires_postgres]

START = datetime(2024, 1, 2, tzinfo=timezone.utc)


def _seed(store, pnls: list[float | None], basis: str | None = "mark_to_market") -> str:
    """A 10 000 run whose trades close in order with ``pnls`` (None leaves one open)."""
    run = BacktestRun(
        run_id=uuid4(), strategy_name="Fixture", strategy_type="fixture",
        instrument_symbol="SPY", start_date=START, end_date=START + timedelta(days=60),
        initial_capital=Decimal("10000"), data_source="catalog:fixture",
        execution_status="success", execution_duration_seconds=Decimal("1"),
        config_snapshot={"config": {}} | ({"metrics_basis": basis} if basis else {}),
    )  # fmt: skip
    with store.begin() as session:
        session.add(run)
        session.flush()
        session.add(
            PerformanceMetrics(
                backtest_run_id=run.id, total_return=Decimal("0"),
                final_balance=Decimal("10000"), total_trades=0,
                winning_trades=0, losing_trades=0, max_drawdown=Decimal("-0.1"),
            )
        )  # fmt: skip
        for i, pnl in enumerate(pnls):
            entry = START + timedelta(days=2 * i)
            session.add(
                Trade(
                    backtest_run_id=run.id, instrument_id="SPY.ARCA", trade_id=f"t{i}",
                    venue_order_id=f"o{i}", order_side="BUY", quantity=Decimal("10"),
                    entry_price=Decimal("100"),
                    exit_price=None if pnl is None else Decimal("101"),
                    profit_loss=Decimal("0") if pnl is None else Decimal(str(pnl)),
                    entry_timestamp=entry,
                    exit_timestamp=None if pnl is None else entry + timedelta(days=1),
                )
            )  # fmt: skip
    return str(run.run_id)


def test_the_oos_drawdown_walks_closed_trades_from_the_starting_capital(isolated_results):
    run_id = _seed(isolated_results, [500, -300, -200, 400, None])
    with isolated_results() as session:
        drawdown = oos_closed_trade_drawdown(session, run_id)
    # 10 000 -> 10 500 -> 10 200 -> 10 000 -> 10 400; the open trade is not walked.
    assert drawdown == pytest.approx(-500 / 10_500, abs=1e-6)


def test_no_closed_trade_and_no_run_give_no_drawdown(isolated_results):
    run_id = _seed(isolated_results, [None])
    with isolated_results() as session:
        assert oos_closed_trade_drawdown(session, run_id) is None
        assert oos_closed_trade_drawdown(session, None) is None
        # A run row that is gone leaves the check missing; it must not fail the whole scorecard.
        assert oos_closed_trade_drawdown(session, str(uuid4())) is None


@pytest.mark.parametrize(
    ("basis", "expected"),
    [("mark_to_market", "mark_to_market"), ("realised", "realised"), (None, "realised")],
)
def test_run_facts_name_the_basis_of_their_drawdown(isolated_results, basis, expected):
    """Runs from before the field are realised; the scorecard labels the OOS drawdown so."""
    run_id = _seed(isolated_results, [100], basis=basis)
    with isolated_results() as session:
        facts = scorecard._facts(session, UUID(run_id))
    assert facts is not None and facts.metrics_basis == expected
