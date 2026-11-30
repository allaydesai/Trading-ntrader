"""Regime profile of one run: daily view against stored calendar rows (design.md 2, 5.1-5.6).

Pure, no DB. Inputs are the run's stored daily mark-to-market equity, its trades, the
calendar rows read for one version (as of one build), and the reference's daily closes.
Nothing here computes a label: labels come from the calendar only.

- **Daily P&L**: ``pnl(d) = E(d) - E(d-1)`` with ``E(-1)`` the initial capital, and
  ``r(d) = pnl(d) / E(d-1)``. Every family's rows, ``unlabelled`` included, sum to
  ``E(last) - initial`` exactly.
- **Alignment**: ground truth takes the label dated exactly *d* (lag 0, no other lag is
  allowed). Detectors take the label of the *k*-th reference session strictly before *d*
  (*k* = 0: the session on or before *d*), so a weekend carries the earlier label. A day after
  the version's ``data_end`` is unlabelled, never filled from an older label.
- **Exposure**: a position carried in from the previous close (entered on an earlier date,
  not exited before *d*), or opened and closed within *d*.
- **Drift**: the reference's return on the bucket's days, times the side the strategy held
  into each day (+1 long, -1 short, 0 flat), annualised. A bucket whose return is no higher is
  market drift, not edge (the spec's drift rule, signed so it also reads short positions).
  Opt-in ``drift_scaling="position"`` (phase 2b) weights each day by the position actually
  carried in instead: signed quantity x the reference's previous close / the previous
  equity. The default (``"side"``) output is unchanged, so phase 2 reports reproduce.
- **Verdicts** (phase 4, opt-in ``report_version=3``): bucket p-values, trade-view
  expectancy intervals and reconciliation, the direction test, and the fixed verdicts raw
  and Holm-corrected (``src.core.regimes.verdicts``), plus the panel for detector profiles.
  Versions 1 and 2 are unchanged.
- **Several runs** (phase 5, design.md 6): ``run_correlations`` (every version) and, for
  ``report_version=4``, ``multi_run``: the runs inner-joined on shared days, an equal-risk
  combination (constant weights proportional to 1 / sd over the full shared window, daily
  rebalanced, from ``src.core.robustness.portfolio``) profiled like one more run, and
  ``uncovered_regime``. A run with zero volatility leaves the combination ``null``.

This module may read ground-truth rows (it is named in
``tests/unit/governance/test_regime_ground_truth_boundary.py``) but imports nothing from
``ground_truth``: the labels arrive as data.
"""

import math
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd

from src.core.regimes.bootstrap import (
    EXPLORATORY_FAMILIES,
    bucket_intervals,
    dependence_outcome,
    stop_rule_reading,
)
from src.core.regimes.definition import SCALES, TREND_DETECTORS, VOLATILITY
from src.core.regimes.trade_view import (
    UNLABELLED,
    alignment,
    correlation,
    direction_test,
    expectancy_interval,
    trade_reconciliation,
    trade_view,
)
from src.core.regimes.verdicts import MODES, panel, reading, uncovered_regimes
from src.core.robustness import portfolio as pf
from src.core.robustness.bootstrap import TRADING_DAYS, sharpe

MIN_DAYS = 60
MIN_TRADES = 20
#: ``side``: drift x the side held (+1/-1/0), phase 2. ``position``: x the carried notional
#: over the previous equity.
DRIFT_SCALINGS = ("side", "position")
#: 1: the phase 2 payload. 2 (design.md Q16): the cross is marked exploratory and a ground-
#: truth profile carries the stop-rule verdict over the single families. 3 (phase 4,
#: design.md 5.8): adds the verdicts, raw and Holm, and the trade-view intervals. 4 (phase
#: 5, design.md 6): version 3 per run, plus ``multi_run`` for two or more runs.
REPORT_VERSIONS = (1, 2, 3, 4)
MULTI_RUN_VERSION = 4
WEIGHTS_NOTE = (
    "Equal-risk weights are constant, proportional to 1 / the standard deviation (ddof 1) "
    "of each run's daily returns over the full shared window, normalised to sum to one; the "
    "combination is rebalanced daily. Weights from the full window are hindsight: a "
    "diagnostic, not a sizing rule (design.md 6)."
)
#: The columns of a run's bucket row a combination has: no dollar P&L, positions or drift
#: of its own. An allowlist, so a column added to a run's row never leaks in unread.
_MIX_COLUMNS = (
    "bucket", "days", "ann_return", "ann_volatility", "sharpe", "worst_day",
    "mean_daily_return", "time_share", "ci_low", "ci_high", "ci_redraws", "p_value",
    "trades_entered", "insufficient",
)  # fmt: skip
QUIET_NOTE = (
    "quiet_runs vary less than a tenth as much as the most volatile run (portfolio.quiet): "
    "1/sd weighting hands them most of the weight, so the combination mostly reads them"
)
_CENT = 0.005
#: Each label family: its key in the label payload, and the bucket order.
GROUND_TRUTH_FAMILIES: dict[str, tuple[str, ...]] = {
    **{f"leg_{scale}": ("up", "down") for scale in SCALES},
    "ranging": ("ranging", "not_ranging"),
    "volatility": ("high", "low"),
}
#: Families whose buckets are (or, crossed, start with) trend directions: they get the
#: with/counter-trend split.
TREND_FAMILIES = (*(f"leg_{scale}" for scale in SCALES), *TREND_DETECTORS)
CROSS_BUCKETS = ("up/high", "up/low", "down/high", "down/low")


@dataclass(frozen=True)
class TradeRecord:
    """What the profile needs of a stored trade (``order_side`` is the entry side)."""

    entry: datetime
    exit: datetime | None
    side: str
    pnl: float
    #: Unsigned size; only position-scaled drift reads it.
    quantity: float = 0.0


@dataclass(frozen=True)
class Calendar:
    """One version's rows as read: session dates in order, their payloads, the as-of end."""

    label_set: str
    sessions: list[date]
    labels: list[dict[str, Any]]
    data_end: date
    #: The detectors the version labels (``detector_keys`` of its stored definition).
    #: ``None``: read from the rows, ``sma200`` alone when there are none.
    keys: tuple[str, ...] | None = None

    def detectors(self) -> tuple[str, ...]:
        if self.keys is not None:
            return self.keys
        return tuple(self.labels[0]) if self.labels else ("sma200",)


def daily_frame(equity: pd.Series, initial_capital: float) -> pd.DataFrame:
    """One row per UTC date: the last equity point, its P&L and its return."""
    index = pd.DatetimeIndex(equity.index)
    by_day = equity.groupby(index.tz_convert("UTC").date).last().sort_index()
    previous = by_day.shift(1).fillna(initial_capital)
    frame = pd.DataFrame({"equity": by_day.astype(float)})
    frame["pnl"] = frame["equity"] - previous
    frame["ret"] = frame["pnl"] / previous
    frame.index = pd.Index(list(by_day.index))
    return frame


def bucket_name(key: str, value: Any) -> str | None:
    """The bucket a label value falls in (``ranging`` true/false → ranging / not_ranging)."""
    if value is None:
        return None
    if key == "ranging":
        return "ranging" if value else "not_ranging"
    return str(value)


def labels_in_force(days: list[date], calendar: Calendar, key: str, *, lag: int) -> list[Any]:
    """The ``key`` value in force on each day under the lag rule (design.md section 2)."""
    if calendar.label_set == "ground_truth":
        if lag != 0:
            raise ValueError("ground-truth labels take no lag (lag_not_allowed)")
        by_date = {d: row.get(key) for d, row in zip(calendar.sessions, calendar.labels)}
        return [by_date.get(day) for day in days]
    if lag < 0:
        raise ValueError("lag must be zero or positive")
    sessions = calendar.sessions
    out: list[Any] = []
    for day in days:
        if day > calendar.data_end:
            out.append(None)
            continue
        position = bisect_right(sessions, day) - 1 if lag == 0 else bisect_left(sessions, day) - lag
        out.append(calendar.labels[position].get(key) if position >= 0 else None)
    return out


def utc_date(stamp: datetime) -> date:
    """A stored UTC timestamp's date (a trade's entry or exit day)."""
    return pd.Timestamp(stamp).tz_convert("UTC").date()


def _positions(
    days: list[date], trades: list[TradeRecord]
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """``(carried, inside, sign)``: day x trade masks of positions carried in from the
    previous close and of round trips opened and closed within the day, and each side."""
    day = np.array(days, dtype="datetime64[D]")[:, None]
    entry = np.array([utc_date(t.entry) for t in trades], dtype="datetime64[D]")[None, :]
    far = np.datetime64("9999-12-31")
    exits = [far if t.exit is None else np.datetime64(utc_date(t.exit)) for t in trades]
    exit_ = np.array(exits, dtype="datetime64[D]")[None, :]
    carried = (entry < day) & (exit_ >= day)
    inside = (entry == day) & (exit_ == day)
    sign = np.array([1 if t.side.upper() == "BUY" else -1 for t in trades])[None, :]
    return carried, inside, sign


def carried_sides(days: list[date], trades: list[TradeRecord]) -> np.ndarray:
    """Per day: +1 long, -1 short, 0 flat, from the positions carried in from the previous
    close (the ones that earn the day's close-to-close move). A same-day round trip never
    changes it, so it can never cancel a carried position."""
    if not trades or not days:
        return np.zeros(len(days), dtype=int)
    carried, _, sign = _positions(days, trades)
    return np.sign((carried * sign).sum(axis=1)).astype(int)


def position_weights(
    days: list[date], trades: list[TradeRecord], closes: pd.Series, previous_equity: np.ndarray
) -> np.ndarray:
    """Per day: the signed notional carried in from the previous close as a share of the
    previous equity, ``sum(sign x quantity) x close(d-1) / E(d-1)``. ``close(d-1)`` is the
    reference's last session close strictly before *d* (the price the carried position is
    marked from), so the reference must be the instrument traded. ``quantity`` is the stored
    trade's size, its peak for a position scaled in or out. Same-day round trips earn none of
    the close-to-close move and weigh nothing, and so does a day after a non-positive equity
    (no share of it is defined)."""
    if not trades or not days:
        return np.zeros(len(days), dtype=float)
    carried, _, sign = _positions(days, trades)
    size = np.array([float(t.quantity) for t in trades])[None, :]
    units = (carried * sign * size).sum(axis=1)
    sessions = closes.sort_index()
    stamps = np.array(list(sessions.index), dtype="datetime64[D]")
    found = np.searchsorted(stamps, np.array(days, dtype="datetime64[D]"), side="left") - 1
    prices = np.where(found >= 0, sessions.to_numpy(float)[np.maximum(found, 0)], np.nan)
    equity = np.asarray(previous_equity, dtype=float)
    defined = (units != 0) & (equity > 0) & np.isfinite(prices)
    weights = np.zeros(len(days), dtype=float)
    weights[defined] = units[defined] * prices[defined] / equity[defined]
    return weights


def average_position_weight(
    frame: pd.DataFrame, trades: list[TradeRecord], closes: pd.Series
) -> float:
    """The run's mean position weight over all its days, flat days 0: ``drift_not_edge``'s
    comparator is this times a bucket's benchmark return (design.md Q15)."""
    previous = (frame["equity"] - frame["pnl"]).to_numpy(float)
    weights = position_weights(list(frame.index), trades, closes, previous)
    return float(weights.mean()) if len(weights) else 0.0


def held(days: list[date], trades: list[TradeRecord]) -> np.ndarray:
    """Day x trade mask: the trade's position was carried in from the previous close, or
    opened and closed within the day."""
    if not trades or not days:
        return np.zeros((len(days), len(trades)), dtype=bool)
    carried, inside, _ = _positions(days, trades)
    return carried | inside


def exposed_days(days: list[date], trades: list[TradeRecord]) -> np.ndarray:
    """Per day: whether any position was carried in, or opened and closed within the day."""
    return np.asarray(held(days, trades).any(axis=1), dtype=bool)


def benchmark_returns(days: list[date], closes: pd.Series) -> np.ndarray:
    """The reference's close-to-close return on each day that is one of its sessions."""
    sessions = closes.sort_index()
    previous = sessions.shift(1)
    change = (sessions / previous - 1.0).to_dict()
    return np.array([change.get(day, np.nan) for day in days], dtype=float)


def _rounded(value: float | None, places: int = 6) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), places)


def _metrics(
    pnl: np.ndarray,
    ret: np.ndarray,
    bench: np.ndarray,
    sides: np.ndarray,
    exposed: np.ndarray,
    *,
    scaled: bool = False,
) -> dict:
    """``sides`` is +1/-1/0 per day, or with ``scaled`` the position weight."""
    n = len(ret)
    finite_bench = bench[np.isfinite(bench)]
    extra = (
        {"mean_position_weight": _rounded(float(np.mean(sides)) if n else None)} if scaled else {}
    )
    return extra | {
        "days": int(n),
        "pnl": round(float(pnl.sum()), 2),
        "ann_return": _rounded(float(ret.mean()) * TRADING_DAYS if n else None),
        "ann_volatility": _rounded(
            float(np.std(ret, ddof=1)) * math.sqrt(TRADING_DAYS) if n > 1 else None
        ),
        "sharpe": _rounded(sharpe(ret)),
        "worst_day": _rounded(float(ret.min()) if n else None),
        "mean_daily_return": _rounded(float(ret.mean()) if n else None, 8),
        "exposure": _rounded(float(np.mean(exposed)) if n else None, 4),
        "benchmark_ann_return": _rounded(
            float(finite_bench.mean()) * TRADING_DAYS if len(finite_bench) else None
        ),
        "drift_return": _rounded(
            float(np.mean(np.nan_to_num(bench) * sides)) * TRADING_DAYS if n else None
        ),
    }


def _joined(on: list[date], calendar: Calendar, first: str, second: str, lag: int) -> list:
    """``"<first>/<second>"`` per day, ``None`` when either label is missing."""
    a = labels_in_force(on, calendar, first, lag=lag)
    b = labels_in_force(on, calendar, second, lag=lag)
    return [f"{x}/{y}" if x and y else None for x, y in zip(a, b)]


def family_labels(on: list[date], calendar: Calendar, name: str, *, lag: int) -> list:
    """The bucket of each day in family ``name``: a label key's bucket, or for a crossed
    detector family ``"<trend>/volatility"`` the two lag-aligned labels joined."""
    first, _, second = name.partition("/")
    if second:
        return _joined(on, calendar, first, second, lag)
    return [bucket_name(name, v) for v in labels_in_force(on, calendar, name, lag=lag)]


def detector_families(keys: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    """Detector families of a panel: each trend detector x ``volatility`` (4 buckets) when
    the panel has a volatility detector (version 2), else each trend detector on its own
    (version 1: ``sma200`` up/down, the phase 2 payload)."""
    trends = [k for k in TREND_DETECTORS if k in keys]
    if VOLATILITY not in keys:
        return {k: ("up", "down") for k in trends}
    return {f"{k}/{VOLATILITY}": CROSS_BUCKETS for k in trends}


def _masked(
    arrays: tuple[np.ndarray, ...], mask: np.ndarray, params: dict[str, Any]
) -> dict[str, Any]:
    return _metrics(*(values[mask] for values in arrays), scaled=params["scaled"])


def _bucket_row(
    bucket: str,
    mask: np.ndarray,
    arrays: tuple[np.ndarray, ...],
    context: dict[str, Any],
    params: dict[str, Any],
) -> dict[str, Any]:
    """One bucket's daily-view metrics, interval, trade count and insufficient flag."""
    row = {"bucket": bucket, **_masked(arrays, mask, params)}
    trades_in = sum(1 for b in context["entry_buckets"] if b == bucket)
    interval = context["intervals"][bucket]
    labelled, total_pnl = context["labelled"], context["total_pnl"]
    row |= {
        "time_share": _rounded(row["days"] / labelled if labelled else None, 4),
        "pnl_share": _rounded(row["pnl"] / total_pnl if total_pnl else None, 4),
        "ci_low": _rounded(interval["low"], 8),
        "ci_high": _rounded(interval["high"], 8),
        "ci_redraws": interval["redraws"],
        **({"p_value": _rounded(interval["p_value"])} if "p_value" in interval else {}),
        "trades_entered": trades_in,
        "insufficient": row["days"] < params["min_days"] or trades_in < params["min_trades"],
    }
    row["excess_vs_drift"] = _excess(row)
    return row


def _reconciliation(
    rows: list[dict[str, Any]], unlabelled: dict[str, Any], change: float, labelled: int
) -> dict[str, Any]:
    bucket_sum = sum(r["pnl"] for r in rows) + unlabelled["pnl"]
    return {
        "bucket_pnl_sum": round(bucket_sum, 2),
        "equity_change": round(change, 2),
        "reconciles": abs(bucket_sum - change) < _CENT * (len(rows) + 1),
        "labelled_days": labelled,
        "bucket_days_sum": sum(r["days"] for r in rows),
    }


def _family(
    name: str,
    order: tuple[str, ...],
    day_buckets: list[str | None],
    entry_buckets: list[str | None],
    inputs: dict[str, Any],
    params: dict[str, Any],
) -> dict[str, Any]:
    """One label family's rows, unlabelled row, total row, reconciliation and outcome."""
    frame = inputs["frame"]
    pnl, ret = frame["pnl"].to_numpy(float), frame["ret"].to_numpy(float)
    arrays = (pnl, ret, inputs["bench"], inputs["sides"], inputs["exposed"])
    names = np.array([b or UNLABELLED for b in day_buckets], dtype=object)
    context: dict[str, Any] = {
        "entry_buckets": entry_buckets,
        "labelled": int((names != UNLABELLED).sum()),
        "total_pnl": float(pnl.sum()),
    }
    resampled = bucket_intervals(
        ret, names, list(order), samples=params["samples"], seed=params["seed"],
        pairs=_pairs(order), p_values=params["phase4"],
    )  # fmt: skip
    context["intervals"] = resampled["buckets"]
    rows = [_bucket_row(b, names == b, arrays, context, params) for b in order]
    unlabelled = {
        "bucket": UNLABELLED,
        **_masked(arrays, names == UNLABELLED, params),
        "trades_entered": sum(1 for b in entry_buckets if b is None),
    }
    change = float(frame["equity"].iloc[-1] - inputs["initial"])
    family: dict[str, Any] = {
        "family": name,
        "rows": rows,
        "unlabelled": unlabelled,
        "total": {"bucket": "total", **_masked(arrays, np.ones(len(names), dtype=bool), params)},
        "reconciliation": _reconciliation(rows, unlabelled, change, context["labelled"]),
        "outcome": dependence_outcome(rows),
        "differences": [_rounded_difference(d) for d in resampled["differences"]],
        "trades": trade_view(inputs["trades"], entry_buckets, order, _extra(params)),
    }
    if params["phase4"]:
        family["trades"]["reconciliation"] = trade_reconciliation(
            family["trades"], total_trades=params["total_trades"], trade_rows=len(inputs["trades"])
        )
    trend, _, crossed = name.partition("/")
    if trend in TREND_FAMILIES:
        directions = [b.split("/")[0] if b else None for b in entry_buckets]
        directions = directions if crossed else entry_buckets
        family["alignment"] = alignment(inputs["trades"], directions, _extra(params))
        if params["phase4"]:
            family["direction_test"] = direction_test(
                inputs["trades"], directions, samples=params["samples"], seed=params["seed"]
            )
    return family


def _extra(params: dict[str, Any]) -> Any:
    """Phase 4: each trade row's expectancy interval and insufficient flag."""
    if not params["phase4"]:
        return None
    return lambda pnls: expectancy_interval(
        pnls, samples=params["samples"], seed=params["seed"], min_trades=params["min_trades"]
    )


def _pairs(order: tuple[str, ...]) -> list[tuple[str, str]]:
    """The regime-conditional differences reported: the two buckets of a two-bucket
    family, and for the crossed family each leg's high minus low and each volatility's up
    minus down."""
    if len(order) == 2:
        return [(order[0], order[1])]
    return [
        ("up/high", "up/low"), ("down/high", "down/low"),
        ("up/high", "down/high"), ("up/low", "down/low"),
    ]  # fmt: skip


def _rounded_difference(row: dict[str, Any]) -> dict[str, Any]:
    keys = ("point", "low", "high")
    return {**row, **{k: _rounded(row[k], 8) for k in keys}}


def _excess(row: dict[str, Any]) -> float | None:
    if row["ann_return"] is None or row["drift_return"] is None:
        return None
    return _rounded(row["ann_return"] - row["drift_return"])


def families_of(calendar: Calendar) -> dict[str, tuple[str, ...]]:
    """Each label family of a calendar version, with its bucket order."""
    if calendar.label_set == "ground_truth":
        return GROUND_TRUTH_FAMILIES
    return detector_families(calendar.detectors())


def _cross_labels(
    days: list[date], calendar: Calendar, scale: str, lag: int, entries: list[date]
) -> tuple[list[str | None], list[str | None]]:
    key = f"leg_{scale}"
    return _joined(days, calendar, key, VOLATILITY, lag), _joined(
        entries, calendar, key, VOLATILITY, lag
    )


def _widest_gap(families: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The scale to cross with volatility: the widest |up - down| annualised return among
    the scales whose two buckets are both sufficient (all scales when none is), so a gap
    resting on a bucket no rule may cite never picks it."""
    gaps: dict[str, float | None] = {}
    eligible = []
    for scale in SCALES:
        up, down = families[f"leg_{scale}"]["rows"]
        both = up["ann_return"] is not None and down["ann_return"] is not None
        gaps[scale] = _rounded(abs(up["ann_return"] - down["ann_return"])) if both else None
        if both and not (up["insufficient"] or down["insufficient"]):
            eligible.append(scale)
    pool = {s: gaps[s] for s in (eligible or SCALES) if gaps[s] is not None}
    scale = max(pool, key=lambda s: pool[s] or 0.0) if pool else SCALES[-1]
    return {"scale": scale, "gaps": gaps, "eligible_scales": eligible}


def profile(
    frame: pd.DataFrame,
    calendar: Calendar,
    trades: list[TradeRecord],
    closes: pd.Series,
    *,
    lag: int,
    min_days: int = MIN_DAYS,
    min_trades: int = MIN_TRADES,
    samples: int = 1000,
    seed: int = 0,
    initial_capital: float | None = None,
    drift_scaling: str = "side",
    report_version: int = 1,
    total_trades: int | None = None,
    drift_comparator: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Every family's daily-view table for one run under one calendar version.

    ``total_trades`` (the run's stored metric) and ``drift_comparator`` (``{"mean_position_
    weight": w}`` or ``{"mean_position_weight": None, "unavailable": reason}``) are phase 4
    inputs, read only by ``report_version=3``."""
    _check(calendar, lag, drift_scaling, report_version, trades)
    if report_version < 3 and (total_trades is not None or drift_comparator is not None):
        raise ValueError("total_trades and drift_comparator need report_version 3")
    days = list(frame.index)
    initial = (
        float(frame["equity"].iloc[0] - frame["pnl"].iloc[0])
        if initial_capital is None
        else float(initial_capital)
    )
    inputs = {
        "frame": frame,
        "initial": initial,
        "bench": benchmark_returns(days, closes),
        "sides": _drift_weights(frame, days, trades, closes, drift_scaling),
        "exposed": exposed_days(days, trades),
        "trades": trades,
    }
    params: dict[str, Any] = {
        "min_days": min_days, "min_trades": min_trades, "samples": samples, "seed": seed,
        "scaled": drift_scaling == "position", "phase4": report_version >= 3,
        "total_trades": total_trades,
    }  # fmt: skip
    families: dict[str, dict[str, Any]] = {}
    entries = [utc_date(t.entry) for t in trades]
    for name, order in families_of(calendar).items():
        day_buckets = family_labels(days, calendar, name, lag=lag)
        entry_buckets = family_labels(entries, calendar, name, lag=lag)
        families[name] = _family(name, order, day_buckets, entry_buckets, inputs, params)
    if calendar.label_set == "ground_truth":
        choice = _widest_gap(families)
        scale = choice["scale"]
        day_buckets, entry_buckets = _cross_labels(days, calendar, scale, lag, entries)
        cross = _family("cross", CROSS_BUCKETS, day_buckets, entry_buckets, inputs, params)
        families["cross"] = {**cross, **choice}
    scaling = {"drift_scaling": drift_scaling} if drift_scaling != "side" else {}
    result = {"label_set": calendar.label_set, "lag_days": lag, **scaling, "families": families}
    if report_version == 1:
        return result
    out = _version_2(result)
    if report_version == 2:
        return out
    return _version_3(out, min_trades, drift_comparator or {}, report_version)


def _check(
    calendar: Calendar, lag: int, drift_scaling: str, report_version: int, trades: list
) -> None:
    if calendar.label_set == "ground_truth" and lag != 0:
        raise ValueError("ground-truth labels take no lag (lag_not_allowed)")
    if drift_scaling not in DRIFT_SCALINGS:
        raise ValueError(f"drift_scaling must be one of {DRIFT_SCALINGS}")
    if type(report_version) is not int or report_version not in REPORT_VERSIONS:
        raise ValueError(f"report_version must be one of {REPORT_VERSIONS}")
    if drift_scaling == "position" and any(not t.quantity > 0 for t in trades):
        raise ValueError("position-scaled drift needs every trade's quantity (> 0)")


def _version_3(
    result: dict[str, Any], min_trades: int, comparator: dict[str, Any], report_version: int
) -> dict[str, Any]:
    """Phase 4: the fixed verdicts, raw and Holm, and for a detector profile the panel."""
    truth = result["label_set"] == "ground_truth"
    verdicts = reading(
        result["families"], min_trades=min_trades,
        mean_weight=comparator.get("mean_position_weight"),
        weight_note=comparator.get("unavailable"), stop_rule=truth,
    )  # fmt: skip
    out = {**result, "report_version": report_version, "verdicts": verdicts}
    return out if truth else out | {"panel": panel(verdicts)}


def _version_2(result: dict[str, Any]) -> dict[str, Any]:
    """Q16: the exploratory families are flagged and a ground-truth profile gets the
    stop-rule verdict; no row, interval or outcome moves."""
    families = {
        name: {**family, "exploratory": True} if name in EXPLORATORY_FAMILIES else family
        for name, family in result["families"].items()
    }
    out = {**result, "report_version": 2, "families": families}
    if result["label_set"] == "ground_truth":
        out["stop_rule"] = stop_rule_reading(families, GROUND_TRUTH_FAMILIES)
    return out


def _drift_weights(
    frame: pd.DataFrame,
    days: list[date],
    trades: list[TradeRecord],
    closes: pd.Series,
    drift_scaling: str,
) -> np.ndarray:
    """What each day's benchmark return is multiplied by in the drift column."""
    if drift_scaling == "side":
        return carried_sides(days, trades)
    previous = (frame["equity"] - frame["pnl"]).to_numpy(float)  # E(d-1), as ``ret`` uses
    return position_weights(days, trades, closes, previous)


# -- several runs (phase 5, design.md 6) ------------------------------------------------


def shared_returns(frames: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Each run's daily return (a column per run) on the days every run has, in date order."""
    joined = pd.concat({name: f["ret"] for name, f in frames.items()}, axis=1, join="inner")
    return joined.sort_index()


def run_correlations(
    frames: dict[str, pd.DataFrame], calendar: Calendar, *, lag: int, min_days: int
) -> dict[str, Any]:
    """Per family: the runs' correlation overall and inside each bucket (shared days)."""
    returns = {run_id: frame["ret"] for run_id, frame in frames.items()}
    days = sorted(set().union(*(set(f.index) for f in frames.values())))
    out = {}
    for family, buckets in families_of(calendar).items():
        named = dict(zip(days, family_labels(days, calendar, family, lag=lag)))
        out[family] = correlation(returns, named, buckets, min_days)
    return out


def equal_risk_weights(returns: pd.DataFrame) -> dict[str, Any]:
    """Weights proportional to 1 / sd (ddof 1) of each column, normalised. ``None``, and the
    runs to blame, when a column has an undefined (non-finite) return, which pandas would
    skip in the sd and carry into the mix, or when its sd is zero: no weight is computed."""
    undefined = [str(c) for c in returns.columns if not np.isfinite(returns[c]).all()]
    spread = returns.std(ddof=1)
    flat = [
        str(name)
        for name, sd in spread.items()
        if str(name) not in undefined and not (math.isfinite(sd) and sd > 0)
    ]
    found = {"zero_volatility_runs": flat, "undefined_return_runs": undefined}
    if flat or undefined:
        return {"weights": None, **found}
    inverse = {str(name): 1.0 / float(sd) for name, sd in spread.items()}
    return {"weights": pf.check_weights(inverse, returns.columns), **found}


def _mix_family(
    name: str,
    order: tuple[str, ...],
    mixed: np.ndarray,
    names: np.ndarray,
    entry_buckets: list[str | None],
    params: dict[str, Any],
) -> dict[str, Any]:
    """One family of the combination: a run's bucket rows (intervals, p-values, outcome and
    differences from the same stationary bootstrap) without the dollar and position
    columns. Its trades are every run's trades entered on a shared day."""
    resampled = bucket_intervals(
        mixed, names, list(order), samples=params["samples"], seed=params["seed"],
        pairs=_pairs(order), p_values=True,
    )  # fmt: skip
    nothing = np.zeros(len(mixed))
    arrays = (mixed, mixed, np.full(len(mixed), np.nan), nothing, nothing)
    context = {
        "entry_buckets": entry_buckets, "intervals": resampled["buckets"],
        "labelled": int((names != UNLABELLED).sum()), "total_pnl": 0.0,
    }  # fmt: skip

    def trim(row: dict[str, Any]) -> dict[str, Any]:
        return {k: row[k] for k in _MIX_COLUMNS if k in row}

    rows = [trim(_bucket_row(b, names == b, arrays, context, params)) for b in order]
    unlabelled = trim({"bucket": UNLABELLED, **_masked(arrays, names == UNLABELLED, params)})
    unlabelled["trades_entered"] = sum(1 for b in entry_buckets if b is None)
    return {
        "family": name,
        "rows": rows,
        "unlabelled": unlabelled,
        "total": trim({"bucket": "total", **_masked(arrays, np.ones(len(mixed), bool), params)}),
        "outcome": dependence_outcome(rows),
        "differences": [_rounded_difference(d) for d in resampled["differences"]],
    }


def _combination(
    joined: pd.DataFrame,
    weights: dict[str, float],
    calendar: Calendar,
    trades: dict[str, list[TradeRecord]],
    params: dict[str, Any],
) -> dict[str, Any]:
    """The equal-risk combination's whole-window metrics and contributions, and its profile
    under every deciding family (the data-picked ``cross`` is a per-run lead, Q16)."""
    days = list(joined.index)
    stamped = joined.set_axis(pd.DatetimeIndex(days))
    series = pf.portfolio_returns(stamped, weights)
    mixed = series.to_numpy(float)
    equity = pd.Series(np.cumprod(1.0 + mixed), index=stamped.index, name="equity")
    shared = set(days)
    entries = [utc_date(t.entry) for run in trades.values() for t in run]
    entries = [d for d in entries if d in shared]
    families = {}
    for name, order in families_of(calendar).items():
        labels = family_labels(days, calendar, name, lag=params["lag"])
        names = np.array([b or UNLABELLED for b in labels], dtype=object)
        entry_buckets = family_labels(entries, calendar, name, lag=params["lag"])
        families[name] = _mix_family(name, order, mixed, names, entry_buckets, params)
    return {
        "weights": weights,
        "metrics": pf.summary(equity, 1.0),
        "contribution": pf.contribution(stamped, weights, equity),
        "families": families,
    }


def _loss_buckets(
    losses: list[dict[str, Any]], calendar: Calendar, combination: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Each bucket some run loses reliably in, in calendar order, with the combination's
    row there: whether the mix still loses reliably (``None`` without a combination)."""
    order = families_of(calendar)
    names = list(order)

    def place(loss: dict[str, Any]) -> tuple[int, int]:
        buckets = order.get(loss["family"], ())
        at = buckets.index(loss["bucket"]) if loss["bucket"] in buckets else len(buckets)
        return names.index(loss["family"]) if loss["family"] in order else len(names), at

    out = []
    for loss in sorted(losses, key=place):
        row = None
        if combination is not None and loss["family"] in combination["families"]:
            rows = combination["families"][loss["family"]]["rows"]
            row = next((r for r in rows if r["bucket"] == loss["bucket"]), None)
        mix = None
        if row is not None:
            keys = ("mean_daily_return", "ci_low", "ci_high", "insufficient")
            below = row["ci_high"] is not None and row["ci_high"] < 0
            mix = {k: row[k] for k in keys} | {"reliable_loss": not row["insufficient"] and below}
        out.append({**loss, "combination": mix})
    return out


def multi_run(
    frames: dict[str, pd.DataFrame],
    calendar: Calendar,
    *,
    trades: dict[str, list[TradeRecord]],
    verdicts: dict[str, dict[str, Any]],
    lag: int,
    min_days: int = MIN_DAYS,
    min_trades: int = MIN_TRADES,
    samples: int = 1000,
    seed: int = 0,
) -> dict[str, Any]:
    """Phase 5 for two or more runs (``report_version=4``): the shared window, the
    equal-risk combination profiled as one more column (``None`` with ``reason`` when it is
    undefined), and ``uncovered_regime`` over each run's version 3 ``verdicts``."""
    joined = shared_returns(frames)
    days = list(joined.index)
    out: dict[str, Any] = {
        "shared_days": len(days),
        "start": days[0] if days else None,
        "end": days[-1] if days else None,
        "weights_note": WEIGHTS_NOTE,
    }
    params = {
        "min_days": min_days, "min_trades": min_trades, "samples": samples, "seed": seed,
        "scaled": False, "lag": lag,
    }  # fmt: skip
    weights = equal_risk_weights(joined) if len(days) >= 2 else None
    if weights is None:
        out |= {"insufficient": True, "reason": "too_few_shared_days", "combination": None}
    elif weights["undefined_return_runs"]:
        out |= {"insufficient": True, "reason": "undefined_returns", "combination": None}
        out["undefined_return_runs"] = weights["undefined_return_runs"]
    elif weights["weights"] is None:
        out |= {"insufficient": True, "reason": "zero_volatility", "combination": None}
        out["zero_volatility_runs"] = weights["zero_volatility_runs"]
    else:
        mix = _combination(joined, weights["weights"], calendar, trades, params)
        out |= {"insufficient": False, "combination": mix, "quiet_runs": pf.quiet(joined)}
        out["quiet_note"] = QUIET_NOTE
    found = uncovered_regimes(verdicts)
    out["verdicts"] = {mode: found["verdicts"][mode] for mode in MODES}
    out["loss_buckets"] = _loss_buckets(found["losses"], calendar, out["combination"])
    return out
