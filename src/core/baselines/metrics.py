"""The eight comparison metrics, vectorized over iterations (design D8).

Every row of a ``TradeBook`` is one set of non-overlapping long trades at their *fill* bars
(``-1`` marks a trade an iteration could not place). The strategy's own trades are a book of
one row, so both sides of the comparison come out of this code.

- Trade level: net P&L = ``qty x (exit - entry)`` less both fills' costs. Profit factor is
  net wins over net losses (+inf with no losses, NaN with no trades), win rate the share of
  trades with P&L above zero, average trade the mean net P&L, total return ``sum(P&L) / start``.
- Daily mark-to-market equity at the last bar of each UTC day, as
  ``mark_to_market.daily_equity`` builds it: cash moves at every fill, the at-most-one open
  trade is marked at the day-end close. Sharpe, max drawdown and CAGR then use the formulas
  of ``risk_metrics`` (252 days, the first return from the starting balance) and
  ``_calculate_cagr`` (whole days between the first and last bar, 365.25 to the year). A unit
  test pins the two paths together.
- Exposure = bar intervals held / bar intervals in the window (reported only here).

Equity is built in chunks of iterations, so 1000 x 5000 days never sits in memory at once.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from src.core.baselines.costs import CostSpec, commission
from src.core.baselines.inputs import BarSeries

METRICS = (
    "total_return",
    "cagr",
    "profit_factor",
    "win_rate",
    "avg_trade",
    "sharpe",
    "max_drawdown",
    "exposure",
)
TRADING_DAYS = 252
CHUNK = 250
NS_PER_DAY = 86_400 * 1_000_000_000


@dataclass(frozen=True)
class TradeBook:
    """``(iterations, n)`` trades at their fill bars and fill prices; ``entry_bar < 0`` unplaced."""

    entry_bar: np.ndarray
    exit_bar: np.ndarray
    qty: np.ndarray
    entry_px: np.ndarray
    exit_px: np.ndarray

    @property
    def valid(self) -> np.ndarray:
        return self.entry_bar >= 0


def _sorted(book: TradeBook) -> TradeBook:
    """Each row in entry order, unplaced trades last."""
    key = np.where(book.valid, book.entry_bar, np.iinfo(np.int64).max)
    order = np.argsort(key, axis=1, kind="stable")
    return TradeBook(
        *(np.take_along_axis(np.asarray(a), order, axis=1) for a in book.__dict__.values())
    )


def _trade_metrics(pnl: np.ndarray, valid: np.ndarray, start: float) -> dict[str, np.ndarray]:
    count = valid.sum(axis=1)
    wins = np.where(pnl > 0, pnl, 0.0).sum(axis=1)
    losses = -np.where(pnl < 0, pnl, 0.0).sum(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        pf = np.where(losses > 0, wins / losses, np.where(wins > 0, np.inf, np.nan))
        pf = np.where(count > 0, pf, np.nan)
        win_rate = np.where(count > 0, ((pnl > 0) & valid).sum(axis=1) / count, np.nan)
        avg = np.where(count > 0, pnl.sum(axis=1) / count, np.nan)
    return {
        "total_return": pnl.sum(axis=1) / start,
        "profit_factor": pf,
        "win_rate": win_rate,
        "avg_trade": avg,
    }


def _daily_equity(
    bars: BarSeries, book: TradeBook, pnl: np.ndarray, entry_cost: np.ndarray, start: float
) -> np.ndarray:
    """``(rows, days)`` equity at each day-end bar."""
    rows, n = book.qty.shape
    days = len(bars.day_end_idx)
    valid = book.valid
    exit_day = np.where(valid, bars.bar_day[np.maximum(book.exit_bar, 0)], days)
    realized = np.zeros((rows, days + 1))
    np.add.at(realized, (np.repeat(np.arange(rows), n), exit_day.ravel()), pnl.ravel())
    equity = start + np.cumsum(realized, axis=1)[:, :days]
    if n == 0:
        return equity
    # The at-most-one open trade at each day end: the last entry at or before it.
    span = len(bars) + 1
    offsets = (np.arange(rows) * span)[:, None]
    flat = np.where(valid, book.entry_bar, len(bars)) + offsets
    ends = bars.day_end_idx[None, :] + offsets
    k = np.searchsorted(flat.ravel(), ends.ravel(), side="right").reshape(rows, days)
    k = k - (np.arange(rows) * n)[:, None] - 1
    has = k >= 0
    kk = np.maximum(k, 0)
    take = lambda a: np.take_along_axis(a, kk, axis=1)  # noqa: E731
    open_now = has & take(valid) & (take(book.exit_bar) > bars.day_end_idx[None, :])
    marked = take(book.qty) * (bars.close[bars.day_end_idx][None, :] - take(book.entry_px))
    return equity + np.where(open_now, marked - take(entry_cost), 0.0)


def _risk(equity: np.ndarray, start: float) -> dict[str, np.ndarray]:
    values = np.concatenate((np.full((len(equity), 1), start), equity), axis=1)
    peaks = np.maximum.accumulate(values, axis=1)
    max_dd = np.minimum(((values - peaks) / peaks).min(axis=1), 0.0)
    returns = values[:, 1:] / values[:, :-1] - 1
    if returns.shape[1] < 2:
        return {"max_drawdown": max_dd, "sharpe": np.full(len(equity), np.nan)}
    deviation = returns.std(axis=1, ddof=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        sharpe = returns.mean(axis=1) / deviation * math.sqrt(TRADING_DAYS)
    sharpe = np.where((deviation > 0) & np.isfinite(sharpe), sharpe, np.nan)
    return {"max_drawdown": max_dd, "sharpe": sharpe}


def _cagr(final: np.ndarray, start: float, bars: BarSeries) -> np.ndarray:
    days = int((bars.ts_ns[-1] - bars.ts_ns[0]) // NS_PER_DAY)
    if start <= 0 or days <= 0:
        return np.full(len(final), np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        growth = np.where(final > 0, final / start, np.nan) ** (365.25 / days) - 1
    return growth


def compute_metrics(
    bars: BarSeries, book: TradeBook, spec: CostSpec, start: float, chunk: int = CHUNK
) -> dict[str, np.ndarray]:
    """The eight metrics for every row of ``book``, one array of ``rows`` values each."""
    book = _sorted(book)
    valid = book.valid
    qty = np.where(valid, book.qty, 0.0)
    entry_cost = commission(qty, book.entry_px, spec)
    exit_cost = commission(qty, book.exit_px, spec)
    pnl = np.where(valid, qty * (book.exit_px - book.entry_px) - entry_cost - exit_cost, 0.0)
    out = _trade_metrics(pnl, valid, start)
    held = np.where(valid, book.exit_bar - book.entry_bar, 0).sum(axis=1)
    out["exposure"] = held / max(len(bars) - 1, 1)

    parts: dict[str, list[np.ndarray]] = {"max_drawdown": [], "sharpe": [], "cagr": []}
    for lo in range(0, len(qty), chunk):
        rows = slice(lo, lo + chunk)
        sub = TradeBook(*(np.asarray(a)[rows] for a in book.__dict__.values()))
        equity = _daily_equity(bars, sub, pnl[rows], entry_cost[rows], start)
        for key, value in _risk(equity, start).items():
            parts[key].append(value)
        parts["cagr"].append(_cagr(equity[:, -1], start, bars))
    for key, chunks in parts.items():
        out[key] = np.concatenate(chunks) if chunks else np.zeros(0)
    return {name: out[name] for name in METRICS}
