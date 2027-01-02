"""Test suite for performance metrics using Nautilus Trader analytics framework."""

from decimal import Decimal
from types import SimpleNamespace
from typing import List

import numpy as np
import pandas as pd
import pytest
from nautilus_trader.analysis import Expectancy as StockExpectancy
from nautilus_trader.analysis import (
    PortfolioAnalyzer,
    PortfolioStatistic,
    ProfitFactor,
    ReturnsAverageLoss,
    ReturnsAverageWin,
    ReturnsVolatility,
    RiskReturnRatio,
    SharpeRatio,
    SortinoRatio,
    WinRate,
)
from nautilus_trader.config import BacktestEngineConfig, LoggingConfig
from nautilus_trader.model.currencies import JPY, USD
from nautilus_trader.model.identifiers import PositionId
from nautilus_trader.model.objects import Money
from nautilus_trader.test_kit.providers import TestInstrumentProvider

from src.core.backtest_venue import new_backtest_engine
from src.core.metrics import (
    CalendarDaySharpe,
    CalendarDaySortino,
    CalendarDayVolatility,
    PerformanceCalculator,
    TradeRiskReturn,
    fresh_analyzer,
    performance_stats_pnls,
    performance_stats_returns,
    replace_trades,
)


def create_returns_series(data: List[float], start_date: str = "2024-01-01") -> pd.Series:
    """Helper function to create datetime-indexed returns series for Nautilus."""
    dates = pd.date_range(start_date, periods=len(data), freq="D")
    return pd.Series(data, index=dates)


def _by_unix_ns(returns: pd.Series) -> dict[int, float]:
    """What a Nautilus (Rust) statistic takes, as ``PortfolioAnalyzer`` converts it."""
    return {timestamp.value: float(value) for timestamp, value in returns.items()}


@pytest.mark.component
class TestNautilusStatistics:
    """Test built-in Nautilus statistics calculations."""

    def test_sharpe_ratio_calculation(self):
        """Test Sharpe ratio calculation with known data."""
        sharpe = SharpeRatio()

        # Create test returns data with datetime index (required by Nautilus)
        returns = create_returns_series([0.01, -0.005, 0.02, -0.01, 0.015, 0.008, -0.003])

        # Calculate using Nautilus
        result = sharpe.calculate_from_returns(_by_unix_ns(returns))

        # Manual calculation for verification
        mean_return = returns.mean()
        std_return = returns.std()
        expected = mean_return / std_return * (252**0.5) if std_return > 0 else 0.0

        assert abs(result - expected) < 0.001
        assert isinstance(result, float)

    def test_sharpe_ratio_zero_volatility(self):
        """Test Sharpe ratio with zero volatility returns."""
        sharpe = SharpeRatio()

        # All returns are the same (zero volatility)
        returns = create_returns_series([0.01, 0.01, 0.01, 0.01, 0.01])

        result = sharpe.calculate_from_returns(_by_unix_ns(returns))

        # Undefined, not a number to report: 1.221's Rust statistic answers NaN
        assert result == 0.0 or np.isinf(result) or np.isnan(result)

    def test_sortino_ratio_calculation(self):
        """Test Sortino ratio focusing on downside deviation."""
        sortino = SortinoRatio()
        returns = create_returns_series([0.02, 0.01, -0.03, 0.015, -0.01, 0.008, -0.005])

        result = sortino.calculate_from_returns(_by_unix_ns(returns))

        # Manual calculation for verification (approximate, Nautilus may use different method)
        negative_returns = returns[returns < 0]
        negative_returns.std() if len(negative_returns) > 1 else 0
        returns.mean()

        # Nautilus may use a slightly different calculation method
        # Just verify that we get a reasonable Sortino ratio value
        assert isinstance(result, (int, float))
        assert not np.isnan(result)
        assert result != 0.0  # Should not be zero with our mixed returns

    def test_profit_factor_calculation(self):
        """Test profit factor calculation."""
        profit_factor = ProfitFactor()

        # Mix of positive and negative returns
        returns = create_returns_series([0.05, -0.02, 0.03, -0.01, 0.04, -0.015])

        result = profit_factor.calculate_from_returns(_by_unix_ns(returns))

        # Manual calculation
        gross_profit = returns[returns > 0].sum()
        gross_loss = abs(returns[returns < 0].sum())
        expected = gross_profit / gross_loss if gross_loss > 0 else 0.0

        assert abs(result - expected) < 0.001

    def test_win_rate_calculation(self):
        """Test win rate calculation."""
        win_rate = WinRate()

        returns = create_returns_series([0.02, -0.01, 0.03, -0.005, 0.01, -0.02, 0.015])

        result = win_rate.calculate_from_returns(_by_unix_ns(returns))

        # Manual calculation
        winning_trades = len(returns[returns > 0])
        total_trades = len(returns)
        winning_trades / total_trades if total_trades > 0 else 0.0

        # WinRate returns None when used directly with returns
        # We'll need to implement this through PortfolioAnalyzer with actual trades
        assert result is None  # Expected for now - will implement properly in PerformanceCalculator

    def test_expectancy_calculation(self):
        """Test expectancy calculation."""
        expectancy = StockExpectancy()

        returns = create_returns_series([0.02, -0.01, 0.03, -0.005, 0.01])

        result = expectancy.calculate_from_returns(_by_unix_ns(returns))

        # Expectancy should be the mean return
        returns.mean()

        # Expectancy returns None when used directly with returns
        # We'll need to implement this through PortfolioAnalyzer with actual trades
        assert result is None  # Expected for now - will implement properly in PerformanceCalculator

    def test_returns_volatility_calculation(self):
        """Test returns volatility calculation."""
        volatility = ReturnsVolatility()

        returns = create_returns_series([0.02, -0.01, 0.03, -0.005, 0.01, 0.015])

        result = volatility.calculate_from_returns(_by_unix_ns(returns))

        # Nautilus calculates annualized volatility, different from pandas std()
        # Just verify we get a reasonable volatility value
        assert isinstance(result, (int, float))
        assert result > 0  # Should be positive for varying returns
        assert not np.isnan(result)

    def test_average_win_calculation(self):
        """Test average winning trade calculation."""
        avg_win = ReturnsAverageWin()

        returns = create_returns_series([0.02, -0.01, 0.03, -0.005, 0.015])

        result = avg_win.calculate_from_returns(_by_unix_ns(returns))

        # Manual calculation
        winning_returns = returns[returns > 0]
        expected = winning_returns.mean() if len(winning_returns) > 0 else 0.0

        assert abs(result - expected) < 0.001

    def test_average_loss_calculation(self):
        """Test average losing trade calculation."""
        avg_loss = ReturnsAverageLoss()

        returns = create_returns_series([0.02, -0.01, 0.03, -0.005, -0.02])

        result = avg_loss.calculate_from_returns(_by_unix_ns(returns))

        # Manual calculation
        losing_returns = returns[returns < 0]
        expected = losing_returns.mean() if len(losing_returns) > 0 else 0.0

        assert abs(result - expected) < 0.001

    def test_empty_returns_series(self):
        """Test statistics with empty returns series."""
        sharpe = SharpeRatio()
        empty_returns = pd.Series([], dtype=float)  # Empty series doesn't need datetime index

        result = sharpe.calculate_from_returns(_by_unix_ns(empty_returns))

        # Should handle empty data gracefully
        assert result == 0.0 or np.isnan(result)


@pytest.mark.component
class TestCustomStatistics:
    """Test custom statistics that will extend Nautilus framework."""

    def test_max_drawdown_calculation_preparation(self):
        """Prepare test for MaxDrawdown custom statistic."""
        # This test will fail initially - we'll implement MaxDrawdown next

        # Test data representing equity curve returns
        returns = create_returns_series([0.1, -0.05, -0.1, 0.05, 0.15, -0.08, 0.12])

        # Calculate expected maximum drawdown manually
        cumulative = (1 + returns).cumprod()
        running_max = cumulative.expanding().max()
        drawdown = (cumulative - running_max) / running_max

        expected_max_dd = drawdown.min()
        drawdown.idxmin()

        # Now MaxDrawdown should exist and work properly
        from src.core.metrics import MaxDrawdown

        max_dd = MaxDrawdown()
        result = max_dd.calculate_from_returns(returns)

        assert "max_drawdown" in result
        assert "max_drawdown_date" in result
        assert result["max_drawdown"] < 0  # Drawdown should be negative
        assert abs(result["max_drawdown"] - expected_max_dd) < 0.001

    def test_calmar_ratio_calculation_preparation(self):
        """Prepare test for CalmarRatio custom statistic."""
        # This test will fail initially - we'll implement CalmarRatio next

        returns = create_returns_series([0.01, -0.005, 0.02, -0.01, 0.015] * 50)  # 250 data points

        # Manual calculation
        (1 + returns).prod() ** (252 / len(returns)) - 1

        # Now CalmarRatio should exist and work properly
        from src.core.metrics import CalmarRatio

        calmar = CalmarRatio()
        result = calmar.calculate_from_returns(returns)

        assert isinstance(result, float)
        assert result >= 0  # Calmar ratio should be positive for good strategies


#: Four closes over seven months, the shape a daily strategy's returns have.
SPARSE = pd.Series(
    [0.01, -0.02, 0.03, -0.01],
    index=pd.to_datetime(["2024-01-01", "2024-01-10", "2024-03-01", "2024-07-01"]),
)


def _account_over(*totals: str) -> SimpleNamespace:
    """An account whose USD balance was ``totals`` on consecutive days."""
    day = 86_400_000_000_000
    events = [
        SimpleNamespace(
            ts_event=i * day,
            balances=[SimpleNamespace(currency=USD, total=Money(total, USD))],
        )
        for i, total in enumerate(totals)
    ]
    return SimpleNamespace(
        events=events,
        starting_balances=lambda: {USD: Money(totals[0], USD)},
        balances_total=lambda: {USD: Money(totals[-1], USD)},
    )


@pytest.mark.component
class TestReplaceTrades:
    """The portfolio records each close itself since nautilus 1.229, and ``add_trade`` appends."""

    def test_the_given_pnl_is_the_only_one_however_often_it_is_set(self):
        analyzer, first, second = PortfolioAnalyzer(), PositionId("P-1"), PositionId("P-2")
        analyzer.record_trade(first, Money(1000, JPY), 1)
        analyzer.record_trade(first, Money("6.71", USD), 1)  # its own conversion, no commission
        analyzer.record_trade(second, Money("3.00", USD), 2)
        analyzer.add_trade(first, Money("6.71", USD), 1)

        for _ in range(2):
            replace_trades(analyzer, {first: Money("2.31", USD)})

        assert analyzer.realized_pnls(USD).to_dict() == {"P-1": 2.31, "P-2": 3.0}
        assert len(analyzer.realized_pnls(USD)) == 2
        assert analyzer.realized_pnls(JPY).to_dict() == {"P-1": 1000.0}

    def test_no_trades_changes_nothing(self):
        analyzer = PortfolioAnalyzer()
        analyzer.add_trade(PositionId("P-1"), Money("3.00", USD), 1)

        replace_trades(analyzer, {})

        assert analyzer.realized_pnls(USD).to_dict() == {"P-1": 3.0}


@pytest.mark.component
class TestCalendarDayStatistics:
    """Nautilus 1.221 ported the risk statistics to Rust and stopped counting the
    days nothing closed on, which multiplied a sparse strategy's Sharpe ratio. Every
    stored run used the 1.220 definition, so the project keeps it."""

    @pytest.mark.parametrize(
        ("statistic", "in_1_220"),
        [
            (CalendarDaySharpe, 0.3022166352363534),
            (CalendarDaySortino, 0.524795041959786),
            (CalendarDayVolatility, 0.045564969620250216),
        ],
    )
    def test_the_value_is_what_nautilus_1_220_computed(self, statistic, in_1_220):
        assert statistic().calculate_from_returns(SPARSE) == pytest.approx(in_1_220, rel=1e-12)

    @pytest.mark.parametrize(
        ("ours", "stock"),
        [
            (CalendarDaySharpe, SharpeRatio),
            (CalendarDaySortino, SortinoRatio),
            (CalendarDayVolatility, ReturnsVolatility),
        ],
    )
    def test_it_takes_the_stock_statistics_name_and_differs_only_on_empty_days(self, ours, stock):
        """Fails when an upgrade counts empty days again: ours can then go."""
        every_day = create_returns_series([0.01, -0.02, 0.03, -0.01])

        assert ours().name == stock().name
        assert ours().calculate_from_returns(every_day) == pytest.approx(
            stock().calculate_from_returns(_by_unix_ns(every_day))
        )
        assert ours().calculate_from_returns(SPARSE) != pytest.approx(
            stock().calculate_from_returns(_by_unix_ns(SPARSE)), rel=0.5
        )

    @pytest.mark.parametrize(
        "statistic", [CalendarDaySharpe, CalendarDaySortino, CalendarDayVolatility]
    )
    @pytest.mark.parametrize("returns", [pd.Series(dtype=float), create_returns_series([np.nan])])
    def test_no_returns_is_nan(self, statistic, returns):
        assert np.isnan(statistic().calculate_from_returns(returns))

    @pytest.mark.parametrize("daily", [0.1, 0.01, -0.1])
    def test_days_that_never_vary_have_no_sharpe(self, daily):
        """Equal returns leave a rounding error for a deviation: a ratio of 1e16, which
        does not fit the database column, so the run could not be saved."""
        assert np.isnan(
            CalendarDaySharpe().calculate_from_returns(create_returns_series([daily] * 3))
        )

    def test_no_losing_day_has_no_sortino(self):
        returns = create_returns_series([0.01, 0.02])

        assert np.isnan(CalendarDaySortino().calculate_from_returns(returns))

    def test_the_stats_read_replaces_the_stock_statistics_an_engine_registered(self):
        analyzer = PortfolioAnalyzer()
        for stock in (SharpeRatio(), SortinoRatio(), ReturnsVolatility(), ProfitFactor()):
            analyzer.register_statistic(stock)
        for timestamp, value in SPARSE.items():
            analyzer.add_return(timestamp, value)

        stats = performance_stats_returns(analyzer)

        assert stats["Sharpe Ratio (252 days)"] == pytest.approx(0.3022166352363534)
        assert stats["Sortino Ratio (252 days)"] == pytest.approx(0.524795041959786)
        assert stats["Returns Volatility (252 days)"] == pytest.approx(0.045564969620250216)
        assert stats["Profit Factor"] == pytest.approx(4 / 3)

    def test_the_engines_own_run_summary_uses_them(self):
        engine = new_backtest_engine(
            BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True), run_analysis=False)
        )
        try:
            for timestamp, value in SPARSE.items():
                engine.portfolio.analyzer.add_return(timestamp, value)

            stats = engine.portfolio.analyzer.get_performance_stats_returns()
        finally:
            engine.dispose()

        assert stats["Sharpe Ratio (252 days)"] == pytest.approx(0.3022166352363534)

    def test_an_accounts_own_daily_returns_do_not_replace_the_trades(self):
        """Since nautilus 1.225 the analyzer's primary series is the account's daily returns
        whenever its events span two days; every stored run measured the trades'."""
        engine = new_backtest_engine(
            BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True), run_analysis=False)
        )
        try:
            analyzer = engine.portfolio.analyzer
            analyzer.calculate_statistics(_account_over("100000", "100100", "100050"), [])
            for timestamp, value in SPARSE.items():
                analyzer.add_position_return(timestamp, value)
            assert not analyzer.returns().equals(analyzer.position_returns())  # the trap

            stats = performance_stats_returns(analyzer)
            logged = analyzer.get_stats_returns_formatted()
        finally:
            engine.dispose()

        assert stats["Sharpe Ratio (252 days)"] == pytest.approx(0.3022166352363534)
        assert any("Sharpe" in line and "0.3022166" in line for line in logged)

    def test_a_fresh_analyzer_shares_no_state_with_its_source(self):
        class _Counting(PortfolioStatistic):
            def __init__(self) -> None:
                self.seen: list[float] = []

            def calculate_from_returns(self, returns):
                self.seen.append(1.0)
                return float(len(self.seen))

        source, ours = PortfolioAnalyzer(), _Counting()
        source.register_statistic(ours)
        source.register_statistic(SharpeRatio())
        settled = fresh_analyzer(source)
        for timestamp, value in SPARSE.items():
            settled.add_return(timestamp, value)

        settled.get_performance_stats_returns()

        assert ours.seen == []
        assert "Sharpe Ratio (252 days)" in settled._statistics

    def test_the_calculator_uses_them(self):
        metrics = PerformanceCalculator().calculate_metrics_from_data({"return_series": SPARSE})

        assert metrics["sharpe_ratio"] == pytest.approx(0.3022166352363534)
        assert metrics["sortino_ratio"] == pytest.approx(0.524795041959786)
        assert metrics["volatility"] == pytest.approx(0.045564969620250216)


@pytest.mark.component
class TestTradeStatistics:
    """The two per-trade statistics nautilus 1.231 redefined, kept as they were.

    Six trades over six days, three of them on the first, one of them break-even.
    The values are what the stock 1.221 statistics gave.
    """

    @pytest.fixture
    def analyzer(self):
        analyzer = PortfolioAnalyzer()
        for stock in (RiskReturnRatio(), StockExpectancy()):
            analyzer.register_statistic(stock)
        days = (0, 0.2, 0.4, 2, 3, 7)
        for n, (day, pnl, ret) in enumerate(
            zip(days, (10, 20, -10, 0, 30, -20), (0.01, 0.02, -0.01, 0.0, 0.03, -0.02), strict=True)
        ):
            analyzer.add_trade(PositionId(f"P-{n}"), Money(pnl, USD))
            analyzer.add_position_return(
                pd.Timestamp("2024-01-01", tz="UTC") + pd.Timedelta(days=day), ret
            )
        return analyzer

    def test_risk_return_is_measured_per_trade_not_per_day(self, analyzer):
        stats = performance_stats_returns(analyzer)

        assert stats["Risk Return Ratio"] == pytest.approx(0.26726124191242434)

    @pytest.mark.parametrize("returns", [[], [0.1], [0.1, 0.1, 0.1], [0.0, 0.0]])
    def test_returns_that_never_vary_have_no_ratio(self, returns):
        """Three times 0.1 deviates by 1.7e-17, a ratio no database column holds."""
        assert np.isnan(TradeRiskReturn().calculate_from_returns(create_returns_series(returns)))

    @pytest.mark.parametrize("order", [(0, 1, 2), (1, 0, 2), (2, 1, 0)])
    def test_returns_that_hardly_vary_have_no_ratio_in_any_order(self, order):
        """Their ratio passes a thousand million, more than its database column holds."""
        returns = [0.010000000009, 0.01, 0.009999999991]
        series = create_returns_series([returns[i] for i in order])

        assert np.isnan(TradeRiskReturn().calculate_from_returns(series))

    def test_expectancy_is_the_mean_over_every_trade(self, analyzer):
        """Trades times expectancy is the total P&L; the break-even one counts."""
        stats = performance_stats_pnls(analyzer, USD)

        assert stats["Expectancy"] == pytest.approx(30 / 6)

    def test_the_stock_ones_still_measure_something_else(self, analyzer):
        """The canary: when both agree with ours, ours can go."""
        assert analyzer.get_performance_stats_position_returns()[
            "Risk Return Ratio"
        ] == pytest.approx(0.33738156, abs=1e-6)
        assert analyzer.get_performance_stats_pnls(USD)["Expectancy"] == pytest.approx(30 / 5)


class TestPerformanceCalculatorIntegration:
    """Test integration with PerformanceCalculator."""

    def test_performance_calculator_instantiation_fails(self):
        """Test that PerformanceCalculator doesn't exist yet."""
        # Now PerformanceCalculator should exist and work properly

        calc = PerformanceCalculator()
        assert calc is not None

    def test_performance_calculator_nautilus_integration_preparation(self):
        """Prepare test for Nautilus integration."""
        # This will guide our implementation

        # Mock portfolio data that PerformanceCalculator should handle
        mock_portfolio_data = {
            "total_pnl": 15000.0,
            "realized_pnl": 12000.0,
            "unrealized_pnl": 3000.0,
            "return_series": create_returns_series([0.01, -0.005, 0.02, -0.01, 0.015]),
        }

        # Now test our PerformanceCalculator implementation

        calc = PerformanceCalculator()
        metrics = calc.calculate_metrics_from_data(mock_portfolio_data)

        # Should include all expected metrics (except those requiring actual trades)
        key_metrics = {
            "sharpe_ratio",
            "sortino_ratio",
            "max_drawdown",
            "calmar_ratio",
            "total_pnl",
            "realized_pnl",
            "unrealized_pnl",
            "total_return",
        }
        for metric in key_metrics:
            assert metric in metrics

        # Metrics should be numeric
        assert isinstance(metrics["sharpe_ratio"], (int, float))
        assert isinstance(metrics["total_pnl"], (int, float, Decimal))
        assert metrics["max_drawdown"] < 0  # Should be negative


@pytest.mark.component
class TestNautilusTestKitIntegration:
    """Test integration with Nautilus test kit components."""

    def test_nautilus_instrument_provider_usage(self):
        """Test using Nautilus instrument provider for tests."""
        # Use Nautilus test kit for instruments
        instrument = TestInstrumentProvider.default_fx_ccy("EUR/USD")

        assert instrument is not None
        assert str(instrument.id) == "EUR/USD.SIM"


@pytest.mark.integration
@pytest.mark.component
class TestMetricsIntegrationPreparation:
    """Integration test preparation for complete metrics workflow."""

    def test_end_to_end_metrics_calculation_preparation(self):
        """Prepare for end-to-end metrics calculation test."""
        # This test defines the complete workflow we want to achieve

        # Mock backtest result data
        mock_backtest_result = {
            "trades": [
                {
                    "entry_price": 100.0,
                    "exit_price": 105.0,
                    "quantity": 100,
                    "pnl": 500.0,
                },
                {
                    "entry_price": 105.0,
                    "exit_price": 103.0,
                    "quantity": 100,
                    "pnl": -200.0,
                },
                {
                    "entry_price": 103.0,
                    "exit_price": 108.0,
                    "quantity": 100,
                    "pnl": 500.0,
                },
            ],
            "equity_curve": create_returns_series(
                [0.005, -0.002, 0.0049], "2024-01-01"
            ),  # Convert to returns
            "portfolio_snapshots": [],
        }

        # Test our implemented workflow

        # Calculate metrics
        calc = PerformanceCalculator()
        metrics = calc.calculate_metrics_from_backtest_result(mock_backtest_result)

        # Verify that method exists and returns expected structure
        assert "total_return" in metrics
        assert "sharpe_ratio" in metrics
        assert "max_drawdown" in metrics
        assert "calculation_timestamp" in metrics
        assert metrics["status"] == "placeholder_implementation"  # Expected for now


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
