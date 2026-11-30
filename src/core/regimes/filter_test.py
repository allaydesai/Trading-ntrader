"""The phase 6 filter test: does gating a detector bucket beat removing random days?
(design.md section 7, D31-D35; spec "Filter test must beat random removal").

Pure, no database, and **detector labels only**: this module never imports the ground-truth
module (``tests/unit/governance/test_regime_ground_truth_boundary.py`` names it forbidden),
and ``bucket_flags`` refuses a ground-truth calendar.

1. ``split_by_date``: the run's labelled days in date order, the first ``n // 2`` the first
   half (an odd day goes to the second).
2. ``confirm``: the bucket's mean daily return over the first half, its stationary-bootstrap
   90% interval (the profile's resampler, over the first-half timeline). Confirmed only when
   the interval lies entirely below zero and the bucket has ``min_days`` days and
   ``min_trades`` trades entered in the first half; otherwise ``bucket_not_confirmed`` and
   no baseline is drawn.
3. The second half's bucket days are scaled by ``SCALES[mode]`` (0.5 or 0); its annualised
   Sharpe and max drawdown (compounded, a negative fraction) are recorded.
4. ``REMOVALS`` (1,000) seeded random versions of the second half scale exactly as many
   days, in non-overlapping contiguous runs of the first half's median spell length (rounded
   half up, minimum 1). Every run is full length except the last, which is shortened to make
   the total exact. Runs are placed uniformly over all non-overlapping arrangements.
5. Pass only when the filtered Sharpe **and** max drawdown both beat (strictly) the 95th
   percentile of the random versions'; drawdowns are negative, so a higher one is shallower.
   A pass is ``candidate``; it is ``rule`` once another instrument or period's pass is on
   record for the same bucket definition (the caller says so: ``corroborated``).

A **bucket** is a detector family's label bucket (``sma200/volatility`` ``down/high``: the
days labelled so, lag-aligned), or for a trend family a direction bucket, ``counter_trend``
or ``with_trend``: the days a position is held from a trade entered against (with) the trend
label in force on its entry day, the same alignment the phase 4 direction test reads.
"""

from dataclasses import dataclass
from datetime import date
from typing import Any

import numpy as np

from src.core.regimes.attribution import (
    Calendar,
    TradeRecord,
    families_of,
    family_labels,
    held,
    utc_date,
)
from src.core.regimes.bootstrap import CHUNK, CONFIDENCE, bucket_intervals
from src.core.regimes.trade_view import alignment_group
from src.core.robustness.bootstrap import TRADING_DAYS

#: Filter modes and the factor each scales a flagged day's return by.
SCALES = {"half": 0.5, "off": 0.0}
REMOVALS = 1000
PERCENTILE = 95
DIRECTION_BUCKETS = ("counter_trend", "with_trend")
FLAGGED = "flagged"
#: design.md section 7, stated in every report.
LIMITS = (
    "Scaling stored daily returns ignores the extra commission of resizing, intraday path, "
    "and how the strategy's entries interact with the gate. A filter that passes here still "
    "needs an engine run with the gate built into the strategy, which counts as trials "
    "(spec step 6) and is outside this change."
)


@dataclass(frozen=True)
class Flags:
    """Which run days a bucket flags, which carry a label, and its trades' entry dates."""

    flags: np.ndarray
    labelled: np.ndarray
    entries: list[date]


def _check_bucket(calendar: Calendar, family: str, bucket: str) -> tuple[str, ...]:
    if calendar.label_set != "detector":
        raise ValueError("the filter test reads detector labels only")
    families = families_of(calendar)
    if family not in families:
        raise ValueError(f"unknown detector family '{family}'; use one of {sorted(families)}")
    order = families[family]
    if bucket not in (*order, *DIRECTION_BUCKETS):
        raise ValueError(f"unknown bucket '{bucket}' for {family}: use {order + DIRECTION_BUCKETS}")
    return order


def _direction(trade: TradeRecord, label: str | None) -> str:
    """The trade's alignment at entry, read off the trend half of the entry-day label."""
    return alignment_group(trade.side, label.split("/")[0] if label else None)


def bucket_flags(
    days: list[date], calendar: Calendar, trades: list[TradeRecord], family: str, bucket: str,
    *, lag: int,
) -> Flags:  # fmt: skip
    """The days ``bucket`` flags among ``days``, the labelled ones, and the entry dates of
    the trades entered in it (label bucket: entry-day label; direction bucket: the trade's
    alignment at entry)."""
    _check_bucket(calendar, family, bucket)
    day_labels = family_labels(days, calendar, family, lag=lag)
    labelled = np.array([b is not None for b in day_labels], dtype=bool)
    entry_days = [utc_date(t.entry) for t in trades]
    entry_labels = family_labels(entry_days, calendar, family, lag=lag)
    if bucket in DIRECTION_BUCKETS:
        chosen = [i for i, t in enumerate(trades) if _direction(t, entry_labels[i]) == bucket]
        flags = held(days, trades)[:, chosen].any(axis=1) & labelled
    else:
        chosen = [i for i, b in enumerate(entry_labels) if b == bucket]
        flags = np.array([b == bucket for b in day_labels], dtype=bool)
    return Flags(flags, labelled, [entry_days[i] for i in chosen])


def split_by_date(days: list[date]) -> tuple[list[date], list[date]]:
    """The labelled days in date order, halved: the first ``n // 2`` and the rest."""
    ordered = sorted(days)
    if len(ordered) < 2:
        raise ValueError("the filter test needs at least two labelled days")
    half = len(ordered) // 2
    return ordered[:half], ordered[half:]


def spell_lengths(flags: np.ndarray) -> list[int]:
    """Lengths of the contiguous runs of flagged days, in order."""
    padded = np.concatenate([[False], np.asarray(flags, dtype=bool), [False]])
    edges = np.flatnonzero(np.diff(padded.astype(int)))
    return [int(b - a) for a, b in zip(edges[::2], edges[1::2])]


def run_length(spells: list[int]) -> int:
    """The median spell length, rounded half up, at least 1 (spells 2 and 3 → 3)."""
    if not spells:
        return 1
    return max(1, int(np.floor(float(np.median(spells)) + 0.5)))


def run_lengths(total: int, length: int) -> list[int]:
    """Runs of ``length`` days taking exactly ``total``: only the last may be shorter."""
    full, rest = divmod(total, length)
    return [length] * full + ([rest] if rest else [])


def removal_starts(
    n: int, lengths: list[int], *, samples: int, rng: np.random.Generator
) -> np.ndarray:
    """``(samples, runs)`` first days of the runs, in order and never overlapping, uniform
    over every such arrangement: the runs and the ``n - total`` free days are a sequence,
    and the runs' places in it are a uniform choice of ``runs`` of its ``free + runs``
    slots."""
    count, free = len(lengths), n - sum(lengths)
    if free < 0:
        raise ValueError("the runs are longer than the timeline")
    slots = free + count
    keys = rng.random((samples, slots))
    picks = np.sort(np.argpartition(keys, count - 1, axis=1)[:, :count], axis=1)
    before = np.concatenate([[0], np.cumsum(lengths)[:-1]])
    return picks - np.arange(count) + before


def removal_masks(
    n: int, lengths: list[int], *, samples: int, rng: np.random.Generator
) -> np.ndarray:
    """``(samples, n)``: the days each random version scales."""
    starts = removal_starts(n, lengths, samples=samples, rng=rng)
    run_of = np.repeat(np.arange(len(lengths)), lengths)
    within = np.concatenate([np.arange(k) for k in lengths]) if lengths else np.zeros(0, int)
    masks = np.zeros((samples, n), dtype=bool)
    masks[np.arange(samples)[:, None], starts[:, run_of] + within] = True
    return masks


def scaled(returns: np.ndarray, flags: np.ndarray, scale: float) -> np.ndarray:
    """``returns`` with the flagged days' returns multiplied by ``scale``."""
    return np.where(flags, np.asarray(returns, dtype=float) * scale, returns)


def sharpe_and_drawdown(returns: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Per row: annualised Sharpe (mean / sd ddof 1 x √252, NaN with no spread) and max
    drawdown of the compounded curve from 1 (a negative fraction, 0 with none)."""
    returns = np.atleast_2d(np.asarray(returns, dtype=float))
    deviation = returns.std(axis=1, ddof=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        sharpe = np.where(deviation > 0, returns.mean(axis=1) / deviation, np.nan)
    curve = np.cumprod(1.0 + returns, axis=1)
    peak = np.maximum(np.maximum.accumulate(curve, axis=1), 1.0)
    drawdown = np.minimum((curve / peak - 1.0).min(axis=1), 0.0)
    return sharpe * np.sqrt(TRADING_DAYS), drawdown


def beats_baseline(
    sharpe: float | None, drawdown: float, sharpes: np.ndarray, drawdowns: np.ndarray
) -> dict[str, Any]:
    """Whether the filtered Sharpe and max drawdown each beat (strictly) the 95th percentile
    of the random versions'; the pass needs both."""
    finite = sharpes[np.isfinite(sharpes)]
    sharpe_p95 = float(np.percentile(finite, PERCENTILE)) if len(finite) else None
    drawdown_p95 = float(np.percentile(drawdowns, PERCENTILE))
    beats = {
        "sharpe": sharpe is not None and sharpe_p95 is not None and bool(sharpe > sharpe_p95),
        "max_drawdown": bool(drawdown > drawdown_p95),
    }
    return {
        "sharpe_p95": sharpe_p95,
        "max_drawdown_p95": drawdown_p95,
        "sharpe_share_below": None
        if sharpe is None or not len(finite)
        else float(np.mean(finite < sharpe)),
        "max_drawdown_share_below": float(np.mean(drawdowns < drawdown)),
        "beats": beats,
        "passed": beats["sharpe"] and beats["max_drawdown"],
    }


def status(passed: bool, *, corroborated: bool) -> str:
    """``fail``; ``candidate`` for a pass; ``rule`` for a pass another instrument or period
    has also passed."""
    if not passed:
        return "fail"
    return "rule" if corroborated else "candidate"


def _number(value: float) -> float | None:
    return float(value) if np.isfinite(value) else None


def confirm(
    returns: np.ndarray, flags: np.ndarray, trades_entered: int,
    *, min_days: int, min_trades: int, samples: int, seed: int,
) -> dict[str, Any]:  # fmt: skip
    """The first-half confirmation: the bucket's interval entirely below zero, with
    ``min_days`` days and ``min_trades`` trades entered."""
    labels = np.array([FLAGGED if f else None for f in flags], dtype=object)
    interval = bucket_intervals(returns, labels, [FLAGGED], samples=samples, seed=seed)
    found = interval["buckets"][FLAGGED]
    days = int(flags.sum())
    insufficient = days < min_days or trades_entered < min_trades
    below = found["high"] is not None and found["high"] < 0
    reason = "insufficient" if insufficient else (None if below else "interval_not_below_zero")
    return {
        "confirmed": reason is None,
        "reason": reason,
        "flagged_days": days,
        "trades_entered": trades_entered,
        "mean_daily_return": float(returns[flags].mean()) if days else None,
        "ci_low": found["low"],
        "ci_high": found["high"],
        "confidence": CONFIDENCE,
        "insufficient": insufficient,
    }


def _baseline(
    returns: np.ndarray, lengths: list[int], scale: float, *, samples: int, seed: int
) -> tuple[np.ndarray, np.ndarray]:
    """Every random version's Sharpe and max drawdown, ``CHUNK`` versions at a time."""
    rng = np.random.default_rng(seed)
    sharpes, drawdowns = [], []
    for start in range(0, samples, CHUNK):
        size = min(CHUNK, samples - start)
        masks = removal_masks(len(returns), lengths, samples=size, rng=rng)
        sharpe, drawdown = sharpe_and_drawdown(np.where(masks, returns * scale, returns))
        sharpes.append(sharpe)
        drawdowns.append(drawdown)
    return np.concatenate(sharpes), np.concatenate(drawdowns)


def _metrics(returns: np.ndarray) -> dict[str, Any]:
    sharpe, drawdown = sharpe_and_drawdown(returns[None, :])
    return {"sharpe": _number(sharpe[0]), "max_drawdown": float(drawdown[0])}


def _second_half(
    later: np.ndarray, flags: np.ndarray, length: int, scale: float, *, removals: int, seed: int
) -> dict[str, Any]:
    """The filtered second half against the random removals: metrics, baseline, the pass."""
    count = int(flags.sum())
    lengths = run_lengths(count, length)
    filtered = _metrics(scaled(later, flags, scale))
    sharpes, drawdowns = _baseline(later, lengths, scale, samples=removals, seed=seed)
    reading = beats_baseline(filtered["sharpe"], filtered["max_drawdown"], sharpes, drawdowns)
    return {
        "second_half": {
            "flagged_days": count,
            "runs": lengths,
            "unfiltered": _metrics(later),
            "filtered": filtered,
        },
        "baseline": {
            "removals": removals,
            "seed": seed,
            "percentile": PERCENTILE,
            "undefined_sharpes": int(np.isnan(sharpes).sum()),
            **{k: v for k, v in reading.items() if k not in ("beats", "passed")},
        },
        "beats": reading["beats"],
        "passed": reading["passed"],
        "status": status(reading["passed"], corroborated=False),
    }


def _split(days: list[date]) -> tuple[int, dict[str, Any]]:
    first, second = split_by_date(days)
    return len(first), {
        "labelled_days": len(days),
        "first": {"start": first[0], "end": first[-1], "days": len(first)},
        "second": {"start": second[0], "end": second[-1], "days": len(second)},
    }


def filter_test(
    days: list[date], returns: np.ndarray, flags: np.ndarray, entries: list[date],
    *, mode: str, min_days: int, min_trades: int, bootstrap_samples: int, seed: int,
    removals: int = REMOVALS,
) -> dict[str, Any]:  # fmt: skip
    """The filter test over a run's labelled ``days`` (their ``returns`` and bucket
    ``flags``; ``entries``: the bucket's trades' entry dates). ``status`` is
    ``bucket_not_confirmed``, ``nothing_to_filter`` (no bucket day in the second half),
    ``fail`` or ``candidate`` (the caller upgrades a corroborated
    pass to ``rule``)."""
    if mode not in SCALES:
        raise ValueError(f"unknown mode '{mode}'; use {sorted(SCALES)}")
    order = np.argsort(np.array(days, dtype="datetime64[D]"), kind="stable")
    ordered = [days[i] for i in order]
    returns, flags = np.asarray(returns, float)[order], np.asarray(flags, bool)[order]
    half, split = _split(ordered)
    out: dict[str, Any] = {"mode": mode, "scale": SCALES[mode], "split": split}
    entered = sum(1 for d in entries if d <= split["first"]["end"])
    out["confirmation"] = confirm(
        returns[:half], flags[:half], entered, min_days=min_days, min_trades=min_trades,
        samples=bootstrap_samples, seed=seed,
    )  # fmt: skip
    spells = spell_lengths(flags[:half])
    out["spells"] = {
        "count": len(spells),
        "median": float(np.median(spells)) if spells else None,
        "run_length": run_length(spells),
    }
    for refused, holds in (
        ("bucket_not_confirmed", not out["confirmation"]["confirmed"]),
        ("nothing_to_filter", not flags[half:].any()),
    ):
        if holds:
            return out | {"second_half": None, "baseline": None, "passed": False,
                          "status": refused}  # fmt: skip
    return out | _second_half(
        returns[half:], flags[half:], out["spells"]["run_length"], SCALES[mode],
        removals=removals, seed=seed,
    )  # fmt: skip
