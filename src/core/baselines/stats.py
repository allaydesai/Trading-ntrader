"""Where the strategy sits in the baseline distribution, and the verdict lines (design D9).

Every metric is "higher is better" here (max drawdown is a negative fraction, so a shallower
one is higher). Undefined values are NaN: a NaN baseline iteration is left out of the
comparison, and a NaN strategy value is reported as unavailable (``None``), never as zero. A
profit factor with no losing trade is +inf and compares as such.

- Percentile rank: the share of iterations strictly below the strategy, plus half the ties.
- Empirical one-sided p-value: ``(1 + #{baseline >= strategy}) / (iterations + 1)``.
- Percentiles use the inverted CDF, so they are values the baseline actually took (an
  interpolation between a finite profit factor and +inf would be meaningless).
"""

from __future__ import annotations

import math

import numpy as np

P_VALUE_METRICS = ("profit_factor", "avg_trade", "sharpe")
ALPHA = 0.05
_LABELS = {"profit_factor": "PF", "avg_trade": "avg trade", "sharpe": "Sharpe"}


def _defined(value: float | None) -> bool:
    return value is not None and not math.isnan(value)


def _clean(baseline: np.ndarray) -> np.ndarray:
    values = np.asarray(baseline, dtype=float)
    return values[~np.isnan(values)]


def percentile_rank(strategy: float | None, baseline: np.ndarray) -> float | None:
    values = _clean(baseline)
    if not _defined(strategy) or len(values) == 0:
        return None
    below = np.sum(values < strategy)
    ties = np.sum(values == strategy)
    return float(100 * (below + 0.5 * ties) / len(values))


def p_value(strategy: float | None, baseline: np.ndarray) -> float | None:
    values = _clean(baseline)
    if not _defined(strategy) or len(values) == 0:
        return None
    return float((1 + np.sum(values >= strategy)) / (len(values) + 1))


def summarize(strategy: float | None, baseline: np.ndarray) -> dict[str, float | None]:
    """Strategy value, the baseline's p5/p50/p95, the rank and the p-value of one metric."""
    values = _clean(baseline)
    pcts: list[float | None] = [None, None, None]
    if len(values):
        pcts = [float(v) for v in np.percentile(values, [5, 50, 95], method="inverted_cdf")]
    return {
        "strategy": float(strategy) if _defined(strategy) else None,  # type: ignore[arg-type]
        "p5": pcts[0],
        "p50": pcts[1],
        "p95": pcts[2],
        "rank": percentile_rank(strategy, values),
        "p_value": p_value(strategy, values),
    }


def _yes(p: float | None) -> str:
    return "YES" if p is not None and p <= ALPHA else "NO"


def verdicts(variant: str, p_values: dict[str, float | None], shortfall_pct: float) -> list[str]:
    """The headline PF verdict, then secondary lines for each other p-value metric given."""
    head = f"Beats random ({variant}) at the 95th percentile on PF: "
    head += _yes(p_values.get("profit_factor"))
    if shortfall_pct > 0:
        head += f" (shortfall in {shortfall_pct:.1f}% of iterations)"
    lines = [head]
    for metric in ("avg_trade", "sharpe"):
        if metric in p_values:
            lines.append(
                f"Beats random ({variant}) at the 95th percentile on {_LABELS[metric]} "
                f"(secondary): {_yes(p_values[metric])}"
            )
    return lines
