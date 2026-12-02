"""Trade view, alignment and cross-run correlation by regime bucket (design.md 5.7, 6).

Tables beside the daily view, which stays the reference (a trade entered in one regime can
exit in another). Descriptive in phase 2; from ``report_version=3`` (phase 4) each row and
alignment group also carries a 90% i.i.d. expectancy interval (the stored metrics' interval
helper, ``src.core.robustness.bootstrap``), the trade view a reconciliation against the run's
``total_trades``, and trend families the with- vs counter-trend expectancy test the
direction-gate verdict reads (``src.core.regimes.verdicts``).

- **Trade view**: closed trades bucketed by the label in force on their entry day (the same
  lag rule as the daily view); unlabelled entries in their own row; open trades counted apart.
  Win rate and profit factor are the stored metrics' definitions
  (``src.core.robustness.bootstrap``).
- **Alignment**: ``BUY`` under ``up`` or ``SELL`` under ``down`` is with-trend, the reverse is
  counter-trend, and a trade entered with no trend label is unclassified, never counted in
  either group.
- **Correlation**: Pearson of daily returns on the days every run shares, over the full window
  and inside each bucket; ``None`` where a run never moved, and per bucket ``None`` with
  ``insufficient`` under ``min_days`` shared days. The matrix is the robustness module's
  (``src.core.robustness.portfolio.correlation``), rounded to 4 places.
"""

from collections.abc import Callable
from datetime import date
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

from src.core.regimes.bootstrap import CHUNK, CONFIDENCE, percentile_bounds, two_sided_p
from src.core.robustness import portfolio as pf
from src.core.robustness.bootstrap import profit_factor, statistic_interval, win_rate

if TYPE_CHECKING:  # attribution imports this module
    from src.core.regimes.attribution import TradeRecord

UNLABELLED = "unlabelled"
#: Extra keys for a row from its closed trades' P&L (phase 4: the expectancy interval).
Extra = Callable[[np.ndarray], dict[str, Any]] | None


def _round(value: float | None, places: int = 4) -> float | None:
    return None if value is None or not np.isfinite(value) else round(float(value), places)


def trade_metrics(pnls: list[float]) -> dict[str, Any]:
    """Trades, win rate, average win and loss, expectancy and profit factor."""
    values = np.asarray(pnls, dtype=float)
    wins, losses = values[values > 0], values[values < 0]
    return {
        "trades": int(len(values)),
        "win_rate": _round(win_rate(values)),
        "avg_win": _round(float(wins.mean()) if len(wins) else None, 2),
        "avg_loss": _round(float(losses.mean()) if len(losses) else None, 2),
        "expectancy": _round(float(values.mean()) if len(values) else None, 2),
        "profit_factor": _round(profit_factor(values)),
        "pnl": round(float(values.sum()), 2),
    }


def _with_extra(pnls: list[float], extra: Extra) -> dict[str, Any]:
    row = trade_metrics(pnls)
    return row if extra is None else row | extra(np.asarray(pnls, dtype=float))


def expectancy_interval(
    pnls: np.ndarray, *, samples: int, seed: int, min_trades: int
) -> dict[str, Any]:
    """The 90% i.i.d. bootstrap interval on mean P&L per trade, and the insufficient flag
    (fewer than ``min_trades`` trades: reported, never cited by a verdict)."""
    values = np.asarray(pnls, dtype=float)
    found = {"low": None, "high": None}
    if len(values) >= 2:
        found = statistic_interval(
            values, np.mean, iterations=samples, seed=seed, confidence=CONFIDENCE
        )
    return {
        "expectancy_ci_low": _round(found["low"], 2),
        "expectancy_ci_high": _round(found["high"], 2),
        "insufficient": len(values) < min_trades,
    }


def trade_view(
    trades: list["TradeRecord"],
    entry_buckets: list[str | None],
    order: tuple[str, ...],
    extra: Extra = None,
) -> dict[str, Any]:
    """Closed trades per bucket of their entry day, plus the unlabelled row and open count."""
    closed = [(t, b) for t, b in zip(trades, entry_buckets) if t.exit is not None]
    rows = [
        {"bucket": bucket, **_with_extra([t.pnl for t, b in closed if b == bucket], extra)}
        for bucket in order
    ]
    unlabelled = {
        "bucket": UNLABELLED,
        **_with_extra([t.pnl for t, b in closed if b not in order], extra),
    }
    return {
        "rows": rows,
        "unlabelled": unlabelled,
        "closed_trades": len(closed),
        "open_trades": len(trades) - len(closed),
    }


def alignment_group(side: str, direction: str | None) -> str:
    """``with_trend`` (BUY under up, SELL under down), ``counter_trend``, or ``unclassified``
    with no trend direction."""
    if direction not in ("up", "down"):
        return "unclassified"
    long = side.upper() == "BUY"
    return "with_trend" if long == (direction == "up") else "counter_trend"


def trade_reconciliation(
    view: dict[str, Any], *, total_trades: int | None, trade_rows: int
) -> dict[str, Any]:
    """Spec exit check: the closed rows, ``unlabelled`` included, sum to the run's
    ``total_trades``, and closed plus open trades are the stored trade rows. ``reconciles``
    is ``None`` when the run has no stored ``total_trades`` to check against."""
    closed_sum = sum(r["trades"] for r in view["rows"]) + view["unlabelled"]["trades"]
    counted = closed_sum == view["closed_trades"] and closed_sum + view["open_trades"] == trade_rows
    return {
        "closed_sum": closed_sum,
        "total_trades": total_trades,
        "open_trades": view["open_trades"],
        "trade_rows": trade_rows,
        "reconciles": None if total_trades is None else counted and closed_sum == total_trades,
    }


def _groups(trades: list["TradeRecord"], directions: list[str | None]) -> dict[str, list[float]]:
    groups: dict[str, list[float]] = {"with_trend": [], "counter_trend": [], "unclassified": []}
    for trade, direction in zip(trades, directions):
        if trade.exit is not None:
            groups[alignment_group(trade.side, direction)].append(trade.pnl)
    return groups


def alignment(
    trades: list["TradeRecord"], entry_directions: list[str | None], extra: Extra = None
) -> list[dict]:
    """Trade-view metrics of closed with-trend, counter-trend and unclassified trades."""
    groups = _groups(trades, entry_directions)
    return [{"group": name, **_with_extra(pnls, extra)} for name, pnls in groups.items()]


def direction_test(
    trades: list["TradeRecord"], entry_directions: list[str | None], *, samples: int, seed: int
) -> dict[str, Any]:
    """With-trend minus counter-trend expectancy over closed trades: the point, a 90%
    percentile interval and a two-sided p-value from an i.i.d. two-sample bootstrap (each
    group resampled on its own, seeded). Unclassified trades are never read. The direction
    gate's Holm test (design.md 5.8, D21)."""
    groups = _groups(trades, entry_directions)
    a = np.asarray(groups["with_trend"], dtype=float)
    b = np.asarray(groups["counter_trend"], dtype=float)
    out: dict[str, Any] = {"with_trend": len(a), "counter_trend": len(b)}
    out |= {"point": None, "low": None, "high": None, "p_value": None}
    if len(a) < 2 or len(b) < 2:
        return out
    rng = np.random.default_rng(seed)
    chunks = []
    for start in range(0, samples, CHUNK):  # memory CHUNK x trades, whatever the samples
        size = min(CHUNK, samples - start)
        with_means = a[rng.integers(0, len(a), (size, len(a)))].mean(axis=1)
        chunks.append(with_means - b[rng.integers(0, len(b), (size, len(b)))].mean(axis=1))
    draws = np.concatenate(chunks)
    low, high = percentile_bounds(draws, CONFIDENCE) or (None, None)
    p_value = two_sided_p(draws)
    return out | {
        "point": _round(float(a.mean() - b.mean()), 2),
        "low": _round(low, 2),
        "high": _round(high, 2),
        "p_value": None if p_value is None else round(p_value, 6),
    }


def _matrix(frame: pd.DataFrame) -> dict[str, dict[str, float | None]]:
    """``src.core.robustness.portfolio.correlation`` rounded to 4 places (a flat run, or
    fewer than two days, correlates with nothing). A run with an undefined (NaN or
    infinite) return on any shared day correlates with nothing either: pandas would drop
    the day pairwise, the phase 2 matrix did not (D30)."""
    broken = {str(c) for c in frame.columns if not np.isfinite(frame[c].to_numpy(float)).all()}
    return {
        a: {b: None if {a, b} & broken else _round(v) for b, v in row.items()}
        for a, row in pf.correlation(frame).items()
    }


def correlation(
    returns: dict[str, pd.Series],
    buckets: dict[date, str | None],
    order: tuple[str, ...],
    min_days: int,
) -> dict[str, Any]:
    """Pearson matrices of daily returns on the shared days: overall and per bucket."""
    frame = pd.concat(returns, axis=1, join="inner").sort_index()
    labels = np.array([buckets.get(d) for d in frame.index], dtype=object)
    rows = []
    for bucket in order:
        inside = frame[labels == bucket]
        enough = len(inside) >= min_days
        rows.append(
            {
                "bucket": bucket,
                "days": int(len(inside)),
                "insufficient": not enough,
                "matrix": _matrix(inside) if enough else None,
            }
        )
    return {"shared_days": int(len(frame)), "overall": _matrix(frame), "buckets": rows}
