"""Performance calculation service using Nautilus Trader analytics framework."""

import copy
import math
from collections.abc import Iterable, Mapping
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from nautilus_trader.analysis import (
    PortfolioAnalyzer,
    PortfolioStatistic,
    ProfitFactor,
    ReturnsAverageLoss,
    ReturnsAverageWin,
)
from nautilus_trader.model.identifiers import PositionId
from nautilus_trader.model.objects import Currency, Money
from nautilus_trader.portfolio.portfolio import Portfolio


class _CalendarDayStatistic(PortfolioStatistic):
    """A risk statistic over calendar days, where a day nothing closed on returned 0.

    This is the definition Nautilus itself used up to 1.220, and so the one every
    stored run was measured with. Its 1.221 Rust port drops the empty days before
    annualizing by 252, which multiplied the Sharpe ratio of a daily strategy with
    60 trades in 15 years by ten. Each subclass takes the stock statistic's name,
    so registering it replaces the stock one.
    """

    label: str

    @property
    def name(self) -> str:
        return f"{self.label} (252 days)"

    def calculate_from_returns(self, returns: pd.Series) -> float:
        """The statistic, or NaN (as Nautilus reports it) when there are no returns."""
        if returns is None or returns.dropna().empty:
            return float("nan")
        return float(self._from_daily(returns.dropna().resample("1D").sum()))

    def _from_daily(self, daily: pd.Series) -> float:
        raise NotImplementedError


class CalendarDaySharpe(_CalendarDayStatistic):
    """Annualized mean over standard deviation of the calendar-day returns."""

    label = "Sharpe Ratio"

    def _from_daily(self, daily: pd.Series) -> float:
        mean, deviation = daily.mean(), daily.std(ddof=1)
        # Equal returns leave a rounding error, not 0; see ``TradeRiskReturn``.
        if deviation <= abs(mean) * 1e-6:
            return float("nan")
        return mean / deviation * np.sqrt(252)


class CalendarDaySortino(_CalendarDayStatistic):
    """Annualized mean over downside deviation of the calendar-day returns."""

    label = "Sortino Ratio"

    def _from_daily(self, daily: pd.Series) -> float:
        downside = np.sqrt((daily[daily < 0] ** 2).sum() / len(daily))
        return daily.mean() / downside * np.sqrt(252) if downside else float("nan")


class CalendarDayVolatility(_CalendarDayStatistic):
    """Annualized standard deviation of the calendar-day returns."""

    label = "Returns Volatility"

    def _from_daily(self, daily: pd.Series) -> float:
        return daily.std() * np.sqrt(252)


class TradeRiskReturn(PortfolioStatistic):
    """Mean over standard deviation of the trades' returns, one observation per trade.

    Nautilus' own up to 1.221. Later versions compound the trades that closed on one
    day into a single observation first, so an intraday strategy's ratio would no
    longer compare with its stored runs.
    """

    @property
    def name(self) -> str:
        return "Risk Return Ratio"

    def calculate_from_returns(self, returns: pd.Series) -> float:
        """The ratio, or NaN when there are too few returns or they never vary."""
        observed = np.array([]) if returns is None else returns.dropna().to_numpy(dtype=float)
        if observed.size < 2:
            return float("nan")
        mean, deviation = observed.mean(), observed.std(ddof=1)
        # Not "deviation == 0": equal returns leave a rounding error. The bound also keeps
        # the ratio within its database column, NUMERIC(15, 6).
        if deviation <= abs(mean) * 1e-6:
            return float("nan")
        return float(mean / deviation)


def kept_statistics() -> list[PortfolioStatistic]:
    """The statistics whose stored definition nautilus has since changed.

    Each takes the stock one's name, so registering it replaces the stock one.
    """
    return [
        CalendarDaySharpe(),
        CalendarDaySortino(),
        CalendarDayVolatility(),
        TradeRiskReturn(),
        Expectancy(),
    ]


def register_kept_statistics(analyzer: Any) -> None:
    """Replace the stock statistics an engine registered on ``analyzer``."""
    for statistic in kept_statistics():
        analyzer.register_statistic(statistic)


def performance_stats_returns(analyzer: Any) -> dict[str, Any]:
    """The analyzer's per-trade return statistics, with the risk ones over calendar days.

    Read them here, not from ``analyzer.get_performance_stats_returns()``: a live
    node's analyzer, or a fresh one, still has the stock statistics, and since nautilus
    1.225 that method measures the account's daily returns whenever the account has a
    history. Every stored run was measured on the trades' own returns.
    """
    register_kept_statistics(analyzer)
    return analyzer.get_performance_stats_position_returns()


def performance_stats_pnls(analyzer: Any, currency: Currency) -> dict[str, Any]:
    """The analyzer's P&L statistics in ``currency``, with this project's expectancy."""
    register_kept_statistics(analyzer)
    return analyzer.get_performance_stats_pnls(currency=currency)


def replace_trades(analyzer: Any, pnls: Mapping[PositionId, Money]) -> None:
    """Make each of ``pnls`` its position's only realized P&L in that currency.

    ``add_trade`` replaced by position id up to nautilus 1.221. It now appends, and the
    portfolio also records every close itself (``record_trade``), converting a foreign
    P&L at one rate and leaving out a commission in another currency. A recorded trade
    wins over an added one, so both stores are cleared of the positions first.
    """
    stores = (
        (analyzer._realized_pnls, analyzer._realized_pnl_timestamps),
        (analyzer._recorded_realized_pnls, analyzer._recorded_realized_pnl_timestamps),
    )
    ids: dict[Any, list[str]] = {}
    for position_id, pnl in pnls.items():
        ids.setdefault(pnl.currency, []).append(position_id.value)
    for currency, replaced in ids.items():
        for store in (series for pair in stores for series in pair):
            if currency not in store:
                continue
            kept = store[currency].drop(replaced, errors="ignore")
            if kept.empty:
                del store[currency]
            else:
                store[currency] = kept
    for position_id, pnl in pnls.items():
        analyzer.add_trade(position_id, pnl)


def fresh_analyzer(source: PortfolioAnalyzer) -> PortfolioAnalyzer:
    """An empty analyzer with ``source``'s registered statistics; never writes to ``source``.

    Not ``copy.deepcopy``: since nautilus_trader 1.221 the stock statistics are Rust
    objects, which cannot be pickled or copied. They hold no state, so sharing them is
    safe; a Python statistic may hold some, so it is copied.
    """
    analyzer = type(source)()
    for statistic in source._statistics.values():
        is_python = isinstance(statistic, PortfolioStatistic)
        analyzer.register_statistic(copy.deepcopy(statistic) if is_python else statistic)
    return analyzer


def net_profit_factor(
    realized_pnls: pd.Series | None, closed_positions: Iterable[Any] | None = None
) -> float | None:
    """Dollar wins over dollar losses, net of commission.

    ``realized_pnls`` is the analyzer's series of each position's
    ``realized_pnl`` — which Nautilus starts at minus the fill's commission
    (``position.pyx``, ``_handle_*_order_fill``). Nautilus's own ``Profit Factor``
    statistic sums ``realized_return`` instead, a price-only ratio that neither
    commission nor size can move, so a 2× cost-stress run kept it unchanged
    (research MCP phase 4 exit check, 2026-10-13). ``None`` when nothing closed
    or nothing lost: no loss makes the ratio undefined, not infinite.

    The analyzer's series holds every position the engine passed it, open ones
    too, and an open position's ``realized_pnl`` is minus its entry commission:
    a loss. ``closed_positions`` keeps only those positions (the series is keyed
    by position id).
    """
    if realized_pnls is not None and closed_positions is not None:
        closed = [p.id.value for p in closed_positions]
        realized_pnls = realized_pnls[realized_pnls.index.isin(closed)]
    if realized_pnls is None or realized_pnls.empty:
        return None
    losses = float(realized_pnls[realized_pnls < 0].sum())
    if losses == 0.0:
        return None
    return float(realized_pnls[realized_pnls > 0].sum()) / abs(losses)


class MaxDrawdown(PortfolioStatistic):
    """Custom maximum drawdown statistic extending Nautilus framework."""

    def calculate_from_returns(self, returns: pd.Series) -> Dict[str, Any]:
        """
        Calculate maximum drawdown with recovery tracking.

        Args:
            returns: Time-indexed returns series

        Returns:
            Dictionary containing max drawdown, date, and recovery info
        """
        if returns.empty:
            return {
                "max_drawdown": 0.0,
                "max_drawdown_date": None,
                "recovery_date": None,
                "recovery_days": None,
            }

        # Calculate cumulative returns and running maximum
        cumulative: pd.Series = (1 + returns).cumprod()  # type: ignore[assignment]
        running_max = cumulative.expanding().max()
        drawdown = (cumulative - running_max) / running_max

        max_dd = drawdown.min()
        max_dd_date = drawdown.idxmin()

        # Recovery analysis
        recovery_date = None
        recovery_days = None
        if max_dd_date in cumulative.index:
            post_dd = cumulative[max_dd_date:]
            recovery_level = running_max.loc[max_dd_date]
            recovery_series = post_dd[post_dd >= recovery_level]
            if not recovery_series.empty:
                recovery_date = recovery_series.index[0]
                recovery_days = (recovery_date - max_dd_date).days

        return {
            "max_drawdown": float(max_dd),
            "max_drawdown_date": max_dd_date,
            "recovery_date": recovery_date,
            "recovery_days": recovery_days,
        }

    def calculate_from_realized_pnls(self, realized_pnls: pd.Series) -> Optional[float]:
        """Calculate max drawdown from realized PnLs."""
        if realized_pnls is None or realized_pnls.empty:
            return 0.0

        # Convert PnLs to returns and calculate drawdown
        cumulative_pnl = realized_pnls.cumsum()
        running_max = cumulative_pnl.expanding().max()
        drawdown = cumulative_pnl - running_max

        return float(drawdown.min()) if not drawdown.empty else 0.0


class CalmarRatio(PortfolioStatistic):
    """Custom Calmar Ratio statistic (Annual Return / Max Drawdown)."""

    def calculate_from_returns(self, returns: pd.Series) -> float:
        """
        Calculate Calmar Ratio from returns series.

        Args:
            returns: Time-indexed returns series

        Returns:
            Calmar ratio value
        """
        if returns.empty:
            return 0.0

        # Calculate annualized return
        total_return = (1 + returns).prod() - 1  # type: ignore[operator]
        periods_per_year = 252  # Assume daily data
        if len(returns) > 0:
            annual_return = (1 + total_return) ** (periods_per_year / len(returns)) - 1  # type: ignore[operator]
        else:
            annual_return = 0.0

        # Calculate max drawdown
        max_dd_calc = MaxDrawdown()
        max_dd_result = max_dd_calc.calculate_from_returns(returns)
        max_dd = abs(max_dd_result["max_drawdown"])

        # Return Calmar ratio
        return float(annual_return / max_dd) if max_dd > 0 else 0.0

    def calculate_from_realized_pnls(self, realized_pnls: pd.Series) -> Optional[float]:
        """Calculate Calmar ratio from realized PnLs."""
        if realized_pnls is None or realized_pnls.empty:
            return 0.0

        # Convert PnLs to simple returns approximation
        # This is a simplified approach - in practice you'd want actual equity curve
        if len(realized_pnls) < 2:
            return 0.0

        total_pnl = realized_pnls.sum()
        initial_capital = 100000  # Assume $100k starting capital
        total_return = total_pnl / initial_capital

        # Annualize the return
        periods_per_year = 252
        annual_return = total_return * (periods_per_year / len(realized_pnls))

        # Calculate max drawdown
        max_dd_calc = MaxDrawdown()
        max_dd = abs(max_dd_calc.calculate_from_realized_pnls(realized_pnls) or 0.0)  # type: ignore[arg-type]

        return float(annual_return / max_dd) if max_dd > 0 else 0.0


class WinRate(PortfolioStatistic):
    """Custom Win Rate statistic compatible with Nautilus framework."""

    def calculate_from_realized_pnls(self, realized_pnls: pd.Series) -> Optional[float]:
        """
        Calculate win rate from realized PnLs series.

        Args:
            realized_pnls: Series of realized PnL values

        Returns:
            Win rate as a percentage (0.0 to 1.0)
        """
        if realized_pnls is None or realized_pnls.empty:
            return 0.0

        # Calculate winners and losers
        winners = [x for x in realized_pnls if x > 0.0]
        total_trades = len(realized_pnls)

        return len(winners) / max(1, total_trades) if total_trades > 0 else 0.0


class Expectancy(PortfolioStatistic):
    """The mean realized P&L of every trade, so trades times expectancy is the total.

    Nautilus' own up to 1.221; later versions leave break-even trades out of the mean.
    """

    def calculate_from_realized_pnls(self, realized_pnls: pd.Series) -> Optional[float]:
        """
        Calculate expectancy from realized PnLs series.

        Args:
            realized_pnls: Series of realized PnL values

        Returns:
            Expected value per trade
        """
        if realized_pnls is None or realized_pnls.empty:
            return 0.0

        # Summed exactly, so the order the trades were recorded in moves no digit.
        return math.fsum(realized_pnls) / len(realized_pnls)


class PerformanceCalculator:
    """
    Main performance calculation engine using Nautilus Trader analytics framework.

    This class integrates built-in Nautilus statistics with custom statistics
    to provide comprehensive performance metrics for backtests.
    """

    def __init__(self):
        """Initialize the performance calculator with Nautilus analyzer."""
        self.analyzer = PortfolioAnalyzer()
        self._register_statistics()

    def _register_statistics(self):
        """Register all required statistics with the analyzer."""

        # Built-in Nautilus statistics (work with returns)
        built_in_stats = [
            ProfitFactor(),
            ReturnsAverageWin(),
            ReturnsAverageLoss(),
        ]

        for stat in built_in_stats:
            self.analyzer.register_statistic(stat)

        # Custom statistics (work with both returns and realized PnLs)
        custom_stats = [MaxDrawdown(), CalmarRatio(), WinRate(), *kept_statistics()]

        for stat in custom_stats:
            self.analyzer.register_statistic(stat)

    def calculate_metrics(self, portfolio: Portfolio) -> Dict[str, Any]:
        """
        Calculate comprehensive performance metrics from Nautilus Portfolio.

        Args:
            portfolio: Nautilus Portfolio instance

        Returns:
            Dictionary containing all calculated metrics
        """
        # Get basic portfolio metrics
        portfolio_metrics = self._calculate_portfolio_metrics(portfolio)

        # For now, return basic portfolio metrics
        # Full Nautilus integration will be enhanced when we have actual backtest data
        return {
            **portfolio_metrics,
            "calculation_timestamp": pd.Timestamp.now(),
            "analyzer_ready": True,
            "statistics_registered": len(self.analyzer._statistics),
        }

    def calculate_metrics_from_data(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Calculate metrics from structured data (for testing).

        Args:
            data: Dictionary containing returns series, PnL data, etc.

        Returns:
            Dictionary containing calculated metrics
        """
        metrics = {}

        # Extract returns series if available
        if "return_series" in data and isinstance(data["return_series"], pd.Series):
            returns = data["return_series"]

            # Calculate metrics using our custom statistics
            max_dd_calc = MaxDrawdown()
            max_dd_result = max_dd_calc.calculate_from_returns(returns)

            calmar_calc = CalmarRatio()
            calmar_ratio = calmar_calc.calculate_from_returns(returns)

            sharpe_calc = CalendarDaySharpe()
            sharpe_ratio = sharpe_calc.calculate_from_returns(returns)

            sortino_calc = CalendarDaySortino()
            sortino_ratio = sortino_calc.calculate_from_returns(returns)

            volatility_calc = CalendarDayVolatility()
            volatility = volatility_calc.calculate_from_returns(returns)

            metrics.update(
                {
                    "sharpe_ratio": sharpe_ratio,
                    "sortino_ratio": sortino_ratio,
                    "volatility": volatility,
                    "max_drawdown": max_dd_result["max_drawdown"],
                    "max_drawdown_date": max_dd_result["max_drawdown_date"],
                    "calmar_ratio": calmar_ratio,
                    "total_return": float((1 + returns).prod() - 1),  # type: ignore[operator,arg-type]
                }
            )

        # Add basic portfolio data
        for key in ["total_pnl", "realized_pnl", "unrealized_pnl"]:
            if key in data:
                metrics[key] = data[key]

        # Calculate additional derived metrics
        if "trades" in data:
            trades = data["trades"]
            if trades:
                winning_trades = [t for t in trades if t.get("pnl", 0) > 0]
                losing_trades = [t for t in trades if t.get("pnl", 0) <= 0]

                metrics.update(
                    {
                        "total_trades": len(trades),
                        "winning_trades": len(winning_trades),
                        "losing_trades": len(losing_trades),
                        "win_rate": len(winning_trades) / len(trades) if trades else 0.0,
                        "avg_win": np.mean([t["pnl"] for t in winning_trades])
                        if winning_trades
                        else 0.0,
                        "avg_loss": np.mean([t["pnl"] for t in losing_trades])
                        if losing_trades
                        else 0.0,
                        "largest_win": max([t["pnl"] for t in winning_trades])
                        if winning_trades
                        else 0.0,
                        "largest_loss": min([t["pnl"] for t in losing_trades])
                        if losing_trades
                        else 0.0,
                    }
                )

        metrics["calculation_timestamp"] = pd.Timestamp.now()
        return metrics

    def calculate_metrics_from_backtest_result(self, backtest_result: Any) -> Dict[str, Any]:
        """
        Calculate metrics from a backtest result.

        Args:
            backtest_result: Backtest result containing trades and equity data

        Returns:
            Dictionary containing comprehensive metrics
        """
        # This will be implemented when we integrate with actual backtest results
        # For now, return a placeholder structure
        return {
            "total_return": 0.0,
            "sharpe_ratio": 0.0,
            "max_drawdown": 0.0,
            "win_rate": 0.0,
            "total_trades": 0,
            "calculation_timestamp": pd.Timestamp.now(),
            "status": "placeholder_implementation",
        }

    def _calculate_portfolio_metrics(self, portfolio: Portfolio) -> Dict[str, Any]:
        """Calculate basic metrics from Nautilus Portfolio."""
        try:
            return {
                "total_pnl": float(portfolio.total_pnl()),
                "unrealized_pnl": sum(portfolio.unrealized_pnls().values())
                if portfolio.unrealized_pnls()
                else 0.0,
                "realized_pnl": sum(portfolio.realized_pnls().values())
                if portfolio.realized_pnls()
                else 0.0,
                "net_exposure": sum(portfolio.net_exposures().values())
                if portfolio.net_exposures()
                else 0.0,
            }
        except Exception as e:
            # Return safe defaults if portfolio access fails
            return {
                "total_pnl": 0.0,
                "unrealized_pnl": 0.0,
                "realized_pnl": 0.0,
                "net_exposure": 0.0,
                "error": str(e),
            }

    def get_registered_statistics(self) -> List[str]:
        """Get list of registered statistic names."""
        return list(self.analyzer._statistics.keys())

    def calculate_custom_metrics(self, returns: pd.Series) -> Dict[str, Any]:
        """
        Calculate custom metrics from returns series.

        Args:
            returns: Time-indexed returns series

        Returns:
            Dictionary of custom metric calculations
        """
        if returns.empty:
            return {}

        max_dd = MaxDrawdown()
        max_dd_result = max_dd.calculate_from_returns(returns)

        calmar = CalmarRatio()
        calmar_ratio = calmar.calculate_from_returns(returns)

        return {
            "max_drawdown": max_dd_result["max_drawdown"],
            "max_drawdown_date": max_dd_result["max_drawdown_date"],
            "recovery_date": max_dd_result["recovery_date"],
            "recovery_days": max_dd_result["recovery_days"],
            "calmar_ratio": calmar_ratio,
        }
