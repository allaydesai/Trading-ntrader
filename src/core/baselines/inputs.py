"""What the random-entry baseline is computed from: the run's bars and its trades.

Plain dataclasses with no Nautilus imports; ``adapter.py`` builds them from a finished
engine run. Bar indices are positions in the run's bar series. A trade's bars are its
*signal* bars (the bar whose close decided the entry or the exit), not the bars it filled
on: ``conventions.py`` maps fills to signal bars.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

NS_PER_DAY = 86_400 * 1_000_000_000


@dataclass(frozen=True)
class BarSeries:
    """The run's bars as arrays, with the last bar of each UTC day indexed.

    ``day_end_idx[d]`` is the index of day ``d``'s last bar and ``bar_day[i]`` the day of
    bar ``i``. Daily equity is marked at the day-end bars, as ``mark_to_market`` does.
    """

    ts_ns: np.ndarray
    open: np.ndarray
    close: np.ndarray
    day_end_idx: np.ndarray = field(repr=False)
    bar_day: np.ndarray = field(repr=False)

    @classmethod
    def from_arrays(cls, ts_ns: np.ndarray, open_: np.ndarray, close: np.ndarray) -> BarSeries:
        """Build the series; ``ts_ns`` must be strictly increasing.

        Raises:
            ValueError: The arrays differ in length, are empty or are not in time order.
        """
        ts = np.asarray(ts_ns, dtype=np.int64)
        opens = np.asarray(open_, dtype=float)
        closes = np.asarray(close, dtype=float)
        if not (len(ts) == len(opens) == len(closes)) or len(ts) == 0:
            raise ValueError("ts, open and close must be non-empty and the same length")
        if np.any(np.diff(ts) <= 0):
            raise ValueError("bar timestamps must be strictly increasing")
        days = ts // NS_PER_DAY
        last_of_day = np.append(days[1:] != days[:-1], True)
        day_end_idx = np.flatnonzero(last_of_day)
        bar_day = np.concatenate(([0], np.cumsum(days[1:] != days[:-1])))
        return cls(ts, opens, closes, day_end_idx, bar_day)

    def __len__(self) -> int:
        return len(self.ts_ns)

    @property
    def is_daily(self) -> bool:
        """One bar per UTC day (a daily bar decides on its own close)."""
        return len(self.day_end_idx) == len(self.ts_ns)

    def slice(self, start: int, stop: int) -> BarSeries:
        """Bars ``[start, stop)`` as a series of their own (indices rebased to 0)."""
        return BarSeries.from_arrays(
            self.ts_ns[start:stop], self.open[start:stop], self.close[start:stop]
        )


@dataclass(frozen=True)
class StrategyTrade:
    """One strategy trade at its signal bars; ``exit_bar`` None while it is open.

    ``realized_pnl`` is the engine's net P&L for the trade (reconciliation only).

    Raises:
        ValueError: The exit signal bar is before the entry signal bar.
    """

    entry_bar: int
    exit_bar: int | None
    qty: float
    entry_price: float
    exit_price: float | None = None
    side: str = "LONG"
    realized_pnl: float | None = None

    def __post_init__(self) -> None:
        if self.exit_bar is not None and self.exit_bar < self.entry_bar:
            raise ValueError(f"exit bar {self.exit_bar} is before entry bar {self.entry_bar}")

    @property
    def is_closed(self) -> bool:
        return self.exit_bar is not None

    @property
    def holding_bars(self) -> int:
        """Exit signal bar minus entry signal bar."""
        if self.exit_bar is None:
            raise ValueError("an open trade has no holding period")
        return self.exit_bar - self.entry_bar

    @property
    def entry_notional(self) -> float:
        return self.qty * self.entry_price


@dataclass(frozen=True)
class LongSelection:
    """The closed long trades the baseline mirrors, and how many trades were left out."""

    kept: list[StrategyTrade]
    excluded_short: int
    excluded_open: int


def select_closed_longs(trades: list[StrategyTrade]) -> LongSelection:
    """Keep closed long trades; count the short and the still-open trades left out."""
    shorts = [t for t in trades if t.side != "LONG"]
    longs = [t for t in trades if t.side == "LONG"]
    kept = [t for t in longs if t.is_closed]
    return LongSelection(kept, len(shorts), len(longs) - len(kept))
